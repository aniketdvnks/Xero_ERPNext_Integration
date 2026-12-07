"""Payments ERPNext -> Xero.

A Payment Entry submitted in ERPNext against Sales Invoices that are in Xero is
recorded in Xero as one Xero payment per invoice. Cancelling the Payment Entry
deletes those Xero payments again.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate

from .base import get_xero_client

LOCK_TIMEOUT = 300


class XeroPaymentError(Exception):
	pass


# ---------------------------------------------------------------------------
# Doc events
# ---------------------------------------------------------------------------


def on_submit(doc, method=None):
	"""Send the payment to Xero. A Xero error does not stop the submit: the payment
	stays in ERPNext and can be sent again with the 'Send to Xero' button."""
	if not _should_push(doc):
		return
	references = xero_references(doc)
	if not references:
		return

	messages_before = len(frappe.local.message_log or [])
	try:
		push_payment(doc, references)
		frappe.msgprint(_("Payment sent to Xero"), indicator="green", alert=True)
	except Exception as e:
		# Keep the submit, drop error popups raised while talking to Xero
		del frappe.local.message_log[messages_before:]
		frappe.log_error(title="Xero Push Payment", message=f"{doc.name}: {frappe.get_traceback()}")
		frappe.msgprint(
			_("Payment saved, but not sent to Xero: {0}<br>Fix the problem, then click 'Send to Xero'.").format(
				_clean_error(e)
			),
			title=_("Xero"),
			indicator="orange",
		)


def on_cancel(doc, method=None):
	"""Delete the Xero payments. If Xero refuses, the cancel is stopped, otherwise the
	Xero -> ERPNext payment sync would create the payment again."""
	payment_ids = payment_ids_of(doc)
	if not payment_ids or frappe.flags.in_xero_import:
		return
	settings = frappe.get_cached_doc("Xero Settings")
	if not settings.enable:
		return

	try:
		delete_payments_in_xero(payment_ids)
	except Exception as e:
		frappe.log_error(title="Xero Delete Payment", message=f"{doc.name}: {frappe.get_traceback()}")
		frappe.throw(
			_("Could not remove the payment from Xero, so it was not cancelled: {0}").format(_clean_error(e))
		)
	frappe.msgprint(_("Payment removed from Xero"), indicator="green", alert=True)


def _should_push(doc):
	if frappe.flags.in_xero_import or doc.get("custom_xero_payment_id"):
		return False
	if doc.payment_type != "Receive" or doc.party_type != "Customer":
		return False
	settings = frappe.get_cached_doc("Xero Settings")
	return bool(settings.enable) and not settings.get("disable_push_payments_to_xero")


# ---------------------------------------------------------------------------
# Push
# ---------------------------------------------------------------------------


def xero_references(doc):
	"""[(Xero InvoiceID, allocated amount in invoice currency)] for invoices that are in Xero"""
	references = []
	for ref in doc.get("references") or []:
		if ref.reference_doctype != "Sales Invoice" or flt(ref.allocated_amount) <= 0:
			continue
		invoice = frappe.db.get_value(
			"Sales Invoice",
			ref.reference_name,
			["custom_xero_invoice_number", "custom_do_not_sync_to_xero", "is_return"],
			as_dict=True,
		)
		if invoice and invoice.custom_xero_invoice_number and not invoice.custom_do_not_sync_to_xero and not invoice.is_return:
			references.append((invoice.custom_xero_invoice_number, flt(ref.allocated_amount, 2)))
	return references


def push_payment(doc, references=None):
	references = references if references is not None else xero_references(doc)
	if not references:
		raise XeroPaymentError(_("None of the invoices in this payment are in Xero"))

	account = xero_payment_account(doc.paid_to)
	date = getdate(doc.posting_date).strftime("%Y-%m-%d")
	payload = []
	for invoice_id, amount in references:
		payment = {
			"Invoice": {"InvoiceID": invoice_id},
			"Account": account,
			"Date": date,
			"Amount": amount,
			"Reference": _reference(doc),
		}
		payload.append(payment)

	# The Xero -> ERPNext payment sync (webhook) must not record these payments again
	# while this transaction is still open
	_hold_invoice_locks([invoice_id for invoice_id, _amount in references])

	client = get_xero_client()
	response = client.make_request("PUT", "/Payments", data={"Payments": payload}) or {}
	payments = response.get("Payments") or []
	payment_ids = [p.get("PaymentID") for p in payments if p.get("PaymentID")]
	if len(payment_ids) != len(payload):
		errors = [e.get("Message") for p in payments for e in p.get("ValidationErrors") or []]
		raise XeroPaymentError("; ".join(filter(None, errors)) or _("Xero did not return a payment ID"))

	doc.db_set("custom_xero_payment_id", ",".join(payment_ids), update_modified=False)
	return {"status": "success", "payment_ids": payment_ids}


def _reference(doc):
	return " ".join(filter(None, [doc.name, doc.get("reference_no")]))[:255]


def xero_payment_account(erpnext_account):
	"""Xero bank account ({"AccountID": ..} or {"Code": ..}) for the ERPNext account the money went to"""
	rows = frappe.get_cached_doc("Xero Settings").get("payment_account_mapping") or []
	row = next((r for r in rows if r.erpnext_account and r.erpnext_account == erpnext_account), None)
	row = row or next((r for r in rows if r.is_default), None)
	if not row and len(rows) == 1:
		row = rows[0]
	if row:
		# Xero bank accounts often have no code, so prefer the ID
		return {"AccountID": row.xero_account_id} if row.get("xero_account_id") else {"Code": row.xero_account_code}
	if not rows:
		raise XeroPaymentError(
			_(
				"No Xero bank account found. Add a bank account in Xero, then click "
				"'Sync Master Data from Xero' in Xero Settings."
			)
		)
	raise XeroPaymentError(
		_("Choose the Xero bank account for {0} in Xero Settings > Payment Accounts (or tick one as Default)").format(
			erpnext_account
		)
	)


def _hold_invoice_locks(invoice_ids):
	from .invoice_import import _get_lock

	locks = [lock for lock in (_get_lock(invoice_id) for invoice_id in invoice_ids) if lock]

	def release():
		for lock in locks:
			try:
				lock.release()
			except Exception:
				pass

	frappe.db.after_commit.add(release)
	frappe.db.after_rollback.add(release)


def delete_payments_in_xero(payment_ids):
	client = get_xero_client()
	for payment_id in payment_ids:
		current = (client.make_request("GET", f"/Payments/{payment_id}") or {}).get("Payments") or [{}]
		if current[0].get("Status") == "DELETED":
			continue
		client.make_request("POST", f"/Payments/{payment_id}", data={"Status": "DELETED"})


def payment_ids_of(doc):
	return [p.strip() for p in (doc.get("custom_xero_payment_id") or "").split(",") if p.strip()]


def _clean_error(error):
	return str(error).split("Traceback")[0].strip()[:500]


# ---------------------------------------------------------------------------
# Button
# ---------------------------------------------------------------------------


@frappe.whitelist()
def send_payment_to_xero(payment_entry):
	"""'Send to Xero' button on a submitted Payment Entry"""
	doc = frappe.get_doc("Payment Entry", payment_entry)
	doc.check_permission("submit")
	if doc.docstatus != 1:
		frappe.throw(_("Submit the payment first"))
	if doc.get("custom_xero_payment_id"):
		frappe.throw(_("This payment is already in Xero"))
	try:
		return push_payment(doc)
	except XeroPaymentError as e:
		frappe.throw(str(e))
