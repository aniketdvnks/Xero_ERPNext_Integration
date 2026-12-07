import frappe
from frappe import _
from frappe.utils import flt


def before_submit(doc, method=None):
	"""Validate before submitting Sales Invoice"""
	# Skip validation if sync is disabled
	if doc.custom_do_not_sync_to_xero:
		return

	# Check if contact ID exists
	if doc.custom_contact_id:
		return

	# Validate required fields for Xero integration
	if not doc.customer or not doc.contact_person:
		frappe.throw(
			_(
				"Customer and Contact Person are required for Xero integration.<br>"
				"Please set these fields or check 'Do not Sync to Xero' to proceed."
			)
		)

	# Contact ID missing but required fields present
	frappe.throw(
		_(
			"Xero Contact ID is not found for customer: {0}<br><br>"
			"Please click the 'Update Contact' button to map or create the contact in Xero."
		).format(doc.customer)
	)


def on_submit(doc, method=None):
	"""Send the invoice to Xero when it is submitted in ERPNext.

	Runs inside the submit: if Xero rejects the invoice, the submit is rolled back,
	so ERPNext and Xero never disagree about which invoices are final.
	"""
	if frappe.flags.in_xero_import or doc.get("custom_imported_from_xero") or doc.get("custom_do_not_sync_to_xero"):
		return

	settings = frappe.get_cached_doc("Xero Settings")
	if not settings.enable or settings.get("disable_push_to_xero"):
		return

	if doc.get("is_return"):
		frappe.msgprint(_("Credit notes are not sent to Xero."), indicator="orange", alert=True)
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


def on_cancel(doc, method=None):
	"""Cancel invoice in Xero when cancelled in ERPNext"""
	# Skip if no Xero integration or invoice not synced
	if not doc.custom_xero_invoice_number or doc.custom_do_not_sync_to_xero:
		return

	try:
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
			cancel_invoice_in_xero,
		)

		result = cancel_invoice_in_xero(doc.custom_xero_invoice_number)
		if result and result.get("status") == "success":
			frappe.msgprint(
				_("Invoice cancelled successfully in Xero"), title=_("Success"), indicator="green"
			)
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
