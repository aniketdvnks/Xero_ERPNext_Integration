from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import cint, nowdate

from ..apis import zatca
from ..apis.base import get_xero_client

# Marks the ERPNext credit note that reverses an invoice voided in Xero
VOID_REMARK = "Reverses {0}: voided in Xero"


def sync_voided_invoices():
	"""Check for voided invoices from Xero today and cancel them in ERPNext"""
	try:
		# Get Xero client
		client = get_xero_client()
		if not client.settings.enable:
			return

		if not client.client_id or not client.client_secret:
			frappe.log_error(
				"Client ID or Client Secret is missing in Xero Settings. Re-enter them and save.",
				"Voided Invoice Sync",
			)
			return
		if not client.access_token:
			frappe.log_error(
				"Xero is not authorized yet. Click Authorize in Xero Settings.", "Voided Invoice Sync"
			)
			return

		# Invoices voided in the last day, whatever their invoice date. Filtering on
		# Date would miss older invoices that are voided today.
		since = (datetime.utcnow() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")
		response = client.make_request(
			"GET",
			"/Invoices",
			params={"where": 'Type=="ACCREC" AND Status=="VOIDED"'},
			headers={"If-Modified-Since": since},
		)

		if not response or "Invoices" not in response:
			frappe.log_error("No response from Xero for voided invoices", "Voided Invoice Sync")
			return

		voided_invoices = response["Invoices"]

		for xero_invoice in voided_invoices:
			process_voided_invoice(xero_invoice)

	except Exception as e:
		frappe.log_error(f"Error in voided invoice sync: {str(e)}", "Voided Invoice Sync")


def process_voided_invoice(xero_invoice):
	"""Process a single voided invoice from Xero"""
	try:
		invoice_id = xero_invoice.get("InvoiceID")
		invoice_number = xero_invoice.get("InvoiceNumber")

		# Find corresponding ERPNext Sales Invoice by Xero invoice ID
		sales_invoices = frappe.get_all(
			"Sales Invoice",
			filters={"custom_xero_invoice_number": invoice_id},
			fields=["name", "customer", "docstatus", "grand_total"],
			limit=1,
		)

		if not sales_invoices:
			# Try to find by invoice number if ID search fails
			sales_invoices = frappe.get_all(
				"Sales Invoice",
				filters={"custom_xero_invoice_number": invoice_number},
				fields=["name", "customer", "docstatus", "grand_total"],
				limit=1,
			)

		if not sales_invoices:
			# Voided in Xero but never in ERPNext: nothing to do
			return

		sales_invoice = sales_invoices[0]

		# Already cancelled, or still a draft: nothing to cancel
		if sales_invoice["docstatus"] != 1:
			return

		# Cancel the invoice in ERPNext
		cancel_invoice_in_erpnext(sales_invoice, invoice_id, invoice_number)

	except Exception as e:
		frappe.log_error(
			f"Error processing voided invoice {xero_invoice.get('InvoiceID', 'Unknown')}: {str(e)}",
			"Voided Invoice Sync",
		)


def cancel_invoice_in_erpnext(sales_invoice, xero_invoice_id, xero_invoice_number):
	"""Cancel a sales invoice in ERPNext"""
	try:
		# Get the Sales Invoice document
		sales_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice["name"])

		# With ZATCA Phase 2 on, ksa_compliance does not allow cancelling sales invoices
		if zatca.phase2_enabled(sales_invoice_doc.company):
			reverse_voided_invoice(sales_invoice_doc, xero_invoice_number or xero_invoice_id)
			return

		# Cancel the invoice
		sales_invoice_doc.cancel()

		# Add a comment about the cancellation
		sales_invoice_doc.add_comment(
			"Comment",
			f"Invoice cancelled automatically via scheduler due to VOID status in Xero (Invoice ID: {xero_invoice_id}, Number: {xero_invoice_number})",
		)


	except Exception as e:
		frappe.log_error(f"Error cancelling invoice {sales_invoice['name']}: {str(e)}", "Voided Invoice Sync")


def reverse_voided_invoice(doc, xero_number):
	"""ZATCA is on: an invoice cannot be cancelled, so reverse it with a credit note instead.

	Only invoices imported from Xero are reversed automatically. If ZATCA accepted the invoice, the
	credit note goes to ZATCA too. An invoice issued here was cleared or reported by ZATCA; voiding it in
	Xero does not undo that, so someone has to issue a credit note for it in ERPNext."""
	if doc.get("is_return") or not cint(doc.get("custom_imported_from_xero")):
		if doc.get("is_return"):
			message = _(
				"Credit note {0} was voided in Xero. ZATCA is on, so it cannot be cancelled here automatically: "
				"please review it."
			).format(xero_number)
		else:
			message = _(
				"Invoice {0} was voided in Xero, but it was issued here and sent to ZATCA, so it cannot be "
				"cancelled. Issue a credit note for it in ERPNext; that credit note also goes to ZATCA and Xero."
			).format(xero_number)
		_note_once(doc, message)
		return

	remark = VOID_REMARK.format(doc.name)
	if frappe.db.exists("Sales Invoice", {"return_against": doc.name, "docstatus": ["!=", 2], "remarks": remark}):
		return

	accepted = zatca.is_accepted(doc.name)
	if not accepted and zatca.was_sent(doc.name):
		result = zatca.latest_result(doc.name)
		if not result or result.integration_status != "Rejected":
			_note_once(
				doc,
				_(
					"Invoice {0} was voided in Xero before ZATCA answered. It is reversed after the answer; "
					"if that does not happen within a day, issue a credit note here."
				).format(xero_number),
			)
			return

	from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

	from ..apis.invoice_import import _submit_from_xero, _workflow_state_field, _workflow_states

	credit_note = make_sales_return(doc.name)
	# Like the invoice it reverses: issued in Xero, so not pushed back to Xero
	credit_note.custom_imported_from_xero = 1
	credit_note.custom_xero_invoice_number = None
	credit_note.custom_xero_invoice_no = None
	credit_note.update_outstanding_for_self = 0
	credit_note.set_posting_time = 1
	credit_note.posting_date = nowdate()
	credit_note.remarks = remark
	credit_note.custom_return_reason = _("Invoice {0} was voided").format(xero_number)
	# ZATCA only needs the reversal of an invoice that it accepted
	credit_note.flags.skip_zatca = not accepted
	zatca.ensure_tax_row(credit_note, frappe.get_cached_doc("Xero Settings"))

	workflow_state_field = _workflow_state_field()
	if workflow_state_field:
		credit_note.set(workflow_state_field, _workflow_states()[0])
	credit_note.insert(ignore_permissions=True)
	if workflow_state_field:
		credit_note.db_set(workflow_state_field, _workflow_states()[1], update_modified=False)
	_submit_from_xero(credit_note)

	doc.add_comment(
		"Comment",
		_("Voided in Xero (invoice {0}). Reversed with credit note {1}.").format(xero_number, credit_note.name),
	)


def _note_once(doc, message):
	if frappe.db.exists(
		"Comment", {"reference_doctype": doc.doctype, "reference_name": doc.name, "content": message}
	):
		return
	doc.add_comment("Comment", message)
	frappe.log_error(title="Voided Invoice Sync", message=f"{doc.name}: {message}")
