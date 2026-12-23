# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

"""Tests for importing Xero sales invoices (ACCREC) into ERPNext."""

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt, get_datetime

from xero_erpnext_integration.xero_erpnext_integration.apis import invoice_import
from xero_erpnext_integration.xero_erpnext_integration.apis.invoice_import import (
	DEFAULT_ITEM_CODE,
	XeroImportError,
	sync_invoice_from_xero,
)

IMPORT_CLIENT_PATH = "xero_erpnext_integration.xero_erpnext_integration.apis.invoice_import.get_xero_client"
SALES_INVOICE_CLIENT_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_xero_client"
)

COMPANY = "Xero Test Co"
INCOME_ACCOUNT = "Sales - XTC"
TAX_ACCOUNT = "Xero Sales Tax - XTC"
COST_CENTER = "Main - XTC"
TAX_TYPE = "OUTPUT"
TAX_RATE = 10.0
ACCOUNT_CODE = "200"
CUSTOMER_GROUP = "Commercial"
TERRITORY = "United States"


def _uid():
	return frappe.generate_hash(length=10)


def _line(description, qty, unit, item_code=None, tax_type=TAX_TYPE, inclusive=False, tax_rate=TAX_RATE):
	gross = flt(qty * unit, 2)
	if inclusive:
		tax = flt(gross * tax_rate / (100 + tax_rate), 2)
	else:
		tax = flt(gross * tax_rate / 100, 2)
	line = {
		"Description": description,
		"Quantity": qty,
		"UnitAmount": unit,
		"AccountCode": ACCOUNT_CODE,
		"TaxType": tax_type,
		"TaxAmount": tax,
		"LineAmount": gross,
	}
	if item_code:
		line["ItemCode"] = item_code
	return line


def make_xero_invoice(
	lines,
	contact_id=None,
	contact_name=None,
	status="AUTHORISED",
	inclusive=False,
	amount_paid=0,
	total_offset=0,
	reference=None,
	invoice_type="ACCREC",
	date="2026-11-01T00:00:00",
	invoice_id=None,
	invoice_number=None,
):
	total_tax = flt(sum(flt(l["TaxAmount"]) for l in lines), 2)
	line_total = flt(sum(flt(l["LineAmount"]) for l in lines), 2)
	if inclusive:
		total = line_total
		sub_total = flt(line_total - total_tax, 2)
	else:
		sub_total = line_total
		total = flt(line_total + total_tax, 2)
	uid = _uid()
	invoice = {
		"Type": invoice_type,
		"InvoiceID": invoice_id or frappe.generate_hash(length=32),
		"InvoiceNumber": invoice_number or f"INV-{uid}",
		"Status": status,
		"DateString": date,
		"DueDateString": "2026-12-01T00:00:00",
		"LineAmountTypes": "Inclusive" if inclusive else "Exclusive",
		"Contact": {
			"ContactID": contact_id or frappe.generate_hash(length=32),
			"Name": contact_name or f"_XeroImport Customer {uid}",
		},
		"LineItems": lines,
		"SubTotal": sub_total,
		"TotalTax": total_tax,
		"Total": flt(total + total_offset, 2),
		"AmountPaid": amount_paid,
		"AmountDue": flt(total - amount_paid, 2),
		"CurrencyCode": "USD",
	}
	if reference:
		invoice["Reference"] = reference
	return invoice


def configure_settings(**overrides):
	settings = frappe.get_single("Xero Settings")
	values = {
		"enable": 1,
		"import_invoices_from_xero": 1,
		"import_draft_invoices": 0,
		"import_from_date": None,
		"zatca_from_date": None,
		"default_company": COMPANY,
		"default_income_account": INCOME_ACCOUNT,
		"default_cost_center": COST_CENTER,
		"default_item": None,
		"auto_create_customers": 1,
		"auto_create_items": 1,
		"last_import_sync": None,
		"last_master_sync": "2026-12-01 00:00:00",
	}
	values.update(overrides)
	settings.update(values)
	settings.set(
		"tax_mapping",
		[
			{
				"xero_tax_type": TAX_TYPE,
				"xero_tax_name": "Sales Tax 10%",
				"tax_rate": TAX_RATE,
				"tax_account": TAX_ACCOUNT,
			}
		],
	)
	settings.set(
		"account_mapping",
		[{"xero_account_code": ACCOUNT_CODE, "xero_account_name": "Sales", "income_account": INCOME_ACCOUNT}],
	)
	settings.flags.ignore_permissions = True
	settings.save()
	return settings


def ensure_selling_price_list():
	"""A normal ERPNext site has a default selling price list from the setup wizard"""
	if not frappe.db.exists("Price List", "Standard Selling"):
		frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": "Standard Selling",
				"currency": "USD",
				"selling": 1,
				"enabled": 1,
			}
		).insert(ignore_permissions=True)
	if not frappe.db.get_single_value("Selling Settings", "selling_price_list"):
		frappe.db.set_single_value("Selling Settings", "selling_price_list", "Standard Selling")


class XeroImportTestCase(FrappeTestCase):
	"""Common setup: configured Xero Settings and a mocked Xero client"""

	def setUp(self):
		ensure_selling_price_list()
		frappe.cache().delete_value("xero_base_currency")
		self.addCleanup(frappe.cache().delete_value, "xero_base_currency")
		self.settings = configure_settings()
		self.responses = {}
		self.client = MagicMock()
		self.client.settings = self.settings
		self.client.access_token = "test-token"
		self.client.make_request.side_effect = self._fake_request

		patcher = patch(SALES_INVOICE_CLIENT_PATH, return_value=self.client)
		patcher.start()
		self.addCleanup(patcher.stop)

	def _fake_request(self, method, endpoint, data=None, params=None, headers=None):
		if endpoint in self.responses:
			value = self.responses[endpoint]
			return value(method, endpoint, data, params, headers) if callable(value) else value
		if method == "GET" and endpoint.startswith("/Invoices/"):
			# cancel_invoice_in_xero checks the current status first
			return {"Invoices": [{"InvoiceID": endpoint.split("/")[-1], "Status": "VOIDED"}]}
		return {}

	def sync(self, xero_invoice):
		return sync_invoice_from_xero(xero_invoice=xero_invoice, client=self.client)

	@staticmethod
	def invoices_for(xero_invoice):
		return frappe.get_all(
			"Sales Invoice",
			filters={"custom_xero_invoice_number": xero_invoice["InvoiceID"]},
			pluck="name",
		)


class TestSyncInvoiceFromXero(XeroImportTestCase):
	# 1
	def test_authorised_exclusive_invoice_is_created_and_submitted(self):
		lines = [_line("Consulting", 2, 150), _line("Support", 1, 99.5)]
		xero_invoice = make_xero_invoice(lines)
		contact = xero_invoice["Contact"]

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.workflow_state, "Submitted")
		self.assertEqual(doc.company, COMPANY)
		self.assertEqual(doc.custom_imported_from_xero, 1)
		self.assertEqual(doc.custom_xero_invoice_number, xero_invoice["InvoiceID"])
		self.assertEqual(doc.custom_xero_invoice_no, xero_invoice["InvoiceNumber"])
		self.assertEqual(doc.custom_contact_id, contact["ContactID"])
		self.assertEqual(str(doc.posting_date), "2026-11-01")
		self.assertEqual(str(doc.due_date), "2026-12-01")
		self.assertAlmostEqual(flt(doc.grand_total), xero_invoice["Total"], places=2)
		self.assertAlmostEqual(flt(doc.net_total), xero_invoice["SubTotal"], places=2)

		self.assertEqual(len(doc.taxes), 1)
		tax = doc.taxes[0]
		self.assertEqual(tax.charge_type, "Actual")
		self.assertEqual(tax.account_head, TAX_ACCOUNT)
		self.assertAlmostEqual(flt(tax.tax_amount), xero_invoice["TotalTax"], places=2)

		self.assertEqual(len(doc.items), 2)
		self.assertAlmostEqual(flt(doc.items[0].rate), 150, places=2)
		self.assertEqual(flt(doc.items[0].qty), 2)
		self.assertAlmostEqual(flt(doc.items[1].rate), 99.5, places=2)
		for item in doc.items:
			self.assertEqual(item.income_account, INCOME_ACCOUNT)
			self.assertEqual(item.cost_center, COST_CENTER)

		customer = frappe.get_doc("Customer", doc.customer)
		self.assertEqual(customer.customer_name, contact["Name"])
		self.assertEqual(customer.custom_contact_id, contact["ContactID"])

	# 2
	def test_same_invoice_synced_twice_is_not_duplicated(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])

		first = self.sync(xero_invoice)
		second = self.sync(xero_invoice)

		self.assertEqual(first["status"], "created", first)
		self.assertEqual(second["status"], "skipped", second)
		self.assertEqual(second["message"], "Already in ERPNext")
		self.assertEqual(second["sales_invoice"], first["sales_invoice"])
		self.assertEqual(len(self.invoices_for(xero_invoice)), 1)

	# 3
	def test_missing_item_is_created_and_lines_without_code_use_default_item(self):
		item_code = f"XT-ITEM-{_uid()}"
		self.responses[f"/Items/{item_code}"] = {
			"Items": [{"Code": item_code, "Name": "Widget Pro", "Description": "Widget from Xero"}]
		}
		self.assertFalse(frappe.db.exists("Item", item_code))
		xero_invoice = make_xero_invoice(
			[_line("Widget", 3, 20, item_code=item_code), _line("Misc service", 1, 50)]
		)

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		item = frappe.get_doc("Item", item_code)
		self.assertEqual(item.item_name, "Widget Pro")
		self.assertEqual(item.is_stock_item, 0)
		self.assertEqual(item.is_sales_item, 1)
		self.assertTrue(frappe.db.exists("Item", DEFAULT_ITEM_CODE))
		self.assertEqual(frappe.db.get_single_value("Xero Settings", "default_item"), DEFAULT_ITEM_CODE)

		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual([i.item_code for i in doc.items], [item_code, DEFAULT_ITEM_CODE])
		self.assertEqual(doc.items[1].description, "Misc service")
		self.client.make_request.assert_any_call("GET", f"/Items/{item_code}")

	# 4
	def test_existing_customer_is_matched_by_contact_id(self):
		contact_id = frappe.generate_hash(length=32)
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"_XeroImport Existing {_uid()}",
				"customer_type": "Company",
				"customer_group": CUSTOMER_GROUP,
				"territory": TERRITORY,
				"custom_contact_id": contact_id,
			}
		).insert(ignore_permissions=True)
		customers_before = frappe.db.count("Customer")

		xero_invoice = make_xero_invoice(
			[_line("Consulting", 1, 100)], contact_id=contact_id, contact_name=f"Different Name {_uid()}"
		)
		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		self.assertEqual(frappe.db.get_value("Sales Invoice", result["sales_invoice"], "customer"), customer.name)
		self.assertEqual(frappe.db.count("Customer"), customers_before)

	# 5
	def test_unmapped_tax_type_raises_and_creates_nothing(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100, tax_type="UNMAPPED_TAX")])

		with self.assertRaises(XeroImportError):
			self.sync(xero_invoice)

		self.assertTrue(issubclass(XeroImportError, frappe.ValidationError))
		self.assertEqual(self.invoices_for(xero_invoice), [])

	# 6
	def test_inclusive_amounts_are_converted_to_net_rates(self):
		lines = [_line("Gadget", 2, 55, inclusive=True), _line("Install", 1, 110, inclusive=True)]
		xero_invoice = make_xero_invoice(lines, inclusive=True)

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.docstatus, 1)
		# 110 incl. 10% tax -> 100 net -> 50 per unit
		self.assertAlmostEqual(flt(doc.items[0].rate), 50, places=2)
		self.assertAlmostEqual(flt(doc.items[1].rate), 100, places=2)
		self.assertAlmostEqual(flt(doc.net_total), xero_invoice["SubTotal"], places=2)
		self.assertAlmostEqual(flt(doc.total_taxes_and_charges), xero_invoice["TotalTax"], places=2)
		self.assertAlmostEqual(flt(doc.grand_total), xero_invoice["Total"], places=2)

	# 7
	def test_draft_invoice_import_then_authorised_rebuilds_and_submits(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)], status="DRAFT")

		skipped = self.sync(xero_invoice)
		self.assertEqual(skipped["status"], "skipped", skipped)
		self.assertEqual(self.invoices_for(xero_invoice), [])

		self.settings.import_draft_invoices = 1
		draft = self.sync(xero_invoice)
		self.assertEqual(draft["status"], "draft", draft)
		doc = frappe.get_doc("Sales Invoice", draft["sales_invoice"])
		self.assertEqual(doc.docstatus, 0)
		self.assertEqual(doc.workflow_state, "Draft")
		self.assertEqual(len(doc.items), 1)

		# Edited and approved in Xero: extra line, now AUTHORISED
		authorised = dict(xero_invoice)
		authorised_lines = [_line("Consulting", 1, 100), _line("Extra", 2, 25)]
		authorised.update(
			make_xero_invoice(authorised_lines, invoice_id=xero_invoice["InvoiceID"], contact_id=xero_invoice["Contact"]["ContactID"], contact_name=xero_invoice["Contact"]["Name"], invoice_number=xero_invoice["InvoiceNumber"])
		)
		updated = self.sync(authorised)

		self.assertEqual(updated["status"], "updated", updated)
		self.assertEqual(updated["sales_invoice"], doc.name)
		doc.reload()
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.workflow_state, "Submitted")
		self.assertEqual(len(doc.items), 2)
		self.assertAlmostEqual(flt(doc.grand_total), authorised["Total"], places=2)
		self.assertEqual(len(self.invoices_for(xero_invoice)), 1)

	# 8
	def test_total_mismatch_keeps_invoice_as_draft(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)], total_offset=5)

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "draft", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.docstatus, 0)
		self.assertAlmostEqual(flt(doc.grand_total), 110, places=2)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{"reference_doctype": "Sales Invoice", "reference_name": doc.name, "comment_type": "Comment"},
			)
		)

	# 9
	def test_paid_invoice_creates_single_payment_entry(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 2, 100)], status="PAID")
		xero_invoice["AmountPaid"] = xero_invoice["Total"]
		xero_invoice["AmountDue"] = 0
		payment_id = frappe.generate_hash(length=32)
		self.responses["/Payments"] = {
			"Payments": [
				{
					"PaymentID": payment_id,
					"Amount": xero_invoice["Total"],
					"Date": "/Date(1764806400000+0000)/",
					"Status": "AUTHORISED",
				}
			]
		}

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.docstatus, 1)
		payments = frappe.get_all(
			"Payment Entry",
			filters={"custom_xero_payment_id": payment_id, "docstatus": 1},
			fields=["name", "paid_amount", "party"],
		)
		self.assertEqual(len(payments), 1)
		self.assertAlmostEqual(flt(payments[0].paid_amount), xero_invoice["Total"], places=2)
		self.assertEqual(payments[0].party, doc.customer)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 0)

		again = self.sync(xero_invoice)
		self.assertNotEqual(again["status"], "created")
		self.assertEqual(frappe.db.count("Payment Entry", {"custom_xero_payment_id": payment_id}), 1)
		self.assertEqual(len(self.invoices_for(xero_invoice)), 1)

	# 10
	def test_voided_invoice_cancels_submitted_invoice(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])
		created = self.sync(xero_invoice)
		self.assertEqual(created["status"], "created", created)

		voided = dict(xero_invoice, Status="VOIDED")
		result = self.sync(voided)

		self.assertEqual(result["status"], "cancelled", result)
		self.assertEqual(frappe.db.get_value("Sales Invoice", created["sales_invoice"], "docstatus"), 2)

	# 11
	def test_import_disabled_skips_new_invoice(self):
		self.settings.import_invoices_from_xero = 0
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "skipped")
		self.assertEqual(result["message"], "Import from Xero is disabled")
		self.assertEqual(self.invoices_for(xero_invoice), [])

	def test_invoice_before_import_from_date_is_skipped(self):
		self.settings.import_from_date = "2026-11-15"
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)], date="2026-11-01T00:00:00")

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "skipped")
		self.assertIn("before", result["message"])
		self.assertEqual(self.invoices_for(xero_invoice), [])

	def test_purchase_invoice_is_skipped(self):
		xero_invoice = make_xero_invoice([_line("Supplies", 1, 100)], invoice_type="ACCPAY")

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "skipped")
		self.assertEqual(result["message"], "Not a sales invoice")
		self.assertEqual(self.invoices_for(xero_invoice), [])

	# 12
	def test_erpnext_originated_invoice_is_linked_not_duplicated(self):
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"_XeroImport Pushed {_uid()}",
				"customer_type": "Company",
				"customer_group": CUSTOMER_GROUP,
				"territory": TERRITORY,
			}
		).insert(ignore_permissions=True)
		item_code = invoice_import.get_default_item(self.settings)
		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": COMPANY,
				"customer": customer.name,
				"posting_date": "2026-11-01",
				"set_posting_time": 1,
				"due_date": "2026-12-01",
				"currency": "USD",
				"custom_do_not_sync_to_xero": 1,
				"items": [
					{
						"item_code": item_code,
						"qty": 1,
						"rate": 100,
						"income_account": INCOME_ACCOUNT,
						"cost_center": COST_CENTER,
					}
				],
			}
		).insert(ignore_permissions=True)
		self.assertFalse(si.custom_xero_invoice_number)
		invoices_before = frappe.db.count("Sales Invoice")

		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)], reference=si.name)
		result = self.sync(xero_invoice)

		self.assertEqual(result["sales_invoice"], si.name, result)
		self.assertEqual(
			frappe.db.get_value("Sales Invoice", si.name, "custom_xero_invoice_number"), xero_invoice["InvoiceID"]
		)
		self.assertEqual(frappe.db.count("Sales Invoice"), invoices_before)
		self.assertEqual(self.invoices_for(xero_invoice), [si.name])


class TestForeignCurrencyImport(XeroImportTestCase):
	"""Xero org in another base currency (like a USD Xero org with a SAR ERPNext company)"""

	def setUp(self):
		super().setUp()
		frappe.cache().delete_value("xero_base_currency")
		self.addCleanup(frappe.cache().delete_value, "xero_base_currency")
		# Xero base currency differs from the ERPNext company currency (USD)
		self.responses["/Organisation"] = {"Organisations": [{"BaseCurrency": "NZD"}]}
		frappe.db.set_value("Currency", "EUR", "enabled", 1)
		if not frappe.db.exists("Account", "Debtors EUR - XTC"):
			parent = frappe.db.get_value("Account", "Debtors - XTC", "parent_account")
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "Debtors EUR",
					"parent_account": parent,
					"company": COMPANY,
					"account_type": "Receivable",
					"account_currency": "EUR",
					"is_group": 0,
				}
			).insert(ignore_permissions=True)
		if not frappe.db.exists("Currency Exchange", {"from_currency": "EUR", "to_currency": "USD"}):
			frappe.get_doc(
				{
					"doctype": "Currency Exchange",
					"date": "2026-01-01",
					"from_currency": "EUR",
					"to_currency": "USD",
					"exchange_rate": 1.1,
					"for_selling": 1,
				}
			).insert(ignore_permissions=True)

	def test_foreign_invoice_uses_currency_receivable_and_erpnext_rate(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 2, 100)], status="PAID")
		xero_invoice["CurrencyCode"] = "EUR"
		xero_invoice["CurrencyRate"] = 1.0  # meaningless here: relative to Xero's NZD base
		xero_invoice["AmountPaid"] = xero_invoice["Total"]
		payment_id = frappe.generate_hash(length=32)
		self.responses["/Payments"] = {
			"Payments": [
				{"PaymentID": payment_id, "Amount": xero_invoice["Total"], "Date": "/Date(1764806400000+0000)/", "Status": "AUTHORISED"}
			]
		}

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.currency, "EUR")
		self.assertEqual(doc.debit_to, "Debtors EUR - XTC")
		self.assertAlmostEqual(flt(doc.conversion_rate), 1.1, places=4)
		self.assertAlmostEqual(flt(doc.grand_total), xero_invoice["Total"], places=2)

		payment = frappe.get_doc("Payment Entry", {"custom_xero_payment_id": payment_id})
		self.assertEqual(payment.paid_from, "Debtors EUR - XTC")
		self.assertAlmostEqual(flt(payment.paid_amount), xero_invoice["Total"], places=2)
		self.assertAlmostEqual(flt(payment.received_amount), flt(xero_invoice["Total"] * 1.1, 2), places=2)
		self.assertEqual(flt(frappe.db.get_value("Sales Invoice", doc.name, "outstanding_amount")), 0)

	def test_xero_rate_used_when_xero_base_matches_company(self):
		self.responses["/Organisation"] = {"Organisations": [{"BaseCurrency": "USD"}]}
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])
		xero_invoice["CurrencyCode"] = "EUR"
		xero_invoice["CurrencyRate"] = 0.8  # 0.8 EUR per 1 USD -> 1.25 USD per EUR

		result = self.sync(xero_invoice)

		self.assertEqual(result["status"], "created", result)
		self.assertAlmostEqual(
			flt(frappe.db.get_value("Sales Invoice", result["sales_invoice"], "conversion_rate")), 1.25, places=4
		)

	def test_missing_currency_receivable_raises(self):
		frappe.db.set_value("Currency", "GBP", "enabled", 1)
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])
		xero_invoice["CurrencyCode"] = "GBP"

		self.assertRaises(XeroImportError, self.sync, xero_invoice)
		self.assertEqual(self.invoices_for(xero_invoice), [])


class TestBulkImport(XeroImportTestCase):
	# 13
	def _patch_db_transactions(self):
		# The bulk import commits per invoice; keep the test inside its transaction
		for method in ("commit", "rollback"):
			patcher = patch.object(frappe.db, method)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_disabled_and_unauthorised(self):
		with patch(IMPORT_CLIENT_PATH, return_value=self.client):
			self.settings.import_invoices_from_xero = 0
			self.assertEqual(invoice_import.import_invoices_from_xero()["status"], "skipped")

			self.settings.import_invoices_from_xero = 1
			self.client.access_token = None
			self.assertEqual(invoice_import.import_invoices_from_xero()["status"], "error")
		self.client.make_request.assert_not_called()

	def test_paginates_sends_if_modified_since_and_updates_last_sync(self):
		self._patch_db_transactions()
		self.settings.last_import_sync = "2026-11-20 10:30:00"
		page_one = [{"InvoiceID": f"p1-{i}", "InvoiceNumber": f"INV-P1-{i}"} for i in range(100)]
		page_two = [{"InvoiceID": f"p2-{i}", "InvoiceNumber": f"INV-P2-{i}"} for i in range(3)]

		def invoices(method, endpoint, data, params, headers):
			return {"Invoices": page_one if params["page"] == 1 else page_two}

		self.responses["/Invoices"] = invoices

		def fake_sync(xero_invoice=None, client=None, invoice_id=None):
			if xero_invoice["InvoiceID"] == "p2-2":
				raise XeroImportError("boom")
			return {"status": "skipped" if xero_invoice["InvoiceID"] == "p1-0" else "created"}

		with patch(IMPORT_CLIENT_PATH, return_value=self.client), patch.object(
			invoice_import, "sync_invoice_from_xero", side_effect=fake_sync
		) as sync_mock:
			result = invoice_import.import_invoices_from_xero()

		self.assertEqual(result["status"], "success")
		self.assertEqual(result["summary"], {"created": 101, "skipped": 1, "error": 1})
		self.assertEqual(len(result["errors"]), 1)
		self.assertIn("INV-P2-2", result["errors"][0])
		self.assertEqual(sync_mock.call_count, 103)

		calls = [c for c in self.client.make_request.call_args_list if c.args[1] == "/Invoices"]
		self.assertEqual([c.kwargs["params"]["page"] for c in calls], [1, 2])
		for c in calls:
			self.assertEqual(c.kwargs["params"]["where"], 'Type=="ACCREC"')
			self.assertEqual(c.kwargs["headers"], {"If-Modified-Since": "2026-11-20T10:30:00"})

		last_sync = frappe.db.get_single_value("Xero Settings", "last_import_sync")
		self.assertTrue(last_sync)
		self.assertGreater(get_datetime(last_sync), get_datetime("2026-11-20 10:30:00"))

	def test_bulk_import_creates_real_invoice(self):
		self._patch_db_transactions()
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 100)])
		self.responses["/Invoices"] = {"Invoices": [xero_invoice]}

		with patch(IMPORT_CLIENT_PATH, return_value=self.client):
			result = invoice_import.import_invoices_from_xero()

		self.assertEqual(result["summary"], {"created": 1}, result)
		# No last sync and no from date -> no If-Modified-Since header
		call = next(c for c in self.client.make_request.call_args_list if c.args[1] == "/Invoices")
		self.assertEqual(call.kwargs["headers"], {})
		names = self.invoices_for(xero_invoice)
		self.assertEqual(len(names), 1)
		self.assertEqual(frappe.db.get_value("Sales Invoice", names[0], "docstatus"), 1)


class TestFetchMappings(XeroImportTestCase):
	# 14
	def test_fetch_tax_rates_fills_table_and_keeps_chosen_account(self):
		self.settings.set("tax_mapping", [])
		self.settings.save()
		self.responses["/TaxRates"] = {
			"TaxRates": [
				{"TaxType": "OUTPUT", "Name": "Sales Tax", "EffectiveRate": 10, "Status": "ACTIVE"},
				{"TaxType": "EXEMPTOUTPUT", "Name": "Exempt", "EffectiveRate": 0, "Status": "ACTIVE"},
				{"TaxType": "OLDTAX", "Name": "Old", "EffectiveRate": 5, "Status": "DELETED"},
			]
		}

		with patch(IMPORT_CLIENT_PATH, return_value=self.client):
			first = invoice_import.fetch_tax_rates()
			self.assertEqual(first, {"total": 2, "added": 2})

			settings = frappe.get_single("Xero Settings")
			rows = {r.xero_tax_type: r for r in settings.tax_mapping}
			self.assertEqual(set(rows), {"OUTPUT", "EXEMPTOUTPUT"})
			self.assertEqual(rows["OUTPUT"].xero_tax_name, "Sales Tax")
			self.assertEqual(flt(rows["OUTPUT"].tax_rate), 10)

			rows["OUTPUT"].tax_account = TAX_ACCOUNT
			settings.save()

			self.responses["/TaxRates"]["TaxRates"][0]["Name"] = "Sales Tax (renamed)"
			second = invoice_import.fetch_tax_rates()

		self.assertEqual(second, {"total": 2, "added": 0})
		settings = frappe.get_single("Xero Settings")
		rows = {r.xero_tax_type: r for r in settings.tax_mapping}
		self.assertEqual(rows["OUTPUT"].tax_account, TAX_ACCOUNT)
		self.assertEqual(rows["OUTPUT"].xero_tax_name, "Sales Tax (renamed)")

	def test_fetch_accounts_fills_table_and_keeps_chosen_account(self):
		self.settings.set("account_mapping", [])
		self.settings.save()
		self.responses["/Accounts"] = {
			"Accounts": [
				{"Code": "200", "Name": "Sales", "Status": "ACTIVE"},
				{"Code": "260", "Name": "Other Revenue", "Status": "ACTIVE"},
				{"Code": "270", "Name": "Archived", "Status": "ARCHIVED"},
				{"Name": "No code", "Status": "ACTIVE"},
			]
		}

		with patch(IMPORT_CLIENT_PATH, return_value=self.client):
			first = invoice_import.fetch_accounts()
			self.assertEqual(first, {"total": 2, "added": 2})
			self.client.make_request.assert_any_call("GET", "/Accounts", params={"where": 'Class=="REVENUE"'})

			settings = frappe.get_single("Xero Settings")
			rows = {r.xero_account_code: r for r in settings.account_mapping}
			self.assertEqual(set(rows), {"200", "260"})
			rows["200"].income_account = INCOME_ACCOUNT
			settings.save()

			second = invoice_import.fetch_accounts()

		self.assertEqual(second, {"total": 2, "added": 0})
		settings = frappe.get_single("Xero Settings")
		rows = {r.xero_account_code: r for r in settings.account_mapping}
		self.assertEqual(rows["200"].income_account, INCOME_ACCOUNT)
		self.assertEqual(rows["260"].xero_account_name, "Other Revenue")


class TestZatcaNumber(FrappeTestCase):
	def test_digits_of_the_xero_number(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.invoice_import import zatca_number

		self.assertEqual(zatca_number("INV-0035"), "35")
		self.assertEqual(zatca_number("INV-0001"), "1")
		self.assertEqual(zatca_number("21"), "21")
		self.assertEqual(zatca_number(" INV-0100 "), "100")
		# Credit notes keep the full number, so they never take an invoice's number
		self.assertEqual(zatca_number("CN-0001", is_return=1), "CN-0001")
		# Anything else stays as it is
		self.assertEqual(zatca_number("INV-P1-3"), "INV-P1-3")
		self.assertEqual(zatca_number("ABC-12X"), "ABC-12X")
		self.assertEqual(zatca_number(None), "")
