"""Import Xero sales invoices (ACCREC) into ERPNext as Sales Invoices.

Entry points:
- sync_invoice_from_xero(): one invoice, used by the webhook and the scheduler
- sync_credit_note_from_xero(): one Xero credit note -> ERPNext return
- import_invoices_from_xero(): scheduler / "Import from Xero Now" button (invoices + credit notes)
- fetch_tax_rates() / fetch_accounts(): fill the mapping tables in Xero Settings
"""

import re
from collections import defaultdict
from datetime import datetime, timezone

import frappe
from frappe import _
from frappe.model.workflow import get_workflow_name
from frappe.utils import cint, flt, get_datetime, getdate, strip_html

from . import zatca
from .base import get_xero_client

IMPORT_STATUSES = ("AUTHORISED", "PAID")
CREDIT_NOTE_TYPE = "ACCRECCREDIT"
DRAFT_STATUSES = ("DRAFT", "SUBMITTED")
CANCELLED_STATUSES = ("VOIDED", "DELETED")
TOTAL_TOLERANCE = 0.01
DEFAULT_ITEM_CODE = "XERO-SERVICE"
XERO_PAGE_SIZE = 100


class XeroImportError(frappe.ValidationError):
	pass


# ---------------------------------------------------------------------------
# Single invoice
# ---------------------------------------------------------------------------


def sync_invoice_from_xero(invoice_id=None, xero_invoice=None, client=None):
	"""Create, update, pay or cancel the ERPNext Sales Invoice for one Xero invoice.

	Returns a dict: {"status": created|updated|paid|cancelled|skipped|draft|error, ...}
	"""
	client = client or get_xero_client()
	settings = client.settings

	if xero_invoice is None or not xero_invoice.get("LineItems"):
		invoice_id = invoice_id or (xero_invoice or {}).get("InvoiceID")
		response = client.make_request("GET", f"/Invoices/{invoice_id}") or {}
		invoices = response.get("Invoices") or []
		if not invoices:
			return _result("skipped", invoice_id, "Invoice not found in Xero")
		xero_invoice = invoices[0]

	invoice_id = xero_invoice.get("InvoiceID")
	if xero_invoice.get("Type") != "ACCREC":
		return _result("skipped", invoice_id, "Not a sales invoice")

	lock = _get_lock(invoice_id)
	try:
		existing = _find_existing_invoice(xero_invoice)
		if existing:
			return _sync_existing_invoice(existing, xero_invoice, settings, client)

		if not cint(settings.get("import_invoices_from_xero")):
			return _result("skipped", invoice_id, "Import from Xero is disabled")

		reason = _skip_reason(xero_invoice, settings)
		if reason:
			return _result("skipped", invoice_id, reason)

		return _create_invoice(xero_invoice, settings, client)
	finally:
		if lock:
			try:
				lock.release()
			except Exception:
				pass


def _result(status, invoice_id, message, sales_invoice=None):
	return {"status": status, "xero_invoice_id": invoice_id, "message": message, "sales_invoice": sales_invoice}


def _get_lock(invoice_id):
	"""Stop the webhook and the scheduler from importing the same invoice at the same time"""
	try:
		lock = frappe.cache().lock(
			f"{frappe.local.site}:xero_invoice_import:{invoice_id}", timeout=300, blocking_timeout=60
		)
		return lock if lock.acquire() else None
	except Exception:
		return None


def _find_existing_invoice(xero_invoice):
	"""Find the ERPNext invoice for this Xero invoice, linking invoices that started in ERPNext"""
	invoice_id = xero_invoice.get("InvoiceID")
	name = frappe.db.get_value(
		"Sales Invoice", {"custom_xero_invoice_number": invoice_id, "docstatus": ["!=", 2]}, "name"
	) or frappe.db.get_value("Sales Invoice", {"custom_xero_invoice_number": invoice_id}, "name")
	if name:
		return frappe.get_doc("Sales Invoice", name)

	# Invoices pushed from ERPNext use the Sales Invoice name as InvoiceNumber/Reference.
	# The push may not have saved the Xero ID yet, so match on that too.
	for ref in (xero_invoice.get("Reference"), xero_invoice.get("InvoiceNumber")):
		if not ref or not frappe.db.exists("Sales Invoice", ref):
			continue
		doc = frappe.get_doc("Sales Invoice", ref)
		if doc.get("custom_xero_invoice_number") in (None, "", invoice_id):
			if not doc.get("custom_xero_invoice_number"):
				doc.db_set("custom_xero_invoice_number", invoice_id, update_modified=False)
			return doc
	return None


def _skip_reason(xero_invoice, settings):
	status = xero_invoice.get("Status")
	allowed = IMPORT_STATUSES + (DRAFT_STATUSES if cint(settings.get("import_draft_invoices")) else ())
	if status not in allowed:
		return f"Status {status} is not imported"

	if flt(xero_invoice.get("Total")) <= 0:
		return "Invoice total is 0"

	from_date = settings.get("import_from_date")
	if from_date and getdate(_xero_date(xero_invoice, "Date")) < getdate(from_date):
		return f"Invoice date is before {from_date}"
	return None


def _sync_existing_invoice(doc, xero_invoice, settings, client):
	invoice_id = xero_invoice.get("InvoiceID")
	status = xero_invoice.get("Status")

	if status in CANCELLED_STATUSES:
		if doc.docstatus == 1:
			from ..schedulers.voided_invoice_sync import process_voided_invoice

			process_voided_invoice(xero_invoice)
			return _result("cancelled", invoice_id, "Cancelled in ERPNext", doc.name)
		if doc.docstatus == 0 and cint(doc.get("custom_imported_from_xero")):
			# A Xero draft that was deleted (or voided) in Xero: remove the ERPNext draft too
			name = doc.name
			frappe.delete_doc("Sales Invoice", name, ignore_permissions=True, force=True)
			return _result("deleted", invoice_id, f"Draft removed ({status} in Xero)", name)
		return _result("skipped", invoice_id, f"Invoice is {status} in Xero", doc.name)

	# Only invoices that were created by this import are rebuilt from Xero.
	# Drafts that started in ERPNext belong to the ERPNext -> Xero push flow.
	if doc.docstatus == 0 and cint(doc.get("custom_imported_from_xero")):
		if not cint(settings.get("import_invoices_from_xero")):
			return _result("skipped", invoice_id, "Import from Xero is disabled", doc.name)
		doc.set("items", [])
		doc.set("taxes", [])
		_fill_invoice(doc, xero_invoice, settings, client)
		doc.save(ignore_permissions=True)
		result = _finalise(doc, xero_invoice)
		result["status"] = "updated" if result["status"] == "created" else result["status"]
		return result

	if doc.docstatus == 1 and flt(xero_invoice.get("AmountPaid")) > 0:
		return _record_payment(doc, xero_invoice)

	return _result("skipped", invoice_id, "Already in ERPNext", doc.name)


# ---------------------------------------------------------------------------
# Build the Sales Invoice
# ---------------------------------------------------------------------------


def _create_invoice(xero_invoice, settings, client):
	if not settings.get("default_company"):
		frappe.throw(_("Set the Company in Xero Settings before importing invoices"), XeroImportError)

	doc = frappe.new_doc("Sales Invoice")
	doc.company = settings.default_company
	doc.custom_imported_from_xero = 1
	doc.custom_xero_invoice_number = xero_invoice.get("InvoiceID")
	_fill_invoice(doc, xero_invoice, settings, client)

	workflow_state_field = _workflow_state_field()
	if workflow_state_field:
		doc.set(workflow_state_field, _workflow_states()[0])

	_insert(doc)
	return _finalise(doc, xero_invoice)


def _insert(doc):
	"""ZATCA and its PDF show the ERPNext name as the invoice number. Name the invoice after its Xero
	number, so the customer sees the same number everywhere."""
	number = zatca_number(doc.get("custom_xero_invoice_no"), doc.get("is_return"))
	if number and zatca.handled_by_zatca(doc) and not frappe.db.exists("Sales Invoice", number):
		doc.insert(ignore_permissions=True, set_name=number)
	else:
		doc.insert(ignore_permissions=True)


def zatca_number(xero_number, is_return=False):
	"""The invoice number for ZATCA: the digits of the Xero number (INV-0035 -> 35), as Danann's
	earlier e-invoicing tool reported them. Credit notes keep the full Xero number (CN-0001), so
	they never take an invoice's number. Numbers that are not prefix + digits stay as they are."""
	number = (xero_number or "").strip()
	match = re.fullmatch(r"[A-Za-z]*-?0*(\d+)", number)
	if not number or is_return or not match:
		return number
	return match.group(1)


def _fill_invoice(doc, xero_invoice, settings, client):
	contact = xero_invoice.get("Contact") or {}
	doc.customer = get_or_create_customer(contact, settings, client)
	doc.custom_contact_id = contact.get("ContactID")
	doc.custom_xero_invoice_no = xero_invoice.get("InvoiceNumber")

	posting_date = _xero_date(xero_invoice, "Date")
	doc.set_posting_time = 1
	doc.posting_date = posting_date
	doc.due_date = max(getdate(_xero_date(xero_invoice, "DueDate") or posting_date), getdate(posting_date))
	doc.payment_terms_template = None
	doc.set("payment_schedule", [])
	if xero_invoice.get("Reference"):
		doc.po_no = xero_invoice.get("Reference")[:140]
	doc.remarks = f"Imported from Xero invoice {xero_invoice.get('InvoiceNumber') or xero_invoice.get('InvoiceID')}"
	doc.ignore_pricing_rule = 1
	doc.disable_rounded_total = 1

	company_currency = frappe.get_cached_value("Company", doc.company, "default_currency")
	currency = xero_invoice.get("CurrencyCode") or company_currency
	doc.currency = currency
	if currency != company_currency:
		# Xero's CurrencyRate is relative to the *Xero* base currency (foreign units per
		# 1 base unit). Only usable when that is also the ERPNext company currency;
		# otherwise let ERPNext pick its own exchange rate.
		xero_rate = flt(xero_invoice.get("CurrencyRate"))
		if xero_rate and _xero_base_currency(client) == company_currency:
			doc.conversion_rate = 1 / xero_rate
		doc.debit_to = _receivable_account(doc.company, currency)

	inclusive = xero_invoice.get("LineAmountTypes") == "Inclusive"
	account_map = {r.xero_account_code: r.income_account for r in settings.get("account_mapping") or [] if r.income_account}
	cost_center = settings.get("default_cost_center")

	for line in xero_invoice.get("LineItems") or []:
		qty = flt(line.get("Quantity")) or 1
		line_amount = flt(line.get("LineAmount"))
		net_amount = line_amount - flt(line.get("TaxAmount")) if inclusive else line_amount
		rate = net_amount / qty
		item_code = get_or_create_item(line.get("ItemCode"), settings, client)
		row = {
			"item_code": item_code,
			"description": line.get("Description") or item_code,
			"qty": qty,
			"rate": rate,
			"price_list_rate": rate,
		}
		if line.get("Description") and not line.get("ItemCode"):
			# The ZATCA invoice and PDF show the item name: say what was sold, not the default item
			row["item_name"] = " ".join(strip_html(line["Description"]).split())[:140]
		income_account = account_map.get(line.get("AccountCode")) or settings.get("default_income_account")
		if income_account:
			row["income_account"] = income_account
		if cost_center:
			row["cost_center"] = cost_center
		doc.append("items", row)

	to_zatca = zatca.handled_by_zatca(doc)
	if to_zatca:
		zatca.set_customer_address(doc)
	if not (to_zatca and zatca.set_percentage_tax(doc, xero_invoice, settings)):
		for tax_row in _build_taxes(xero_invoice, settings):
			doc.append("taxes", tax_row)
	zatca.ensure_tax_row(doc, settings)
	for tax in doc.get("taxes") or []:
		if cost_center and not tax.get("cost_center"):
			tax.cost_center = cost_center


def _build_taxes(xero_invoice, settings):
	"""One 'Actual' tax row per Xero TaxType, using Xero's own tax amounts so totals match"""
	amounts = defaultdict(float)
	for line in xero_invoice.get("LineItems") or []:
		if flt(line.get("TaxAmount")):
			amounts[line.get("TaxType") or "NONE"] += flt(line.get("TaxAmount"))

	if not amounts:
		return []

	# Xero can round tax at invoice level; put any difference on the biggest tax
	difference = flt(xero_invoice.get("TotalTax")) - sum(amounts.values())
	if abs(difference) >= 0.005:
		biggest = max(amounts, key=lambda k: abs(amounts[k]))
		amounts[biggest] += difference

	mapping = {r.xero_tax_type: r for r in settings.get("tax_mapping") or []}
	rows = []
	for tax_type, amount in amounts.items():
		row = mapping.get(tax_type)
		if not row or not row.tax_account:
			frappe.throw(
				_("No ERPNext tax account mapped for Xero tax type {0}. Map it in Xero Settings > Tax Mapping.").format(
					frappe.bold(tax_type)
				),
				XeroImportError,
			)
		rows.append(
			{
				"charge_type": "Actual",
				"account_head": row.tax_account,
				"description": row.xero_tax_name or tax_type,
				"tax_amount": flt(amount, 2),
			}
		)
	return rows


def _finalise(doc, xero_invoice):
	"""Submit if the totals match Xero, otherwise keep as draft for review"""
	invoice_id = xero_invoice.get("InvoiceID")
	status = xero_invoice.get("Status")

	if status not in IMPORT_STATUSES:
		return _result("draft", invoice_id, f"Kept as draft (Xero status {status})", doc.name)

	xero_total = flt(xero_invoice.get("Total"))
	if abs(flt(doc.grand_total) - xero_total) > TOTAL_TOLERANCE:
		message = _(
			"Total {0} does not match Xero total {1}. Kept as draft, please check items and taxes."
		).format(doc.grand_total, xero_total)
		doc.add_comment("Comment", message)
		frappe.log_error(title="Xero Invoice Import", message=f"{doc.name}: {message}")
		return _result("draft", invoice_id, message, doc.name)

	held = _submit_or_hold(doc)
	if held:
		return _result("draft", invoice_id, held, doc.name)

	result = _result("created", invoice_id, "Created and submitted", doc.name)
	if flt(xero_invoice.get("AmountPaid")) > 0:
		payment = _record_payment(doc, xero_invoice)
		result["payment"] = payment.get("message")
	return result


def _submit_or_hold(doc):
	"""Submit the imported invoice. One that ZATCA would refuse stays a draft: returns the reason.
	Held drafts are tried again every 30 minutes (retry_held_invoices)."""
	if not zatca.handled_by_zatca(doc):
		_submit_imported(doc)
		return None

	reason = zatca.hold_reason(doc)
	if not reason:
		messages_before = len(frappe.local.message_log or [])
		frappe.db.savepoint("xero_zatca_submit")
		try:
			doc.custom_zatca_hold_reason = None
			_submit_imported(doc)
			return None
		except Exception as e:
			# Keep the draft with the reason: an import that fails is not tried again by itself
			frappe.db.rollback(save_point="xero_zatca_submit")
			del frappe.local.message_log[messages_before:]
			frappe.log_error(title="Xero Invoice to ZATCA", message=f"{doc.name}: {frappe.get_traceback()}")
			reason = strip_html(str(e))[:500] or type(e).__name__
			doc.reload()

	doc.db_set("custom_zatca_hold_reason", reason, update_modified=False)
	return reason


def _submit_imported(doc):
	workflow_state_field = _workflow_state_field()
	if workflow_state_field:
		# The invoice already exists in Xero, so it skips the ERPNext -> Xero "Sync to Xero"
		# step. The workflow only allows Draft -> Submitted for "Do not sync" invoices, so
		# store the submitted state first; submit() then sees no state transition to check.
		doc.db_set(workflow_state_field, _workflow_states()[1], update_modified=False)
	_submit_from_xero(doc)


def _submit_from_xero(doc):
	"""Submit without the ERPNext -> Xero push and the 'approve in Xero' check"""
	previous = frappe.flags.in_xero_import
	frappe.flags.in_xero_import = True
	try:
		doc.submit()
	finally:
		frappe.flags.in_xero_import = previous


def _record_payment(doc, xero_invoice):
	from .sales_invoice import create_payment_entry_from_xero

	payment = create_payment_entry_from_xero(
		frappe._dict(name=doc.name), xero_invoice, flt(xero_invoice.get("AmountPaid"))
	) or {}
	status = "paid" if payment.get("status") == "success" else "skipped"
	return _result(status, xero_invoice.get("InvoiceID"), payment.get("message"), doc.name)


def _workflow_state_field():
	workflow = get_workflow_name("Sales Invoice")
	if not workflow:
		return None
	return frappe.get_cached_value("Workflow", workflow, "workflow_state_field")


def _workflow_states():
	"""(first draft state, first submitted state) of the active Sales Invoice workflow"""
	workflow = frappe.get_cached_doc("Workflow", get_workflow_name("Sales Invoice"))
	draft = workflow.states[0].state
	submitted = next((s.state for s in workflow.states if cint(s.doc_status) == 1), draft)
	return draft, submitted


def _receivable_account(company, currency):
	"""ERPNext needs a receivable account in the invoice currency for foreign-currency invoices"""
	account = frappe.db.get_value(
		"Account",
		{"company": company, "account_type": "Receivable", "is_group": 0, "account_currency": currency, "disabled": 0},
		"name",
	)
	if not account:
		frappe.throw(
			_("Create a Receivable account in {0} for company {1} to import {0} invoices from Xero").format(
				currency, company
			),
			XeroImportError,
		)
	return account


def _xero_base_currency(client):
	"""Base currency of the connected Xero organisation (cached for a day)"""
	key = "xero_base_currency"
	value = frappe.cache().get_value(key, expires=True)
	if not value:
		organisations = (client.make_request("GET", "/Organisation") or {}).get("Organisations") or [{}]
		value = organisations[0].get("BaseCurrency")
		if value:
			frappe.cache().set_value(key, value, expires_in_sec=86400)
	return value


def _xero_date(xero_invoice, key):
	"""Xero sends DateString '2026-12-04T00:00:00' and Date '/Date(1764806400000+0000)/'"""
	value = xero_invoice.get(f"{key}String")
	if value:
		return getdate(value[:10])
	match = re.search(r"/Date\((\d+)", xero_invoice.get(key) or "")
	if match:
		return datetime.fromtimestamp(int(match.group(1)) / 1000, tz=timezone.utc).date()
	return None


# ---------------------------------------------------------------------------
# Customers and items
# ---------------------------------------------------------------------------


def get_or_create_customer(contact, settings, client):
	contact_id = contact.get("ContactID")
	if not contact_id:
		frappe.throw(_("Xero invoice has no contact"), XeroImportError)

	customer = frappe.db.get_value("Customer", {"custom_contact_id": contact_id}, "name")
	if customer:
		return customer

	# Contact mapped earlier through the 'Sync Contact in Xero' button
	contact_name = frappe.db.get_value("Contact", {"custom_contact_id": contact_id}, "name")
	if contact_name:
		customer = frappe.db.get_value(
			"Dynamic Link",
			{"parenttype": "Contact", "parent": contact_name, "link_doctype": "Customer"},
			"link_name",
		)
		if customer:
			# Store the Xero ID on the Customer too, so later lookups are direct
			if not frappe.db.get_value("Customer", customer, "custom_contact_id"):
				frappe.db.set_value("Customer", customer, "custom_contact_id", contact_id, update_modified=False)
			return customer

	name = (contact.get("Name") or "").strip()
	if not name:
		details = (client.make_request("GET", f"/Contacts/{contact_id}") or {}).get("Contacts") or [{}]
		name = (details[0].get("Name") or contact_id).strip()

	customer = frappe.db.get_value("Customer", {"customer_name": name}, "name")
	if customer:
		frappe.db.set_value("Customer", customer, "custom_contact_id", contact_id, update_modified=False)
		return customer

	if not cint(settings.get("auto_create_customers")):
		frappe.throw(
			_("Customer {0} not found in ERPNext and Auto Create Customers is off").format(frappe.bold(name)),
			XeroImportError,
		)

	doc = frappe.get_doc(
		{
			"doctype": "Customer",
			"customer_name": name[:140],
			"customer_type": "Company",
			"customer_group": _default_leaf("Customer Group", "Selling Settings", "customer_group"),
			"territory": _default_leaf("Territory", "Selling Settings", "territory"),
			"custom_contact_id": contact_id,
		}
	).insert(ignore_permissions=True)
	return doc.name


def get_or_create_item(item_code, settings, client):
	if item_code:
		if frappe.db.exists("Item", item_code):
			return item_code
		if cint(settings.get("auto_create_items")):
			details = (client.make_request("GET", f"/Items/{item_code}") or {}).get("Items") or [{}]
			return _create_item(item_code, details[0].get("Name") or item_code, details[0].get("Description"))

	return get_default_item(settings)


def get_default_item(settings):
	item = settings.get("default_item")
	if item and frappe.db.exists("Item", item):
		return item
	if not frappe.db.exists("Item", DEFAULT_ITEM_CODE):
		_create_item(DEFAULT_ITEM_CODE, "Xero Service Item", "Used for Xero invoice lines without an item code")
	frappe.db.set_single_value("Xero Settings", "default_item", DEFAULT_ITEM_CODE)
	settings.default_item = DEFAULT_ITEM_CODE
	return DEFAULT_ITEM_CODE


def _create_item(item_code, item_name, description=None):
	doc = frappe.get_doc(
		{
			"doctype": "Item",
			"item_code": item_code,
			"item_name": (item_name or item_code)[:140],
			"description": description or item_name or item_code,
			"item_group": _default_leaf("Item Group", "Stock Settings", "item_group"),
			"stock_uom": "Nos" if frappe.db.exists("UOM", "Nos") else frappe.db.get_value("UOM", {}, "name"),
			"is_stock_item": 0,
			"is_sales_item": 1,
			"include_item_in_manufacturing": 0,
		}
	).insert(ignore_permissions=True)
	return doc.name


def _default_leaf(doctype, settings_doctype, fieldname):
	value = frappe.db.get_single_value(settings_doctype, fieldname)
	# The default is often a group node such as "All Customer Groups", which ERPNext rejects
	if value and not cint(frappe.db.get_value(doctype, value, "is_group")):
		return value
	return frappe.db.get_value(doctype, {"is_group": 0}, "name") or frappe.db.get_value(doctype, {}, "name")


# ---------------------------------------------------------------------------
# Credit notes (Xero ACCRECCREDIT -> ERPNext return)
# ---------------------------------------------------------------------------


def sync_credit_note_from_xero(credit_note=None, credit_note_id=None, client=None):
	"""Create or cancel the ERPNext return (credit note) for one Xero credit note"""
	client = client or get_xero_client()
	settings = client.settings
	credit_note = credit_note or {}
	credit_note_id = credit_note_id or credit_note.get("CreditNoteID")
	if credit_note.get("Type") and credit_note.get("Type") != CREDIT_NOTE_TYPE:
		return _result("skipped", credit_note_id, "Not a sales credit note")

	lock = _get_lock(credit_note_id)
	try:
		existing = _find_existing_invoice(
			{"InvoiceID": credit_note_id, "InvoiceNumber": credit_note.get("CreditNoteNumber")}
		)
		status = credit_note.get("Status")
		if existing and existing.docstatus == 0 and existing.get("custom_zatca_hold_reason"):
			# Held for ZATCA: build it again from the current Xero credit note
			frappe.delete_doc("Sales Invoice", existing.name, ignore_permissions=True, force=True)
			existing = None
		if existing:
			if status in CANCELLED_STATUSES and existing.docstatus == 1:
				from ..schedulers.voided_invoice_sync import process_voided_invoice

				process_voided_invoice({"InvoiceID": credit_note_id, "InvoiceNumber": credit_note.get("CreditNoteNumber")})
				return _result("cancelled", credit_note_id, "Cancelled in ERPNext", existing.name)
			return _result("skipped", credit_note_id, "Already in ERPNext", existing.name)

		if not cint(settings.get("import_invoices_from_xero")) or not _is_on(settings, "import_credit_notes"):
			return _result("skipped", credit_note_id, "Import of credit notes is disabled")

		# The single credit note has the allocations (which invoice it was applied to)
		full = (client.make_request("GET", f"/CreditNotes/{credit_note_id}") or {}).get("CreditNotes") or []
		credit_note = full[0] if full else credit_note
		if credit_note.get("Type") != CREDIT_NOTE_TYPE:
			return _result("skipped", credit_note_id, "Not a sales credit note")

		reason = _credit_note_skip_reason(credit_note, settings)
		if reason:
			return _result("skipped", credit_note_id, reason)
		return _create_credit_note(credit_note, settings, client)
	finally:
		if lock:
			try:
				lock.release()
			except Exception:
				pass


def _is_on(settings, fieldname):
	"""Check fields added later are empty on existing sites until saved: treat empty as on"""
	value = settings.get(fieldname)
	return True if value is None or value == "" else bool(cint(value))


def _credit_note_skip_reason(credit_note, settings):
	if credit_note.get("Status") not in IMPORT_STATUSES:
		return f"Status {credit_note.get('Status')} is not imported"
	if flt(credit_note.get("Total")) <= 0:
		return "Credit note total is 0"
	from_date = settings.get("import_from_date")
	if from_date and getdate(_xero_date(credit_note, "Date")) < getdate(from_date):
		return f"Credit note date is before {from_date}"
	return None


def _create_credit_note(credit_note, settings, client):
	if not settings.get("default_company"):
		frappe.throw(_("Set the Company in Xero Settings before importing credit notes"), XeroImportError)

	as_invoice = dict(
		credit_note,
		InvoiceID=credit_note.get("CreditNoteID"),
		InvoiceNumber=credit_note.get("CreditNoteNumber"),
		DueDate=None,
		DueDateString=None,
	)
	original = _allocated_invoice(credit_note)

	messages_before = len(frappe.local.message_log or [])
	frappe.db.savepoint("xero_credit_note")
	try:
		doc = _build_credit_note(as_invoice, settings, client, original)
		_insert(doc)
		# ERPNext warns about lines it cannot link to the invoice; not useful here
		del frappe.local.message_log[messages_before:]
	except frappe.ValidationError:
		if not original:
			raise
		# ERPNext only links a return to an invoice when the lines match that invoice
		frappe.db.rollback(save_point="xero_credit_note")
		del frappe.local.message_log[messages_before:]
		doc = _build_credit_note(as_invoice, settings, client, None, reference=original)
		_insert(doc)
		doc.add_comment(
			"Comment",
			_(
				"In Xero this credit note is applied to {0}, but its lines differ from that invoice, "
				"so it was created as a separate credit note. Reconcile it against {0} if needed."
			).format(original),
		)
	return _finalise_credit_note(doc, credit_note)


def _allocated_invoice(credit_note):
	for allocation in credit_note.get("Allocations") or []:
		invoice_id = (allocation.get("Invoice") or {}).get("InvoiceID")
		if not invoice_id:
			continue
		name = frappe.db.get_value(
			"Sales Invoice", {"custom_xero_invoice_number": invoice_id, "docstatus": 1, "is_return": 0}, "name"
		)
		if name:
			return name
	return None


def _build_credit_note(as_invoice, settings, client, original, reference=None):
	doc = frappe.new_doc("Sales Invoice")
	doc.company = settings.default_company
	doc.is_return = 1
	doc.custom_imported_from_xero = 1
	doc.custom_xero_invoice_number = as_invoice.get("InvoiceID")
	if original:
		doc.return_against = original
		# Applied to the invoice in Xero: reduce that invoice's outstanding here too
		doc.update_outstanding_for_self = 0
	elif reference and doc.meta.has_field("custom_return_against_additional_references"):
		# ksa_compliance field: tells ZATCA which invoice is corrected
		doc.append("custom_return_against_additional_references", {"sales_invoice": reference})
	number = as_invoice.get("InvoiceNumber") or as_invoice.get("InvoiceID")
	# ZATCA needs a reason
	doc.custom_return_reason = (as_invoice.get("Reference") or _("Credit note {0}").format(number))[:140]
	_fill_invoice(doc, as_invoice, settings, client)
	doc.remarks = f"Imported from Xero credit note {as_invoice.get('InvoiceNumber') or as_invoice.get('InvoiceID')}"
	for item in doc.items:
		item.qty = -abs(flt(item.qty))
	for tax in doc.taxes:
		tax.tax_amount = -flt(tax.tax_amount)
	if original:
		_link_returned_rows(doc, original)

	workflow_state_field = _workflow_state_field()
	if workflow_state_field:
		doc.set(workflow_state_field, _workflow_states()[0])
	return doc


def _link_returned_rows(doc, original):
	"""Link each credit note line to the invoice line it returns, so ERPNext tracks returned qty"""
	available = frappe.get_all(
		"Sales Invoice Item", filters={"parent": original}, fields=["name", "item_code"], order_by="idx"
	)
	for item in doc.items:
		match = next((row for row in available if row.item_code == item.item_code), None)
		if match:
			item.sales_invoice_item = match.name
			available.remove(match)


def _finalise_credit_note(doc, credit_note):
	credit_note_id = credit_note.get("CreditNoteID")
	xero_total = flt(credit_note.get("Total"))
	if abs(flt(doc.grand_total) + xero_total) > TOTAL_TOLERANCE:
		message = _(
			"Total {0} does not match Xero credit note total -{1}. Kept as draft, please check items and taxes."
		).format(doc.grand_total, xero_total)
		doc.add_comment("Comment", message)
		frappe.log_error(title="Xero Credit Note Import", message=f"{doc.name}: {message}")
		return _result("draft", credit_note_id, message, doc.name)

	held = _submit_or_hold(doc)
	if held:
		return _result("draft", credit_note_id, held, doc.name)
	return _result("created", credit_note_id, "Credit note created and submitted", doc.name)


def _import_credit_notes(client, headers, summary, errors):
	page = 1
	while True:
		response = client.make_request(
			"GET",
			"/CreditNotes",
			params={"where": f'Type=="{CREDIT_NOTE_TYPE}"', "page": page, "order": "UpdatedDateUTC"},
			headers=headers,
		) or {}
		credit_notes = response.get("CreditNotes") or []

		for credit_note in credit_notes:
			try:
				result = sync_credit_note_from_xero(credit_note=credit_note, client=client)
				summary[f"credit note {result['status']}"] += 1
				frappe.db.commit()
			except Exception as e:
				frappe.db.rollback()
				summary["credit note error"] += 1
				errors.append(f"{credit_note.get('CreditNoteNumber')}: {e}")
				frappe.log_error(
					title="Xero Credit Note Import",
					message=f"Failed to import Xero credit note {credit_note.get('CreditNoteNumber')} "
					f"({credit_note.get('CreditNoteID')}): {frappe.get_traceback()}",
				)

		if len(credit_notes) < XERO_PAGE_SIZE:
			break
		page += 1


# ---------------------------------------------------------------------------
# Bulk import (scheduler + button)
# ---------------------------------------------------------------------------


def import_invoices_from_xero():
	"""Scheduler: import Xero invoices changed since the last run"""
	client = get_xero_client()
	settings = client.settings
	if not cint(settings.enable) or not cint(settings.get("import_invoices_from_xero")):
		return {"status": "skipped", "message": "Import from Xero is disabled"}
	if not client.access_token:
		return {"status": "error", "message": "Xero is not authorized"}

	from .master_sync import blocking_setup_issues

	issues = blocking_setup_issues(settings, client)
	if issues:
		return {"status": "error", "message": "Setup incomplete: " + "; ".join(issues)}

	started_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
	headers = {}
	since = settings.get("last_import_sync") or settings.get("import_from_date")
	if since:
		headers["If-Modified-Since"] = get_datetime(since).strftime("%Y-%m-%dT%H:%M:%S")

	summary = defaultdict(int)
	errors = []
	page = 1
	while True:
		response = client.make_request(
			"GET",
			"/Invoices",
			params={"where": 'Type=="ACCREC"', "page": page, "order": "UpdatedDateUTC"},
			headers=headers,
		) or {}
		invoices = response.get("Invoices") or []

		for xero_invoice in invoices:
			try:
				result = sync_invoice_from_xero(xero_invoice=xero_invoice, client=client)
				summary[result["status"]] += 1
				frappe.db.commit()
			except Exception as e:
				frappe.db.rollback()
				summary["error"] += 1
				errors.append(f"{xero_invoice.get('InvoiceNumber')}: {e}")
				frappe.log_error(
					title="Xero Invoice Import",
					message=f"Failed to import Xero invoice {xero_invoice.get('InvoiceNumber')} "
					f"({xero_invoice.get('InvoiceID')}): {frappe.get_traceback()}",
				)

		if len(invoices) < XERO_PAGE_SIZE:
			break
		page += 1

	if _is_on(settings, "import_credit_notes"):
		_import_credit_notes(client, headers, summary, errors)

	frappe.db.set_single_value("Xero Settings", "last_import_sync", started_at)
	frappe.db.commit()
	retry_held_invoices(client)
	return {"status": "success", "summary": dict(summary), "errors": errors}


def held_invoices():
	return frappe.get_all(
		"Sales Invoice",
		filters={"docstatus": 0, "custom_imported_from_xero": 1, "custom_zatca_hold_reason": ["is", "set"]},
		fields=["name", "is_return", "custom_xero_invoice_number"],
	)


def retry_held_invoices(client):
	"""Drafts held for ZATCA go out by themselves once e.g. the customer's VAT number is filled in"""
	for row in held_invoices():
		try:
			if row.is_return:
				sync_credit_note_from_xero(credit_note_id=row.custom_xero_invoice_number, client=client)
			else:
				sync_invoice_from_xero(invoice_id=row.custom_xero_invoice_number, client=client)
			frappe.db.commit()
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title="Xero Invoice to ZATCA", message=f"{row.name}: {frappe.get_traceback()}")


@frappe.whitelist()
def import_now():
	frappe.only_for("System Manager")
	return import_invoices_from_xero()


@frappe.whitelist()
def fetch_tax_rates():
	"""Load Xero tax rates into Xero Settings > Tax Mapping, keeping chosen accounts"""
	frappe.only_for("System Manager")
	return load_tax_rates(get_xero_client())


def load_tax_rates(client):
	tax_rates = (client.make_request("GET", "/TaxRates") or {}).get("TaxRates") or []

	settings = frappe.get_single("Xero Settings")
	existing = {r.xero_tax_type: r for r in settings.tax_mapping}
	added = 0
	for rate in tax_rates:
		if rate.get("Status") not in (None, "ACTIVE"):
			continue
		row = existing.get(rate.get("TaxType"))
		if not row:
			row = settings.append("tax_mapping", {"xero_tax_type": rate.get("TaxType")})
			added += 1
		row.xero_tax_name = rate.get("Name")
		row.tax_rate = flt(rate.get("EffectiveRate") or rate.get("DisplayTaxRate"))
	settings.save()
	return {"total": len(settings.tax_mapping), "added": added}


@frappe.whitelist()
def fetch_accounts():
	"""Load Xero revenue accounts into Xero Settings > Account Mapping, keeping chosen accounts"""
	frappe.only_for("System Manager")
	return load_accounts(get_xero_client())


def load_accounts(client):
	accounts = (
		client.make_request("GET", "/Accounts", params={"where": 'Class=="REVENUE"'}) or {}
	).get("Accounts") or []

	settings = frappe.get_single("Xero Settings")
	existing = {r.xero_account_code: r for r in settings.account_mapping}
	added = 0
	for account in accounts:
		code = account.get("Code")
		if not code or account.get("Status") not in (None, "ACTIVE"):
			continue
		row = existing.get(code)
		if not row:
			row = settings.append("account_mapping", {"xero_account_code": code})
			added += 1
		row.xero_account_name = account.get("Name")
	settings.save()
	return {"total": len(settings.account_mapping), "added": added}
