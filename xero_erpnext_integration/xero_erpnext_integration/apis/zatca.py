"""Working together with ZATCA e-invoicing (the ksa_compliance app).

When ZATCA Phase 2 is on for the invoice's company:

- Invoices imported from Xero were issued in Xero, so they are never sent to ZATCA.
- Invoices and credit notes made in ERPNext go to Xero only after ZATCA has accepted
  them (clearance or reporting). A rejected invoice is never sent to Xero.
- After the push, the ZATCA invoice PDF (with the QR code) and the signed XML are
  attached to the Xero invoice, shown on Xero's online invoice too.

Everything here is a no-op when ksa_compliance is not installed.
"""

from datetime import date

import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate, nowdate

from .base import get_xero_client

SIAF = "Sales Invoice Additional Fields"
ACCEPTED = ("Accepted", "Accepted with warnings")
# ksa_compliance does not send invoices dated before this to ZATCA
ZATCA_START_DATE = date(2024, 3, 1)
PRINT_FORMAT = "ZATCA Phase 2 Print Format"
ATTACHMENTS_SCOPE = "accounting.attachments"
RETRY_DAYS = 30


# ---------------------------------------------------------------------------
# Is ZATCA in play?
# ---------------------------------------------------------------------------


def is_installed():
	return "ksa_compliance" in frappe.get_installed_apps()


def phase2_enabled(company):
	if not company or not is_installed():
		return False
	return bool(
		frappe.db.get_value(
			"ZATCA Business Settings",
			{"company": company, "status": "Active", "enable_zatca_integration": 1},
		)
	)


def handled_by_zatca(doc):
	"""True when ksa_compliance sends this invoice to ZATCA, so Xero has to wait for the result"""
	if cint(doc.get("custom_imported_from_xero")) or cint(doc.get("is_consolidated")):
		return False
	if not doc.get("posting_date") or getdate(doc.posting_date) < ZATCA_START_DATE:
		return False
	return phase2_enabled(doc.get("company"))


def latest_result(invoice_name):
	"""The latest submitted ZATCA result for a Sales Invoice: {name, integration_status, uuid} or None"""
	if not is_installed():
		return None
	rows = frappe.get_all(
		SIAF,
		filters={"sales_invoice": invoice_name, "invoice_doctype": "Sales Invoice", "docstatus": 1},
		fields=["name", "integration_status", "uuid"],
		order_by="creation desc",
		limit=1,
	)
	return rows[0] if rows else None


def is_accepted(invoice_name):
	result = latest_result(invoice_name)
	return bool(result and result.integration_status in ACCEPTED)


def check_can_push(doc):
	"""Stop a push to Xero (e.g. the 'Sync Invoice in Xero' button) before ZATCA has accepted"""
	if handled_by_zatca(doc) and not is_accepted(doc.name):
		frappe.throw(
			_("{0} is sent to Xero automatically once ZATCA has accepted it.").format(doc.name),
			title=_("Waiting for ZATCA"),
		)


def zatca_uuid(invoice_name):
	result = latest_result(invoice_name)
	return result.uuid if result and result.integration_status in ACCEPTED else None


def zatca_reference(invoice_name, reference=None):
	"""Xero Reference: the given text (default the invoice name), plus the ZATCA UUID once accepted"""
	reference = reference or invoice_name
	uuid = zatca_uuid(invoice_name)
	if uuid:
		reference = f"{reference} | ZATCA {uuid}"
	return reference[:255]


# ---------------------------------------------------------------------------
# Imported invoices are never sent to ZATCA
# ---------------------------------------------------------------------------


def skip_zatca_for_imported(doc):
	"""Sales Invoice before_submit: keep ksa_compliance away from invoices issued in Xero.

	Runs before any on_submit hook, whatever the order the apps are installed in."""
	if not cint(doc.get("custom_imported_from_xero")) or not doc.name or not is_installed():
		return
	from ksa_compliance.standard_doctypes import sales_invoice as ksa_sales_invoice

	ksa_sales_invoice.ignore_additional_fields_for_invoice(doc.name)

	def forget():
		ksa_sales_invoice.IGNORED_INVOICES.discard(doc.name)

	frappe.db.after_commit.add(forget)
	frappe.db.after_rollback.add(forget)


def ensure_tax_row(doc, settings):
	"""ksa_compliance refuses invoices without a tax row once ZATCA is on. Zero-rated and
	exempt Xero invoices have no tax, so give them a 0 row on a mapped tax account."""
	if doc.get("taxes") or not phase2_enabled(doc.get("company")):
		return
	account = next((row.tax_account for row in settings.get("tax_mapping") or [] if row.tax_account), None)
	if not account:
		return
	doc.append(
		"taxes",
		{"charge_type": "Actual", "account_head": account, "description": _("VAT 0%"), "tax_amount": 0},
	)


# ---------------------------------------------------------------------------
# ZATCA result -> Xero
# ---------------------------------------------------------------------------


def on_zatca_result(siaf, method=None):
	"""Sales Invoice Additional Fields on_submit: ksa_compliance submits it once ZATCA has answered"""
	if siaf.get("invoice_doctype") != "Sales Invoice" or not siaf.get("sales_invoice"):
		return
	status = siaf.get("integration_status")
	if status in ACCEPTED:
		frappe.enqueue(
			"xero_erpnext_integration.xero_erpnext_integration.apis.zatca.push_cleared_invoice",
			queue="short",
			enqueue_after_commit=True,
			invoice=siaf.sales_invoice,
		)
	elif status == "Rejected":
		message = _("Rejected by ZATCA, so it was not sent to Xero. Fix the rejection in {0}.").format(siaf.name)
		frappe.get_doc("Sales Invoice", siaf.sales_invoice).add_comment("Comment", message)


def push_cleared_invoice(invoice):
	"""Send a ZATCA-accepted invoice to Xero (if not there yet) and attach the ZATCA PDF and XML"""
	from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
		push_to_xero,
		should_push,
	)

	doc = frappe.get_doc("Sales Invoice", invoice)
	if doc.docstatus != 1 or not should_push(doc) or not is_accepted(doc.name):
		return

	if not doc.get("custom_xero_invoice_number"):
		if not _step(invoice, "Xero Push after ZATCA", push_to_xero, doc):
			return
		# Each step is committed on its own: once the Xero ID is stored, a failed attachment
		# must not roll it back, or the next retry would create the invoice in Xero twice
		doc.reload()
		if not doc.get("is_return"):
			_step(invoice, "Xero Push Payment after ZATCA", _push_waiting_payments, doc.name)

	if doc.get("custom_xero_invoice_number") and not cint(doc.get("custom_zatca_pdf_in_xero")):
		_step(invoice, "Xero ZATCA Attachments", _attach_and_mark, doc)


def _attach_and_mark(doc):
	attach_zatca_documents(doc)
	doc.db_set("custom_zatca_pdf_in_xero", 1, update_modified=False)


def _step(invoice, title, fn, *args):
	"""Run one step in its own transaction; log and roll back on failure"""
	try:
		fn(*args)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(title=title, message=f"{invoice}: {frappe.get_traceback()}")
		return False
	frappe.db.commit()
	return True


def push_pending_invoices():
	"""Every 30 minutes: retry ZATCA-accepted invoices that are not in Xero yet, or miss the PDF"""
	if not is_installed():
		return
	settings = frappe.get_cached_doc("Xero Settings")
	if not settings.enable or settings.get("disable_push_to_xero"):
		return
	accepted = frappe.get_all(
		SIAF,
		filters={
			"invoice_doctype": "Sales Invoice",
			"docstatus": 1,
			"integration_status": ["in", ACCEPTED],
			"modified": [">=", add_days(nowdate(), -RETRY_DAYS)],
		},
		pluck="sales_invoice",
	)
	if not accepted:
		return
	pending = frappe.get_all(
		"Sales Invoice",
		filters={
			"name": ["in", list(set(accepted))],
			"docstatus": 1,
			"custom_imported_from_xero": 0,
			"custom_do_not_sync_to_xero": 0,
			"custom_zatca_pdf_in_xero": 0,
		},
		pluck="name",
	)
	for name in pending:
		push_cleared_invoice(name)


def _push_waiting_payments(invoice_name):
	"""Payments made while the invoice waited for ZATCA could not go to Xero yet"""
	from .payment_entry import push_payment, xero_references

	entries = frappe.get_all(
		"Payment Entry Reference",
		filters={"reference_doctype": "Sales Invoice", "reference_name": invoice_name, "docstatus": 1},
		pluck="parent",
	)
	for name in set(entries):
		payment = frappe.get_doc("Payment Entry", name)
		if payment.get("custom_xero_payment_id") or payment.payment_type != "Receive":
			continue
		references = xero_references(payment)
		if references:
			push_payment(payment, references)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def attach_zatca_documents(doc):
	"""Attach the ZATCA invoice PDF (with QR code) and the signed XML to the Xero invoice or credit note"""
	settings = frappe.get_cached_doc("Xero Settings")
	if ATTACHMENTS_SCOPE not in (settings.get("scope") or "").split():
		frappe.throw(
			_("Xero is not authorised for {0}. Add it to the Scope in Xero Settings and click Authorize.").format(
				ATTACHMENTS_SCOPE
			)
		)

	endpoint = "CreditNotes" if doc.get("is_return") else "Invoices"
	base = f"/{endpoint}/{doc.custom_xero_invoice_number}/Attachments"
	client = get_xero_client()

	client.upload_attachment(f"{base}/{_safe(doc.name)}.pdf", invoice_pdf(doc.name), "application/pdf")
	xml = signed_xml(doc.name)
	if xml:
		client.upload_attachment(
			f"{base}/{_safe(doc.name)}_zatca.xml", xml.encode("utf-8"), "application/xml"
		)


def invoice_pdf(invoice_name):
	print_format = PRINT_FORMAT if frappe.db.exists("Print Format", PRINT_FORMAT) else None
	return frappe.get_print("Sales Invoice", invoice_name, print_format=print_format, as_pdf=True)


def signed_xml(invoice_name):
	result = latest_result(invoice_name)
	if not result:
		return None
	return frappe.get_doc(SIAF, result.name).get_signed_xml()


def _safe(name):
	return "".join(c if c.isalnum() or c in "-_" else "-" for c in name)
