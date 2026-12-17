"""Working together with ZATCA e-invoicing (the ksa_compliance app).

When ZATCA Phase 2 is on for the invoice's company:

- Invoices and credit notes imported from Xero are sent to ZATCA when they are dated on or
  after 'Send Xero Invoices to ZATCA From' in Xero Settings. Older ones are never sent. An
  import that ZATCA would refuse (e.g. no customer VAT number) is held as a draft.
- Invoices and credit notes made in ERPNext go to Xero only after ZATCA has accepted
  them (clearance or reporting). A rejected invoice is never sent to Xero.
- Once accepted, the ZATCA invoice PDF (with the QR code) and the signed XML are
  attached to the Xero invoice, shown on Xero's online invoice too.

Everything here is a no-op when ksa_compliance is not installed.
"""

import re
from datetime import date

import frappe
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, nowdate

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
	if cint(doc.get("is_consolidated")):
		return False
	if not doc.get("posting_date") or getdate(doc.posting_date) < ZATCA_START_DATE:
		return False
	if cint(doc.get("custom_imported_from_xero")) and not _send_imported(doc):
		return False
	return phase2_enabled(doc.get("company"))


def _send_imported(doc):
	"""Only Xero invoices from the start date on go to ZATCA. A credit note follows its invoice."""
	start = _start_date()
	if not start or getdate(doc.posting_date) < getdate(start):
		return False
	if (doc.get("flags") or {}).get("skip_zatca"):
		return False
	original = credited_invoice(doc)
	return was_sent(original) if original else True


def _start_date():
	# Not get_single_value: that turns an empty date into year 1, which would send every old invoice
	return frappe.get_cached_doc("Xero Settings").get("zatca_from_date")


def credited_invoice(doc):
	"""The invoice a credit note belongs to"""
	if not cint(doc.get("is_return")):
		return None
	if doc.get("return_against"):
		return doc.return_against
	references = doc.get("custom_return_against_additional_references") or []
	return references[0].sales_invoice if references else None


def was_sent(invoice_name):
	"""True when the invoice was given to ZATCA, whatever the result (also while waiting for it)"""
	return is_installed() and bool(
		frappe.db.exists(SIAF, {"sales_invoice": invoice_name, "invoice_doctype": "Sales Invoice"})
	)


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
# Invoices imported from Xero
# ---------------------------------------------------------------------------


def skip_zatca_for_imported(doc):
	"""Sales Invoice before_submit: keep ksa_compliance away from older invoices issued in Xero.

	Runs before any on_submit hook, whatever the order the apps are installed in."""
	if not cint(doc.get("custom_imported_from_xero")) or not doc.name or not is_installed():
		return
	if handled_by_zatca(doc):
		return
	from ksa_compliance.standard_doctypes import sales_invoice as ksa_sales_invoice

	ksa_sales_invoice.ignore_additional_fields_for_invoice(doc.name)

	def forget():
		ksa_sales_invoice.IGNORED_INVOICES.discard(doc.name)

	frappe.db.after_commit.add(forget)
	frappe.db.after_rollback.add(forget)


def set_percentage_tax(doc, xero_invoice, settings):
	"""ZATCA needs the VAT rate and category of every line. ksa_compliance reads them from the Sales
	Taxes and Charges Template, so use the template that matches the Xero tax rate.

	Returns False when there is none, or when the lines have different tax rates."""
	doc.taxes_and_charges = None
	tax_types = {line.get("TaxType") for line in xero_invoice.get("LineItems") or [] if flt(line.get("LineAmount"))}
	if len(tax_types) != 1:
		return False
	tax_type = tax_types.pop()
	mapping = next((row for row in settings.get("tax_mapping") or [] if row.xero_tax_type == tax_type), None)
	if not mapping or not mapping.tax_account:
		return False
	template = _tax_template(doc.company, mapping.tax_account, flt(mapping.tax_rate))
	if not template:
		return False

	doc.taxes_and_charges = template
	doc.append(
		"taxes",
		{
			"charge_type": "On Net Total",
			"account_head": mapping.tax_account,
			"description": mapping.xero_tax_name or tax_type,
			"rate": flt(mapping.tax_rate),
		},
	)
	return True


def _tax_template(company, account, rate):
	templates = frappe.get_all(
		"Sales Taxes and Charges Template",
		filters={"company": company, "disabled": 0, "tax_category": ["is", "set"]},
		fields=["name", "tax_category"],
		order_by="is_default desc, name",
	)
	for template in templates:
		rows = frappe.get_all(
			"Sales Taxes and Charges",
			filters={"parent": template.name, "parenttype": "Sales Taxes and Charges Template"},
			fields=["charge_type", "account_head", "rate", "included_in_print_rate"],
		)
		if len(rows) != 1:
			continue
		row = rows[0]
		if row.charge_type != "On Net Total" or row.account_head != account or cint(row.included_in_print_rate):
			continue
		if flt(row.rate, 4) == flt(rate, 4) and _zatca_category(template.tax_category):
			return template.name
	return None


def _zatca_category(tax_category):
	return frappe.db.get_value("Tax Category", tax_category, "custom_zatca_category")


def set_customer_address(doc):
	"""ksa_compliance uses the billing address on the invoice itself"""
	from frappe.contacts.doctype.address.address import get_default_address

	doc.customer_address = frappe.db.get_value(
		"Customer", doc.customer, "customer_primary_address"
	) or get_default_address("Customer", doc.customer)


def hold_reason(doc):
	"""Why an imported invoice cannot go to ZATCA yet, or None. After ZATCA has accepted an invoice
	it can only be corrected with a credit note, so stop the known problems before that."""
	if not doc.get("taxes_and_charges") or any(row.charge_type == "Actual" for row in doc.get("taxes") or []):
		return _(
			"VAT: all lines need the same Xero tax rate, with a Sales Taxes and Charges Template for that "
			"rate and tax account. The template needs a Tax Category with a ZATCA category."
		)
	if getdate(doc.posting_date) > getdate(nowdate()):
		return _("The invoice date is in the future. It is sent on {0}.").format(doc.posting_date)
	if cint(doc.get("is_return")):
		original = credited_invoice(doc)
		if not original:
			return _("Apply this credit note to its invoice in Xero. ZATCA needs to know which invoice it corrects.")
		if not is_accepted(original):
			return _("Waiting for ZATCA to accept invoice {0} first.").format(original)
	return _customer_problem(doc)


def _customer_problem(doc):
	customer = frappe.get_doc("Customer", doc.customer)
	vat_number = (customer.get("custom_vat_registration_number") or "").strip()
	other_ids = [row for row in customer.get("custom_additional_ids") or [] if (row.value or "").strip()]
	if not vat_number and not other_ids:
		if customer.customer_type == "Individual":
			return None  # A simplified (B2C) invoice needs no buyer details
		return _("Customer {0} has no VAT number. Add it in the Customer.").format(customer.name)

	if not doc.get("customer_address"):
		return _("Customer {0} has no address. Add the national address.").format(customer.name)
	address = frappe.get_doc("Address", doc.customer_address)
	saudi = address.country == "Saudi Arabia"
	if saudi and vat_number and not re.fullmatch(r"3\d{13}3", vat_number):
		return _("VAT number {0} of customer {1} is not valid: 15 digits, starting and ending with 3.").format(
			vat_number, customer.name
		)
	problems = []
	building, postal_code = address.get("custom_building_number") or "", address.pincode or ""
	if not address.address_line1:
		problems.append(_("street"))
	if not building or (saudi and not re.fullmatch(r"\d{4}", building)):
		problems.append(_("building number (4 digits)"))
	if not address.get("custom_area"):
		problems.append(_("district"))
	if not address.city:
		problems.append(_("city"))
	if saudi and not re.fullmatch(r"\d{5}", postal_code):
		problems.append(_("postal code (5 digits)"))
	if problems:
		return _("Address {0} of customer {1} is incomplete: {2}.").format(
			address.name, customer.name, ", ".join(problems)
		)
	return None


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
		doc = frappe.get_doc("Sales Invoice", siaf.sales_invoice)
		if cint(doc.get("custom_imported_from_xero")):
			message = _("Rejected by ZATCA. Do not send it to the customer. Fix the rejection in {0}.")
		else:
			message = _("Rejected by ZATCA, so it was not sent to Xero. Fix the rejection in {0}.")
		doc.add_comment("Comment", message.format(siaf.name))


def push_cleared_invoice(invoice):
	"""Send a ZATCA-accepted invoice to Xero (if not there yet) and attach the ZATCA PDF and XML"""
	from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
		push_to_xero,
		should_push,
	)

	doc = frappe.get_doc("Sales Invoice", invoice)
	if doc.docstatus != 1 or not is_accepted(doc.name):
		return
	# An invoice imported from Xero is there already: it only needs the PDF and XML
	imported = cint(doc.get("custom_imported_from_xero"))
	if not imported and not should_push(doc):
		return

	if not imported and not doc.get("custom_xero_invoice_number"):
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
	if not settings.enable:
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
	filters = {
		"name": ["in", list(set(accepted))],
		"docstatus": 1,
		"custom_do_not_sync_to_xero": 0,
		"custom_zatca_pdf_in_xero": 0,
	}
	if settings.get("disable_push_to_xero"):
		filters["custom_imported_from_xero"] = 1
	pending = frappe.get_all("Sales Invoice", filters=filters, pluck="name")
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
