import base64
import hashlib
import hmac
import json

import frappe
from frappe import _


@frappe.whitelist(allow_guest=True, methods=["GET", "POST"])
def webhook():
	"""Main Xero webhook endpoint"""
	try:
		request = frappe.local.request

		# Handle GET request for "intent to receive" challenge
		if request.method == "GET":
			return handle_intent_to_receive()

		# Handle POST request for actual webhook events
		elif request.method == "POST":
			return handle_webhook_event()

		frappe.local.response.http_status_code = 405
		return "Method Not Allowed"

	except Exception as e:
		frappe.log_error(f"Xero Webhook Error: {str(e)}", "Xero Webhook Handler")
		frappe.local.response.http_status_code = 500
		return "Internal Server Error"


def handle_intent_to_receive():
	"""Handle Xero's intent to receive challenge (GET request)"""
	try:
		request = frappe.local.request

		# Get the challenge parameter from query string
		challenge = request.args.get("challenge")
		if not challenge:
			frappe.local.response.http_status_code = 400
			return "Bad Request"

		# Return the challenge value directly - Xero expects plain text response
		return challenge

	except Exception as e:
		frappe.log_error(f"Error handling intent to receive: {str(e)}", "Xero Webhook")
		frappe.local.response.http_status_code = 500
		return "Internal Server Error"


def handle_webhook_event():
	"""Handle actual webhook events (POST request)"""
	try:
		settings = frappe.get_single("Xero Settings")
		webhook_key = settings.webhook_secret
		request = frappe.local.request

		# Verify webhook signature
		provided_signature = request.headers.get("X-Xero-Signature")
		if not provided_signature:
			frappe.local.response.http_status_code = 401
			return "Unauthorized"

		hashed = hmac.new(bytes(webhook_key, "utf8"), request.data, hashlib.sha256)
		generated_signature = base64.b64encode(hashed.digest()).decode("utf-8")

		if not hmac.compare_digest(provided_signature, generated_signature):
			frappe.local.response.http_status_code = 401
			return "Unauthorized"

		# Process webhook payload
		try:
			# Try calling json() method first
			req_data = request.json() if callable(request.json) else request.json
		except (ValueError, AttributeError):
			# Fallback to getting json data from request
			req_data = frappe.local.form_dict

		# Xero needs a reply within 5 seconds, so do the work in the background
		if req_data.get("events"):
			frappe.enqueue(
				"xero_erpnext_integration.xero_erpnext_integration.apis.webhook.process_webhook_events",
				queue="short",
				events=req_data["events"],
			)

		frappe.local.response.http_status_code = 200
		return "OK"

	except Exception as e:
		frappe.log_error(f"Error handling webhook event: {str(e)}", "Xero Webhook Handler")
		frappe.local.response.http_status_code = 500
		return "Internal Server Error"


def process_webhook_events(events):
	"""Background job: webhook requests run as Guest, so switch to Administrator"""
	frappe.set_user("Administrator")
	tenant_id = frappe.db.get_single_value("Xero Settings", "tenant_id")
	for event in events or []:
		if tenant_id and event.get("tenantId") and event.get("tenantId") != tenant_id:
			continue
		process_webhook_event(event)
		frappe.db.commit()


def process_webhook_event(event):
	"""Process individual webhook event"""
	try:
		event_category = event.get("eventCategory")
		event_type = event.get("eventType")
		resource_id = event.get("resourceId")

		# Invoice created or changed in Xero (new, approved, paid, voided...)
		if event_category == "INVOICE" and event_type in ("CREATE", "UPDATE"):
			update_invoice_from_xero(resource_id)
		elif event_category == "CONTACT" and event_type in ("CREATE", "UPDATE"):
			update_customer_from_xero(resource_id)

	except Exception as e:
		frappe.log_error(title="Xero Webhook Event Processing", message=f"Error processing webhook event: {str(e)}")


def update_invoice_from_xero(invoice_id):
	"""Create / update / pay / cancel the ERPNext invoice for a Xero invoice"""
	try:
		from .invoice_import import sync_invoice_from_xero

		return sync_invoice_from_xero(invoice_id=invoice_id)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Xero Webhook",
			message=f"Error syncing Xero invoice {invoice_id}: {frappe.get_traceback()}",
		)


def update_customer_from_xero(contact_id):
	"""Create / link the ERPNext Customer for a Xero contact marked as customer"""
	settings = frappe.get_single("Xero Settings")
	if not settings.enable or not settings.get("import_invoices_from_xero"):
		return
	try:
		from .base import get_xero_client
		from .invoice_import import get_or_create_customer

		client = get_xero_client()
		contacts = (client.make_request("GET", f"/Contacts/{contact_id}") or {}).get("Contacts") or []
		if contacts and contacts[0].get("IsCustomer"):
			return get_or_create_customer(contacts[0], frappe._dict(auto_create_customers=1), client)
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title="Xero Webhook",
			message=f"Error syncing Xero contact {contact_id}: {frappe.get_traceback()}",
		)
