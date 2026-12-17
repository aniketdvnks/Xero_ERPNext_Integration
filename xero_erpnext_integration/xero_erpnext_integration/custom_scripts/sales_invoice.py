import frappe
from frappe import _
from frappe.utils import flt

from xero_erpnext_integration.xero_erpnext_integration.apis import zatca


def before_submit(doc, method=None):
	"""An invoice imported as a Xero draft is submitted here automatically once it is approved
	in Xero. Submitting it by hand would leave it final in ERPNext but a draft in Xero.

	Invoices imported from Xero go to ZATCA from the start date in Xero Settings on."""
	zatca.skip_zatca_for_imported(doc)

	if frappe.flags.in_xero_import:
		return
	if doc.get("custom_imported_from_xero") and zatca.handled_by_zatca(doc):
		zatca.set_customer_address(doc)
		reason = zatca.hold_reason(doc)
		if reason:
			frappe.throw(reason, title=_("Not ready for ZATCA"))
	if doc.get("is_return"):
		return
	if not doc.get("custom_imported_from_xero") or not doc.get("custom_xero_invoice_number"):
		return

	status = _xero_invoice_status(doc.custom_xero_invoice_number)
	if status in ("DRAFT", "SUBMITTED"):
		frappe.throw(
			_(
				"This invoice is still a draft in Xero. Approve it in Xero; it is then submitted here automatically."
			),
			title=_("Approve in Xero"),
		)
	if status in ("VOIDED", "DELETED"):
		frappe.throw(_("This invoice was {0} in Xero").format(status.lower()))


def _xero_invoice_status(invoice_id):
	"""Current Xero status, or None when Xero cannot be reached (then the submit is allowed)"""
	try:
		from xero_erpnext_integration.xero_erpnext_integration.apis.base import get_xero_client

		response = get_xero_client().make_request("GET", f"/Invoices/{invoice_id}") or {}
		return ((response.get("Invoices") or [{}])[0]).get("Status")
	except Exception:
		frappe.log_error(title="Xero Invoice Status", message=frappe.get_traceback())
		return None


def on_submit(doc, method=None):
	"""Send the invoice to Xero when it is submitted in ERPNext.

	Runs inside the submit: if Xero rejects the invoice, the submit is rolled back,
	so ERPNext and Xero never disagree about which invoices are final.

	With ZATCA Phase 2 on, the invoice waits for ZATCA instead: it goes to Xero once
	ZATCA has accepted it (apis/zatca.py), so a rejected invoice never reaches Xero.
	"""
	if not should_push(doc):
		return

	if zatca.handled_by_zatca(doc):
		frappe.msgprint(
			_("Sent to Xero automatically once ZATCA has accepted it."), indicator="blue", alert=True
		)
		return

	push_to_xero(doc)


def should_push(doc):
	if frappe.flags.in_xero_import or doc.get("custom_imported_from_xero") or doc.get("custom_do_not_sync_to_xero"):
		return False
	settings = frappe.get_cached_doc("Xero Settings")
	return bool(settings.enable) and not settings.get("disable_push_to_xero")


def push_to_xero(doc):
	"""Create (or update) the invoice or credit note in Xero. Raises on a Xero error."""
	if doc.get("is_return"):
		_push_credit_note(doc)
		return

	if flt(doc.grand_total) <= 0:
		frappe.msgprint(
			_("Not sent to Xero: the invoice total is 0 (Xero would mark it as Paid)."),
			indicator="orange",
			alert=True,
		)
		return

	from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice

	create_invoice(doc, update_invoice=bool(doc.get("custom_xero_invoice_number")))
	frappe.msgprint(_("Invoice sent to Xero"), indicator="green", alert=True)


def _push_credit_note(doc):
	from xero_erpnext_integration.xero_erpnext_integration.apis.credit_note import (
		original_invoice_xero_id,
		push_credit_note,
	)

	if not original_invoice_xero_id(doc):
		frappe.msgprint(
			_("Credit note not sent to Xero: the original invoice is not in Xero."), indicator="orange", alert=True
		)
		return
	if not flt(doc.grand_total):
		frappe.msgprint(_("Credit note not sent to Xero: the total is 0."), indicator="orange", alert=True)
		return

	result = push_credit_note(doc)
	if result.get("allocated"):
		message = _("Credit note sent to Xero and applied to the original invoice")
	else:
		message = _("Credit note sent to Xero")
	frappe.msgprint(message, indicator="green", alert=True)


def on_cancel(doc, method=None):
	"""Cancel invoice in Xero when cancelled in ERPNext"""
	# Skip if no Xero integration or invoice not synced
	if not doc.custom_xero_invoice_number or doc.custom_do_not_sync_to_xero:
		return

	try:
		if doc.get("is_return"):
			from xero_erpnext_integration.xero_erpnext_integration.apis.credit_note import (
				void_credit_note_in_xero as cancel_in_xero,
			)
		else:
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
				cancel_invoice_in_xero as cancel_in_xero,
			)

		result = cancel_in_xero(doc.custom_xero_invoice_number)
		if result and result.get("status") == "success":
			frappe.msgprint(_("Cancelled in Xero too"), indicator="green", alert=True)
		elif result and result.get("status") == "info":
			# Already VOIDED/PAID in Xero (e.g. this cancel came from a Xero void)
			pass
		else:
			frappe.log_error(
				f"Failed to cancel invoice {doc.name} in Xero: {result.get('message') if result else 'Unknown error'}",
				"Xero Cancel Invoice",
			)
			frappe.msgprint(
				_(
					"Warning: Invoice was cancelled in ERPNext but could not be cancelled in Xero. Please check Error Log."
				),
				title=_("Warning"),
				indicator="orange",
			)
	except Exception as e:
		frappe.log_error(f"Error cancelling invoice {doc.name} in Xero: {str(e)}", "Xero Cancel Invoice")
		frappe.msgprint(
			_(
				"Warning: Invoice was cancelled in ERPNext but could not be cancelled in Xero. Please check Error Log."
			),
			title=_("Warning"),
			indicator="orange",
		)
