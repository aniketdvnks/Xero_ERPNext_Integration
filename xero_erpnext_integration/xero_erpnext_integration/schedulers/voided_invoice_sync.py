from datetime import datetime, timedelta

import frappe

from ..apis.base import get_xero_client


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
			frappe.log_error(
				f"No ERPNext invoice found for Xero invoice {invoice_id} ({invoice_number})",
				"Voided Invoice Sync",
			)
			return

		sales_invoice = sales_invoices[0]

		# Check if invoice is already cancelled
		if sales_invoice["docstatus"] == 2:
			frappe.log_error(f"Invoice {sales_invoice['name']} is already cancelled", "Voided Invoice Sync")
			return

		# Check if invoice is not submitted
		if sales_invoice["docstatus"] != 1:
			frappe.log_error(
				f"Invoice {sales_invoice['name']} is not submitted, cannot cancel", "Voided Invoice Sync"
			)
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

		# Cancel the invoice
		sales_invoice_doc.cancel()

		# Add a comment about the cancellation
		sales_invoice_doc.add_comment(
			"Comment",
			f"Invoice cancelled automatically via scheduler due to VOID status in Xero (Invoice ID: {xero_invoice_id}, Number: {xero_invoice_number})",
		)

		frappe.log_error(
			f"Successfully cancelled invoice {sales_invoice['name']} due to VOID in Xero",
			"Voided Invoice Sync Success",
		)

	except Exception as e:
		frappe.log_error(f"Error cancelling invoice {sales_invoice['name']}: {str(e)}", "Voided Invoice Sync")
