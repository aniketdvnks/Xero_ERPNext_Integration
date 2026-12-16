import frappe
from . import zatca
from .base import get_xero_client
from .zatca import zatca_reference
from datetime import datetime
from frappe import _
from frappe.utils import flt, getdate, sbool
import re

XERO_ID_BATCH_SIZE = 50


@frappe.whitelist()
def sync_invoice_payments():
	"""Sync payment status from Xero and create payment entries for paid invoices"""
	try:
		# Get unpaid invoices from ERPNext that have Xero invoice numbers
		unpaid_invoices = frappe.get_all("Sales Invoice",
			filters={
				"custom_xero_invoice_number": ["is", "set"],
				"status": ["in", ["Draft", "Unpaid", "Overdue", "Partly Paid"]],
				"is_return": 0,
			},
			fields=["name", "customer", "grand_total", "outstanding_amount", "custom_xero_invoice_number", "company"]
		)

		if not unpaid_invoices:
			return {
				"status": "success",
				"message": "No unpaid invoices found with Xero references"
			}

		erpnext_by_xero_id = {inv.get("custom_xero_invoice_number"): inv for inv in unpaid_invoices}
		invoice_ids = list(erpnext_by_xero_id)

		client = get_xero_client()
		processed_invoices = []

		# Query in batches so the URL stays within limits
		for i in range(0, len(invoice_ids), XERO_ID_BATCH_SIZE):
			batch = invoice_ids[i:i + XERO_ID_BATCH_SIZE]
			response = client.make_request("GET", "/Invoices", params={"IDs": ",".join(batch)}) or {}

			for xero_invoice in response.get("Invoices", []):
				erpnext_invoice = erpnext_by_xero_id.get(xero_invoice.get("InvoiceID"))
				if not erpnext_invoice:
					continue

				amount_paid = flt(xero_invoice.get("AmountPaid", 0))
				if xero_invoice.get("Status") in ["PAID", "AUTHORISED"] and amount_paid > 0:
					result = create_payment_entry_from_xero(erpnext_invoice, xero_invoice, amount_paid)
					processed_invoices.append({
						"invoice": erpnext_invoice.get("name"),
						"amount_paid": amount_paid,
						"result": (result or {}).get("status"),
					})

		return {
			"status": "success",
			"message": f"Processed {len(processed_invoices)} invoices",
			"data": processed_invoices
		}

	except Exception as e:
		frappe.log_error(title="Xero Payment Sync", message=f"Error syncing invoice payments: {str(e)}")
		return {
			"status": "error",
			"message": str(e)
		}


def _parse_xero_date(value):
	"""Xero dates look like /Date(1234567890000+0000)/"""
	match = re.search(r"/Date\((\d+)", value or "")
	if match:
		return datetime.utcfromtimestamp(int(match.group(1)) / 1000).strftime("%Y-%m-%d")
	return frappe.utils.today()


def _submit_draft_invoice(sales_invoice):
	"""Older invoices were sent to Xero while still drafts in ERPNext; submit before taking payment"""
	if sales_invoice.docstatus != 0:
		return
	if sales_invoice.get("workflow_state"):
		sales_invoice.workflow_state = "Submitted"
	# Already in Xero (and paid there): don't send it again on submit
	frappe.flags.in_xero_import = True
	try:
		sales_invoice.submit()
	finally:
		frappe.flags.in_xero_import = False


def create_payment_entry_from_xero(erpnext_invoice, xero_invoice, amount_paid):
	"""Create one Payment Entry per Xero payment that is not yet recorded in ERPNext"""
	try:
		invoice_id = xero_invoice.get("InvoiceID")
		client = get_xero_client()

		payments_response = client.make_request(
			"GET", "/Payments", params={"where": f'Invoice.InvoiceID==Guid("{invoice_id}")'}
		) or {}
		payments = [p for p in payments_response.get("Payments", []) if p.get("Status") != "DELETED"]

		if not payments:
			return {"status": "error", "message": "No payments found in Xero"}

		sales_invoice = frappe.get_doc("Sales Invoice", erpnext_invoice.get("name"))

		try:
			_submit_draft_invoice(sales_invoice)
		except Exception as workflow_error:
			frappe.log_error(
				title="Xero Payment Sync",
				message=f"Could not submit {sales_invoice.name} before recording Xero payment: {str(workflow_error)}"
			)
			return {"status": "error", "message": str(workflow_error)}

		paid_to_account = _get_paid_to_account(sales_invoice.company)
		if not paid_to_account:
			return {
				"status": "error",
				"message": f"No cash/bank account found for company {sales_invoice.company}"
			}

		created = []
		for payment in sorted(payments, key=lambda p: p.get("Date") or ""):
			payment_id = payment.get("PaymentID")

			# Already recorded (synced earlier, or pushed from ERPNext to Xero)?
			if payment_id and frappe.db.exists(
				"Payment Entry", {"custom_xero_payment_id": ["like", f"%{payment_id}%"], "docstatus": ["!=", 2]}
			):
				continue

			sales_invoice.reload()
			outstanding = flt(sales_invoice.outstanding_amount)
			if outstanding <= 0:
				break

			amount = min(flt(payment.get("Amount")), outstanding)
			if amount <= 0:
				continue

			payment_entry = _make_payment_entry(
				sales_invoice, paid_to_account, amount, _parse_xero_date(payment.get("Date")), payment_id
			)
			created.append(payment_entry.name)

		if not created:
			return {"status": "info", "message": "Payment already recorded"}

		return {
			"status": "success",
			"message": f"Payment Entry {', '.join(created)} created",
			"payment_entry": created[-1],
			"payment_entries": created,
		}

	except Exception as e:
		frappe.log_error(title="Xero Payment Entry Creation", message=f"Error creating payment entry: {str(e)}")
		return {
			"status": "error",
			"message": str(e)
		}


def _get_paid_to_account(company):
	company_doc = frappe.get_cached_doc("Company", company)
	if company_doc.get("default_cash_account"):
		return company_doc.default_cash_account
	if company_doc.get("default_bank_account"):
		return company_doc.default_bank_account

	cash_accounts = frappe.get_all("Account",
		filters={"company": company, "account_type": ["in", ["Cash", "Bank"]], "is_group": 0},
		pluck="name",
		limit=1
	)
	return cash_accounts[0] if cash_accounts else None


def _make_payment_entry(sales_invoice, paid_to_account, amount, payment_date, xero_payment_id):
	payment_entry = frappe.new_doc("Payment Entry")
	payment_entry.payment_type = "Receive"
	payment_entry.party_type = "Customer"
	payment_entry.party = sales_invoice.customer
	payment_entry.company = sales_invoice.company
	payment_entry.posting_date = payment_date
	payment_entry.paid_from = sales_invoice.debit_to
	payment_entry.paid_to = paid_to_account

	# Foreign-currency invoices (e.g. USD invoice in a SAR company): the receivable is
	# in invoice currency, the cash account usually in company currency.
	company_currency = frappe.get_cached_value("Company", sales_invoice.company, "default_currency")
	from_currency = frappe.get_cached_value("Account", sales_invoice.debit_to, "account_currency") or company_currency
	to_currency = frappe.get_cached_value("Account", paid_to_account, "account_currency") or company_currency
	source_rate = 1 if from_currency == company_currency else (flt(sales_invoice.conversion_rate) or 1)
	target_rate = source_rate if to_currency == from_currency else 1
	payment_entry.paid_from_account_currency = from_currency
	payment_entry.paid_to_account_currency = to_currency
	payment_entry.source_exchange_rate = source_rate
	payment_entry.target_exchange_rate = target_rate
	payment_entry.paid_amount = amount
	payment_entry.received_amount = flt(amount * source_rate / target_rate, 2)
	if frappe.db.exists("Mode of Payment", "Cash"):
		payment_entry.mode_of_payment = "Cash"
	payment_entry.reference_no = xero_payment_id or f"Xero-{sales_invoice.custom_xero_invoice_number[:8]}"
	payment_entry.reference_date = payment_date
	payment_entry.custom_xero_payment_id = xero_payment_id
	payment_entry.remarks = f"Payment synced from Xero for Invoice {sales_invoice.name}"

	payment_entry.append("references", {
		"reference_doctype": "Sales Invoice",
		"reference_name": sales_invoice.name,
		"allocated_amount": amount
	})

	payment_entry.insert(ignore_permissions=True)
	payment_entry.submit()
	return payment_entry


def xero_line_items(invoice):
	"""Xero LineItems for an ERPNext Sales Invoice (credit notes use positive quantities)"""
	line_items = []
	for item in invoice.items:
		line_item = {
			"Description": item.description or item.item_name,
			"Quantity": str(abs(flt(item.qty))),
			"UnitAmount": str(item.rate),
			"AccountCode": item.get("custom_account_code") or "200",
		}

		# ERPNext's `rate` is already discounted. Only send DiscountRate together
		# with the undiscounted price, otherwise Xero applies the discount twice.
		if item.get("discount_percentage") and item.get("price_list_rate"):
			line_item["UnitAmount"] = str(item.price_list_rate)
			line_item["DiscountRate"] = str(item.discount_percentage)

		line_items.append(line_item)
	return line_items



@frappe.whitelist()
def create_invoice(doc, method=None, update_invoice=False):
	"""Create invoice in Xero"""
	try:
		client = get_xero_client()

		update_invoice = sbool(update_invoice)

		if frappe.db.get_single_value("Xero Settings", "disable_push_to_xero"):
			frappe.throw(_("Pushing invoices to Xero is disabled in Xero Settings"))

		# Get the Sales Invoice document
		if getattr(doc, "doctype", None) == "Sales Invoice":
			invoice = doc
		else:
			invoice = frappe.get_doc("Sales Invoice", doc)

		if flt(invoice.grand_total) <= 0:
			frappe.throw(_("Invoices with a total of 0 are not sent to Xero (Xero would mark them as Paid)"))

		# With ZATCA Phase 2 on, only invoices ZATCA has accepted may go to Xero
		zatca.check_can_push(invoice)

		# Get customer contact ID from Xero
		contact_id = get_customer_contact_id(invoice.customer)
		if not contact_id:
			frappe.throw(
				_(
					"Customer {0} is not linked to a Xero contact. Click 'Sync Contact in Xero', "
					"or tick 'Do not sync to Xero' on this invoice."
				).format(invoice.customer)
			)

		line_items = xero_line_items(invoice)

		if not invoice.posting_date:
			frappe.throw(_("Posting date is required for invoice {0}").format(invoice.name))
		if not invoice.due_date:
			frappe.throw(_("Due date is required for invoice {0}").format(invoice.name))

		# Prepare invoice data
		invoice_data = {
			"Type": "ACCREC",
			"Contact": {
				"ContactID": contact_id
			},
			"InvoiceNumber": invoice.name,  # Use Sales Invoice name as invoice number
			"DateString": getdate(invoice.posting_date).strftime("%Y-%m-%d"),
			"DueDateString": getdate(invoice.due_date).strftime("%Y-%m-%d"),
			"LineAmountTypes": "Exclusive",
			"LineItems": line_items,
			"Reference": zatca_reference(invoice.name),
			"Status": "AUTHORISED"
		}

		# Add currency if different from base currency
		if invoice.currency and invoice.currency != frappe.get_cached_value("Company", invoice.company, "default_currency"):
			invoice_data["CurrencyCode"] = invoice.currency

		data = {"Invoices": [invoice_data]}
		try:
			# Once an invoice exists in Xero always update it; POSTing to /Invoices
			# without the ID would create a duplicate invoice in Xero.
			if invoice.custom_xero_invoice_number:
				response = client.make_request("POST", f"/Invoices/{invoice.custom_xero_invoice_number}", data=data)
			else:
				response = client.make_request("POST", "/Invoices", data=data)
		except Exception as api_error:
			frappe.log_error(title="Xero API Call", message=f"Xero API call failed: {str(api_error)}")
			frappe.throw(_("Failed to communicate with Xero API: {0}").format(str(api_error)))

		if response and "Invoices" in response:
			xero_invoice = response["Invoices"][0]

			xero_invoice_id = xero_invoice.get("InvoiceID")
			if xero_invoice_id and not invoice.custom_xero_invoice_number:
				frappe.db.set_value(
					"Sales Invoice", invoice.name, "custom_xero_invoice_number", xero_invoice_id,
					update_modified=False,
				)

			return {
				"status": "success",
				"data": xero_invoice,
				"message": f"Invoice created in Xero with ID: {xero_invoice.get('InvoiceID')}"
			}

		return {
			"status": "error",
			"message": "Failed to create invoice in Xero"
		}

	except Exception as e:
		frappe.log_error(title="Xero Create Invoice", message=f"Failed to create invoice in Xero: {str(e)}")
		frappe.throw(_("Failed to create invoice in Xero: {0}").format(str(e)))

@frappe.whitelist()
def fetch_xero_contacts(contact_person):
	"""Fetch contacts from Xero and filter by similar names to contact person"""
	try:
		client = get_xero_client()
		response = client.make_request("GET", "/Contacts")

		xero_contacts = response.get("Contacts", [])
		contact_doc = frappe.get_doc("Contact", contact_person)
		contact_name = contact_doc.name or ""

		# Filter contacts with similar names
		similar_contacts = []
		for contact in xero_contacts:
			xero_name = contact.get("Name", "").lower()
			contact_name_lower = contact_name.lower()

			# Simple similarity check - contains or partial match
			if (xero_name in contact_name_lower or
				contact_name_lower in xero_name or
				any(word in xero_name for word in contact_name_lower.split() if len(word) > 2)):
				similar_contacts.append(contact)

		return similar_contacts

	except Exception as e:
		frappe.log_error(title="Fetch Xero Contacts", message=f"Failed to fetch Xero contacts: {str(e)}")
		return []

@frappe.whitelist()
def create_contact_and_map(contact_person, sales_invoice):
	"""Create contact in Xero using ERPNext contact details and map it"""
	try:
		# Get contact details from ERPNext
		contact_doc = frappe.get_doc("Contact", contact_person)

		# Check customer and supplier links
		is_customer = False
		is_supplier = False

		if hasattr(contact_doc, 'links') and contact_doc.links:
			for link in contact_doc.links:
				if link.link_doctype == "Customer":
					is_customer = True
				if link.link_doctype == "Supplier":
					is_supplier = True

		# Create contact in Xero
		client = get_xero_client()
		contact_data = {
			"Name": contact_doc.name,
			"FirstName": contact_doc.first_name or "",
			"LastName": contact_doc.last_name or "",
			"EmailAddress": contact_doc.email_id or "",
			"AccountNumber": contact_doc.custom_account_number or contact_doc.name,
			"IsCustomer": is_customer,
			"IsSupplier": is_supplier,
			"Addresses": [
				{
					"AddressType": "STREET",
					"AddressLine1": contact_doc.address or "",
				}
			],
			"Phones": [
				{
					"PhoneType": "DEFAULT",
					"PhoneNumber": contact_doc.phone or contact_doc.mobile_no or ""
				}
			]
		}

		data = {"Contacts": [contact_data]}
		response = client.make_request("POST", "/Contacts", data=data)

		if response and response.get("Contacts"):
			contact_id = response["Contacts"][0].get("ContactID")

			# Map the contact
			map_result = map_contact_to_xero(contact_id, contact_person, sales_invoice)

			if map_result:
				return {
					"status": "success",
					"contact_id": contact_id,
					"message": "Contact created and mapped successfully"
				}

		return {
			"status": "error",
			"message": "Failed to create contact in Xero"
		}

	except Exception as e:
		frappe.log_error(title="Create Contact and Map", message=f"Failed to create and map contact: {str(e)}")
		return {
			"status": "error",
			"message": str(e)
		}

@frappe.whitelist()
def map_contact_to_xero(contact_id, contact_person, sales_invoice):
	"""Map contact to Xero by setting contact_id in Contact and Sales Invoice"""
	try:
		# Update Contact with Xero contact ID
		contact_doc = frappe.get_doc("Contact", contact_person)
		contact_doc.custom_contact_id = contact_id
		contact_doc.custom_send_to_xero = 1
		contact_doc.save()

		# Update Sales Invoice with Xero contact ID
		sales_invoice_doc = frappe.get_doc("Sales Invoice", sales_invoice)
		sales_invoice_doc.custom_contact_id = contact_id
		sales_invoice_doc.save()

		return True

	except Exception as e:
		frappe.log_error(title="Map Contact to Xero", message=f"Failed to map contact: {str(e)}")
		return False

@frappe.whitelist()
def cancel_invoice_in_xero(xero_invoice_id):
	"""Cancel/void an invoice in Xero"""
	try:
		client = get_xero_client()

		# First, get the current invoice to check its status
		response = client.make_request("GET", f"/Invoices/{xero_invoice_id}")

		if not response or "Invoices" not in response:
			return {
				"status": "error",
				"message": "Invoice not found in Xero"
			}

		current_invoice = response["Invoices"][0]
		current_status = current_invoice.get("Status")

		# Check if invoice can be voided
		if current_status in ["PAID", "VOIDED"]:
			return {
				"status": "info",
				"message": f"Invoice cannot be cancelled as it is already {current_status}"
			}

		# Void the invoice
		invoice_data = {
			"InvoiceID": xero_invoice_id,
			"Status": "VOIDED"
		}

		data = {"Invoices": [invoice_data]}
		response = client.make_request("POST", "/Invoices", data=data)

		if response and "Invoices" in response:
			voided_invoice = response["Invoices"][0]
			return {
				"status": "success",
				"message": f"Invoice {xero_invoice_id} cancelled successfully in Xero",
				"data": voided_invoice
			}

		return {
			"status": "error",
			"message": "Failed to cancel invoice in Xero"
		}

	except Exception as e:
		frappe.log_error(
			title="Xero Cancel Invoice",
			message=f"Failed to cancel invoice {xero_invoice_id} in Xero: {str(e)}"
		)
		return {
			"status": "error",
			"message": str(e)
		}

@frappe.whitelist()
def get_customer_contact_id(customer):
	"""Get customer contact ID from Xero"""
	try:
		customer_doc = frappe.get_doc('Customer', customer)
		if customer_doc.get('custom_contact_id'):
			return customer_doc.get('custom_contact_id')

		dynamic_links = frappe.get_all('Dynamic Link',
			filters={
				'link_doctype': 'Customer',
				'link_name': customer,
				'parenttype': 'Contact'
			},
			fields=['parent'],
			limit=1
		)

		if dynamic_links:
			contact_name = dynamic_links[0].parent
			contact = frappe.get_doc('Contact', contact_name)
			return contact.get('custom_contact_id')

		return None
	except Exception as e:
		frappe.throw(_("Error getting contact id for the selected customer"))
