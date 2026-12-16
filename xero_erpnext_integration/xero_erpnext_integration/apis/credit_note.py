"""Credit notes ERPNext -> Xero.

A submitted ERPNext return (credit note) against an invoice that is in Xero becomes an
AUTHORISED Xero credit note (ACCRECCREDIT). When the return reduces the original
invoice in ERPNext ('Update Outstanding for Self' off), the Xero credit note is
allocated to the original Xero invoice too. Cancelling the return voids it in Xero.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate

from . import zatca
from .base import get_xero_client
from .zatca import zatca_reference


def push_credit_note(doc):
	"""Create (or update) the Xero credit note for an ERPNext return. Raises on failure."""
	from .sales_invoice import get_customer_contact_id, xero_line_items

	original_xero_id = original_invoice_xero_id(doc)
	if not original_xero_id:
		frappe.throw(_("The original invoice {0} is not in Xero").format(doc.return_against or ""))

	zatca.check_can_push(doc)

	contact_id = get_customer_contact_id(doc.customer)
	if not contact_id:
		frappe.throw(_("Customer {0} is not linked to a Xero contact").format(doc.customer))

	credit_note = {
		"Type": "ACCRECCREDIT",
		"Contact": {"ContactID": contact_id},
		"CreditNoteNumber": doc.name,
		"Reference": zatca_reference(doc.name, f"{doc.name} (return against {doc.return_against})"),
		"DateString": getdate(doc.posting_date).strftime("%Y-%m-%d"),
		"LineAmountTypes": "Exclusive",
		"LineItems": xero_line_items(doc),
		"Status": "AUTHORISED",
	}
	if doc.currency and doc.currency != frappe.get_cached_value("Company", doc.company, "default_currency"):
		credit_note["CurrencyCode"] = doc.currency

	client = get_xero_client()
	credit_note_id = doc.get("custom_xero_invoice_number")
	endpoint = f"/CreditNotes/{credit_note_id}" if credit_note_id else "/CreditNotes"
	response = client.make_request("POST", endpoint, data={"CreditNotes": [credit_note]}) or {}
	created = (response.get("CreditNotes") or [{}])[0]
	credit_note_id = created.get("CreditNoteID")
	if not credit_note_id:
		frappe.throw(_("Xero did not return a credit note ID"))
	if not doc.get("custom_xero_invoice_number"):
		doc.db_set("custom_xero_invoice_number", credit_note_id, update_modified=False)

	result = {"status": "success", "credit_note_id": credit_note_id, "allocated": 0}
	if not cint(doc.get("update_outstanding_for_self")):
		result["allocated"] = _allocate(client, credit_note_id, created, original_xero_id, doc.posting_date)
	return result


def original_invoice_xero_id(doc):
	if not doc.get("return_against"):
		return None
	return frappe.db.get_value("Sales Invoice", doc.return_against, "custom_xero_invoice_number")


def _allocate(client, credit_note_id, credit_note, invoice_id, posting_date):
	"""Apply the credit note to the original Xero invoice, up to what is still due on it"""
	invoice = ((client.make_request("GET", f"/Invoices/{invoice_id}") or {}).get("Invoices") or [{}])[0]
	if invoice.get("Status") != "AUTHORISED":
		return 0
	amount = flt(min(flt(credit_note.get("RemainingCredit", credit_note.get("Total"))), flt(invoice.get("AmountDue"))), 2)
	if amount <= 0:
		return 0
	client.make_request(
		"PUT",
		f"/CreditNotes/{credit_note_id}/Allocations",
		data={
			"Allocations": [
				{
					"Amount": amount,
					"Invoice": {"InvoiceID": invoice_id},
					"Date": getdate(posting_date).strftime("%Y-%m-%d"),
				}
			]
		},
	)
	return amount


def void_credit_note_in_xero(credit_note_id):
	"""Remove the credit note's allocations, then void it"""
	client = get_xero_client()
	response = client.make_request("GET", f"/CreditNotes/{credit_note_id}") or {}
	credit_note = (response.get("CreditNotes") or [{}])[0]
	if not credit_note.get("CreditNoteID"):
		return {"status": "error", "message": "Credit note not found in Xero"}
	if credit_note.get("Status") in ("VOIDED", "DELETED"):
		return {"status": "info", "message": f"Credit note is already {credit_note.get('Status')}"}

	for allocation in credit_note.get("Allocations") or []:
		if allocation.get("AllocationID") and not allocation.get("IsDeleted"):
			client.make_request(
				"DELETE", f"/CreditNotes/{credit_note_id}/Allocations/{allocation['AllocationID']}"
			)

	client.make_request(
		"POST",
		f"/CreditNotes/{credit_note_id}",
		data={"CreditNotes": [{"CreditNoteID": credit_note_id, "Status": "VOIDED"}]},
	)
	return {"status": "success", "message": "Credit note voided in Xero"}
