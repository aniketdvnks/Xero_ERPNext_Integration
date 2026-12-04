# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, flt, today

XERO_CLIENT_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_xero_client"
)
MOCK_CONTACT_ID = "xero-contact-uuid-001"
MOCK_INVOICE_ID = "xero-invoice-uuid-001"


def _mock_client(make_request_return=None):
	client = MagicMock()
	client.make_request.return_value = make_request_return or {}
	return client


# ---------------------------------------------------------------------------
# get_customer_contact_id
# ---------------------------------------------------------------------------

class TestGetCustomerContactId(FrappeTestCase):

	def setUp(self):
		# Customer whose contact_id is stored directly on the Customer doc
		self.direct_customer = frappe.get_doc({
			"doctype": "Customer",
			"customer_name": "_XeroTest Direct",
			"customer_type": "Individual",
			"customer_group": "Individual",
			"territory": "Rest Of The World",
		}).insert(ignore_permissions=True)
		frappe.db.set_value("Customer", self.direct_customer.name, "custom_contact_id", MOCK_CONTACT_ID)

		# Customer whose contact_id comes through a Contact linked via Dynamic Link
		self.linked_customer = frappe.get_doc({
			"doctype": "Customer",
			"customer_name": "_XeroTest Linked",
			"customer_type": "Individual",
			"customer_group": "Individual",
			"territory": "Rest Of The World",
		}).insert(ignore_permissions=True)
		self.contact = frappe.get_doc({
			"doctype": "Contact",
			"first_name": "_XeroTest",
			"links": [{"link_doctype": "Customer", "link_name": self.linked_customer.name}],
		}).insert(ignore_permissions=True)
		frappe.db.set_value("Contact", self.contact.name, "custom_contact_id", "linked-id-999")

	def test_returns_contact_id_directly_from_customer(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
			get_customer_contact_id,
		)
		result = get_customer_contact_id(self.direct_customer.name)
		self.assertEqual(result, MOCK_CONTACT_ID)

	def test_falls_back_to_contact_dynamic_link(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
			get_customer_contact_id,
		)
		result = get_customer_contact_id(self.linked_customer.name)
		self.assertEqual(result, "linked-id-999")

	def test_returns_none_when_no_contact_mapped(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
			get_customer_contact_id,
		)
		orphan = frappe.get_doc({
			"doctype": "Customer",
			"customer_name": "_XeroTest Orphan",
			"customer_type": "Individual",
			"customer_group": "Individual",
			"territory": "Rest Of The World",
		}).insert(ignore_permissions=True)
		result = get_customer_contact_id(orphan.name)
		self.assertIsNone(result)


# ---------------------------------------------------------------------------
# create_invoice
# ---------------------------------------------------------------------------

class TestCreateInvoice(FrappeTestCase):

	def _make_mock_invoice(self, **overrides):
		"""Return a MagicMock that looks like a Sales Invoice doc."""
		doc = MagicMock()
		doc.name = "SINV-TEST-0001"
		doc.doctype = "Sales Invoice"
		doc.customer = "_Test Customer"
		doc.company = "_Test Company"
		doc.currency = "USD"
		doc.posting_date = frappe.utils.getdate(today())
		doc.due_date = frappe.utils.getdate(add_days(today(), 30))
		doc.custom_xero_invoice_number = None
		doc.workflow_state = "Draft"
		item = MagicMock()
		item.description = "Test Item"
		item.item_name = "Test Item"
		item.qty = 1
		item.rate = 100
		item.get = lambda k, d=None: None
		doc.items = [item]
		for k, v in overrides.items():
			setattr(doc, k, v)
		return doc

	@patch(XERO_CLIENT_PATH)
	def test_throws_when_contact_id_missing(self, mock_factory):
		mock_factory.return_value = _mock_client()
		mock_invoice = self._make_mock_invoice()

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_customer_contact_id",
			return_value=None,
		), patch("frappe.get_doc", return_value=mock_invoice):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			self.assertRaises(frappe.ValidationError, create_invoice, mock_invoice.name)

	@patch(XERO_CLIENT_PATH)
	def test_throws_when_posting_date_missing(self, mock_factory):
		mock_factory.return_value = _mock_client()
		mock_invoice = self._make_mock_invoice(posting_date=None)

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_customer_contact_id",
			return_value=MOCK_CONTACT_ID,
		), patch("frappe.get_doc", return_value=mock_invoice):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			self.assertRaises(frappe.ValidationError, create_invoice, mock_invoice.name)

	@patch(XERO_CLIENT_PATH)
	def test_throws_when_due_date_missing(self, mock_factory):
		mock_factory.return_value = _mock_client()
		mock_invoice = self._make_mock_invoice(due_date=None)

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_customer_contact_id",
			return_value=MOCK_CONTACT_ID,
		), patch("frappe.get_doc", return_value=mock_invoice):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			self.assertRaises(frappe.ValidationError, create_invoice, mock_invoice.name)

	@patch(XERO_CLIENT_PATH)
	def test_successful_create_returns_invoice_id(self, mock_factory):
		mock_factory.return_value = _mock_client({
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "AUTHORISED"}]
		})
		mock_invoice = self._make_mock_invoice()

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_customer_contact_id",
			return_value=MOCK_CONTACT_ID,
		), patch("frappe.get_doc", return_value=mock_invoice), \
		   patch("frappe.get_cached_value", return_value="USD"):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			result = create_invoice(mock_invoice.name)

		self.assertEqual(result["status"], "success")
		self.assertEqual(result["data"]["InvoiceID"], MOCK_INVOICE_ID)

	@patch(XERO_CLIENT_PATH)
	def test_updates_existing_invoice_when_synced(self, mock_factory):
		mock_client = _mock_client({
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "AUTHORISED"}]
		})
		mock_factory.return_value = mock_client
		mock_invoice = self._make_mock_invoice(
			custom_xero_invoice_number=MOCK_INVOICE_ID,
			workflow_state="Synced to Xero",
		)

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.get_customer_contact_id",
			return_value=MOCK_CONTACT_ID,
		), patch("frappe.get_doc", return_value=mock_invoice), \
		   patch("frappe.get_cached_value", return_value="USD"):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			create_invoice(mock_invoice.name, update_invoice=True)

		# Assert PUT-style URL was used (update, not create)
		call_url = mock_client.make_request.call_args[0][1]
		self.assertIn(MOCK_INVOICE_ID, call_url)


# ---------------------------------------------------------------------------
# cancel_invoice_in_xero
# ---------------------------------------------------------------------------

class TestCancelInvoiceInXero(FrappeTestCase):

	@patch(XERO_CLIENT_PATH)
	def test_returns_info_when_already_paid(self, mock_factory):
		mock_factory.return_value = _mock_client({
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "PAID"}]
		})
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import cancel_invoice_in_xero
		result = cancel_invoice_in_xero(MOCK_INVOICE_ID)
		self.assertEqual(result["status"], "info")

	@patch(XERO_CLIENT_PATH)
	def test_returns_info_when_already_voided(self, mock_factory):
		mock_factory.return_value = _mock_client({
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "VOIDED"}]
		})
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import cancel_invoice_in_xero
		result = cancel_invoice_in_xero(MOCK_INVOICE_ID)
		self.assertEqual(result["status"], "info")

	@patch(XERO_CLIENT_PATH)
	def test_voids_authorised_invoice_successfully(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.side_effect = [
			{"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "AUTHORISED"}]},
			{"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "VOIDED"}]},
		]
		mock_factory.return_value = mock_client
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import cancel_invoice_in_xero
		result = cancel_invoice_in_xero(MOCK_INVOICE_ID)
		self.assertEqual(result["status"], "success")

	@patch(XERO_CLIENT_PATH)
	def test_returns_error_when_invoice_not_found(self, mock_factory):
		mock_factory.return_value = _mock_client({})
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import cancel_invoice_in_xero
		result = cancel_invoice_in_xero(MOCK_INVOICE_ID)
		self.assertEqual(result["status"], "error")


# ---------------------------------------------------------------------------
# fetch_xero_contacts
# ---------------------------------------------------------------------------

class TestFetchXeroContacts(FrappeTestCase):

	def setUp(self):
		self.contact = frappe.get_doc({
			"doctype": "Contact",
			"first_name": "John",
			"last_name": "Smith",
		}).insert(ignore_permissions=True)

	@patch(XERO_CLIENT_PATH)
	def test_returns_matching_contacts(self, mock_factory):
		mock_factory.return_value = _mock_client({
			"Contacts": [
				{"ContactID": "c1", "Name": "John Smith", "EmailAddress": "john@test.com", "Phones": []},
				{"ContactID": "c2", "Name": "Completely Different", "EmailAddress": "", "Phones": []},
			]
		})
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import fetch_xero_contacts
		results = fetch_xero_contacts(self.contact.name)
		contact_ids = [c["ContactID"] for c in results]
		self.assertIn("c1", contact_ids)
		self.assertNotIn("c2", contact_ids)

	@patch(XERO_CLIENT_PATH)
	def test_returns_empty_list_when_no_matches(self, mock_factory):
		mock_factory.return_value = _mock_client({
			"Contacts": [{"ContactID": "c9", "Name": "ZZZZZ Nobody", "EmailAddress": "", "Phones": []}]
		})
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import fetch_xero_contacts
		results = fetch_xero_contacts(self.contact.name)
		self.assertEqual(results, [])


# ---------------------------------------------------------------------------
# map_contact_to_xero
# ---------------------------------------------------------------------------

class TestMapContactToXero(FrappeTestCase):

	def setUp(self):
		self.customer = frappe.get_doc({
			"doctype": "Customer",
			"customer_name": "_XeroTest MapContact",
			"customer_type": "Individual",
			"customer_group": "Individual",
			"territory": "Rest Of The World",
		}).insert(ignore_permissions=True)
		self.contact = frappe.get_doc({
			"doctype": "Contact",
			"first_name": "_XeroTest",
			"links": [{"link_doctype": "Customer", "link_name": self.customer.name}],
		}).insert(ignore_permissions=True)

	def test_sets_contact_id_on_contact_doc(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import map_contact_to_xero

		with patch("frappe.get_doc") as mock_get_doc:
			mock_contact = MagicMock()
			mock_sinv = MagicMock()
			mock_get_doc.side_effect = lambda dt, name: (
				mock_contact if dt == "Contact" else mock_sinv
			)
			result = map_contact_to_xero("contact-xero-id", self.contact.name, "SINV-FAKE")

		self.assertTrue(result)
		self.assertEqual(mock_contact.custom_contact_id, "contact-xero-id")
		self.assertEqual(mock_contact.custom_send_to_xero, 1)
		mock_contact.save.assert_called_once()

	def test_returns_false_on_exception(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import map_contact_to_xero

		# frappe.log_error calls frappe.get_doc too, so patch it as well
		with patch("frappe.get_doc", side_effect=Exception("DB error")), \
			 patch("frappe.log_error") as mock_log:
			result = map_contact_to_xero("id", "bad-contact", "SINV-FAKE")

		self.assertFalse(result)
		mock_log.assert_called_once()


# ---------------------------------------------------------------------------
# sync_invoice_payments
# ---------------------------------------------------------------------------

class TestSyncInvoicePayments(FrappeTestCase):

	@patch(XERO_CLIENT_PATH)
	def test_returns_success_when_no_invoices(self, mock_factory):
		mock_factory.return_value = _mock_client()
		with patch("frappe.get_all", return_value=[]):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import sync_invoice_payments
			result = sync_invoice_payments()
		self.assertEqual(result["status"], "success")
		self.assertIn("No unpaid", result["message"])

	@patch(XERO_CLIENT_PATH)
	def test_processes_paid_invoices_from_xero(self, mock_factory):
		fake_invoices = [{
			"name": "SINV-0001",
			"customer": "_Test Customer",
			"grand_total": 500,
			"outstanding_amount": 500,
			"custom_xero_invoice_number": MOCK_INVOICE_ID,
			"company": "_Test Company",
		}]
		mock_client = _mock_client({
			"Invoices": [{
				"InvoiceID": MOCK_INVOICE_ID,
				"Status": "PAID",
				"AmountPaid": 500,
			}]
		})
		mock_factory.return_value = mock_client

		with patch("frappe.get_all", return_value=fake_invoices), \
			 patch(
				"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.create_payment_entry_from_xero",
				return_value={"status": "success"},
			 ):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import sync_invoice_payments
			result = sync_invoice_payments()

		self.assertEqual(result["status"], "success")
		self.assertEqual(len(result["data"]), 1)
		self.assertEqual(result["data"][0]["invoice"], "SINV-0001")

	@patch(XERO_CLIENT_PATH)
	def test_skips_invoices_not_in_xero_response(self, mock_factory):
		fake_invoices = [{
			"name": "SINV-0002",
			"customer": "_Test Customer",
			"grand_total": 200,
			"outstanding_amount": 200,
			"custom_xero_invoice_number": "different-id",
			"company": "_Test Company",
		}]
		mock_factory.return_value = _mock_client({
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "PAID", "AmountPaid": 200}]
		})

		with patch("frappe.get_all", return_value=fake_invoices):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import sync_invoice_payments
			result = sync_invoice_payments()

		self.assertEqual(result["status"], "success")
		self.assertEqual(len(result["data"]), 0)


# ---------------------------------------------------------------------------
# create_invoice — create vs update, discounts, settings
# ---------------------------------------------------------------------------

SINV_MODULE = "xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice"


def _mock_item(rate=100, qty=1, **fields):
	item = MagicMock()
	item.description = "Test Item"
	item.item_name = "Test Item"
	item.qty = qty
	item.rate = rate
	for k, v in fields.items():
		setattr(item, k, v)
	item.get = lambda k, d=None: fields.get(k, d)
	return item


class TestCreateInvoicePayload(FrappeTestCase):
	"""create_invoice is called with the Sales Invoice doc itself, so frappe.get_doc is not patched."""

	def _make_doc(self, items=None, **overrides):
		doc = MagicMock()
		doc.name = "SINV-PAYLOAD-0001"
		doc.doctype = "Sales Invoice"
		doc.customer = "_Test Customer"
		doc.company = "Xero Test Co"
		doc.currency = "USD"
		doc.posting_date = frappe.utils.getdate(today())
		doc.due_date = frappe.utils.getdate(add_days(today(), 30))
		doc.custom_xero_invoice_number = None
		doc.items = items or [_mock_item()]
		for k, v in overrides.items():
			setattr(doc, k, v)
		return doc

	def _call(self, doc, response=None, settings_disabled=0, **kwargs):
		client = _mock_client(response if response is not None else {
			"Invoices": [{"InvoiceID": MOCK_INVOICE_ID, "Status": "AUTHORISED"}]
		})
		real_get_single_value = frappe.db.get_single_value

		def get_single_value(doctype, field, *args, **kw):
			if doctype == "Xero Settings" and field == "disable_push_to_xero":
				return settings_disabled
			return real_get_single_value(doctype, field, *args, **kw)

		with patch(f"{SINV_MODULE}.get_xero_client", return_value=client), \
			 patch(f"{SINV_MODULE}.get_customer_contact_id", return_value=MOCK_CONTACT_ID), \
			 patch("frappe.get_cached_value", return_value="USD"), \
			 patch("frappe.db.get_single_value", side_effect=get_single_value), \
			 patch("frappe.db.set_value") as mock_set_value:
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			result = create_invoice(doc, **kwargs)
		return result, client, mock_set_value

	def _line_items(self, client):
		return client.make_request.call_args.kwargs["data"]["Invoices"][0]["LineItems"]

	def test_new_invoice_posts_to_invoices_and_stores_xero_id(self):
		doc = self._make_doc()
		result, client, mock_set_value = self._call(doc)

		self.assertEqual(result["status"], "success")
		self.assertEqual(client.make_request.call_args[0][:2], ("POST", "/Invoices"))
		mock_set_value.assert_called_once()
		self.assertEqual(
			mock_set_value.call_args[0],
			("Sales Invoice", doc.name, "custom_xero_invoice_number", MOCK_INVOICE_ID),
		)

	def test_existing_invoice_always_updates_even_without_update_flag(self):
		doc = self._make_doc(custom_xero_invoice_number=MOCK_INVOICE_ID)
		result, client, mock_set_value = self._call(doc)

		self.assertEqual(result["status"], "success")
		self.assertEqual(client.make_request.call_args[0][:2], ("POST", f"/Invoices/{MOCK_INVOICE_ID}"))
		# Xero ID already stored, nothing to write back
		mock_set_value.assert_not_called()

	def test_update_invoice_string_false_is_parsed(self):
		doc = self._make_doc()
		with patch(f"{SINV_MODULE}.sbool", wraps=frappe.utils.sbool) as mock_sbool:
			result, client, _ = self._call(doc, update_invoice="false")

		mock_sbool.assert_called_once_with("false")
		self.assertEqual(result["status"], "success")
		self.assertEqual(client.make_request.call_args[0][1], "/Invoices")

	def test_update_invoice_string_true_is_parsed(self):
		doc = self._make_doc(custom_xero_invoice_number=MOCK_INVOICE_ID)
		with patch(f"{SINV_MODULE}.sbool", wraps=frappe.utils.sbool) as mock_sbool:
			result, client, _ = self._call(doc, update_invoice="true")

		mock_sbool.assert_called_once_with("true")
		self.assertEqual(client.make_request.call_args[0][1], f"/Invoices/{MOCK_INVOICE_ID}")

	def test_discount_with_price_list_rate_sends_undiscounted_price_and_discount_rate(self):
		item = _mock_item(rate=90, discount_percentage=10, price_list_rate=100)
		doc = self._make_doc(items=[item])
		_, client, _ = self._call(doc)

		line = self._line_items(client)[0]
		self.assertEqual(line["UnitAmount"], "100")
		self.assertEqual(line["DiscountRate"], "10")

	def test_discount_without_price_list_rate_sends_rate_and_no_discount_rate(self):
		item = _mock_item(rate=90, discount_percentage=10, price_list_rate=0)
		doc = self._make_doc(items=[item])
		_, client, _ = self._call(doc)

		line = self._line_items(client)[0]
		self.assertEqual(line["UnitAmount"], "90")
		self.assertNotIn("DiscountRate", line)

	def test_no_discount_sends_rate(self):
		doc = self._make_doc(items=[_mock_item(rate=55)])
		_, client, _ = self._call(doc)

		line = self._line_items(client)[0]
		self.assertEqual(line["UnitAmount"], "55")
		self.assertNotIn("DiscountRate", line)

	def test_raises_when_push_to_xero_disabled(self):
		doc = self._make_doc()
		client = _mock_client()
		with patch(f"{SINV_MODULE}.get_xero_client", return_value=client), \
			 patch("frappe.db.get_single_value", return_value=1), \
			 patch("frappe.log_error"):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import create_invoice
			with self.assertRaises(frappe.ValidationError) as ctx:
				create_invoice(doc)

		self.assertIn("disabled", str(ctx.exception))
		client.make_request.assert_not_called()


# ---------------------------------------------------------------------------
# create_payment_entry_from_xero — integration (real documents)
# ---------------------------------------------------------------------------

TEST_COMPANY = "Xero Test Co"


def _xero_date(date_str):
	"""Build a Xero /Date(ms+0000)/ string for a YYYY-MM-DD date."""
	from datetime import datetime, timezone

	dt = datetime.strptime(str(date_str), "%Y-%m-%d").replace(tzinfo=timezone.utc)
	return f"/Date({int(dt.timestamp() * 1000)}+0000)/"


class TestCreatePaymentEntryFromXero(FrappeTestCase):

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.customer = frappe.get_doc({
			"doctype": "Customer",
			"customer_name": "_XeroTest PaymentSync",
			"customer_type": "Company",
			"customer_group": "Commercial",
			"territory": "Rest Of The World",
		}).insert(ignore_permissions=True).name

		item_code = "_XeroTest Service Item"
		if not frappe.db.exists("Item", item_code):
			frappe.get_doc({
				"doctype": "Item",
				"item_code": item_code,
				"item_name": item_code,
				"item_group": "Services",
				"stock_uom": "Nos",
				"is_stock_item": 0,
				"include_item_in_manufacturing": 0,
			}).insert(ignore_permissions=True)
		cls.item_code = item_code

		cls.price_list = "_XeroTest Selling USD"
		if not frappe.db.exists("Price List", cls.price_list):
			frappe.get_doc({
				"doctype": "Price List",
				"price_list_name": cls.price_list,
				"currency": "USD",
				"selling": 1,
				"enabled": 1,
			}).insert(ignore_permissions=True)

	def _make_invoice(self, amount, xero_id, workflow_state="Synced to Xero"):
		si = frappe.get_doc({
			"doctype": "Sales Invoice",
			"customer": self.customer,
			"company": TEST_COMPANY,
			"currency": "USD",
			"conversion_rate": 1,
			"posting_date": today(),
			"set_posting_time": 1,
			"due_date": add_days(today(), 30),
			"debit_to": "Debtors - XTC",
			"ignore_pricing_rule": 1,
			"selling_price_list": self.price_list,
			"price_list_currency": "USD",
			"plc_conversion_rate": 1,
			"custom_do_not_sync_to_xero": 1,
			"items": [{
				"item_code": self.item_code,
				"qty": 1,
				"rate": amount,
				"income_account": "Sales - XTC",
				"cost_center": "Main - XTC",
			}],
		})
		si.insert(ignore_permissions=True)
		frappe.db.set_value("Sales Invoice", si.name, "custom_xero_invoice_number", xero_id)

		if workflow_state == "Submitted":
			si.reload()
			si.workflow_state = "Submitted"
			si.submit()
		else:
			frappe.db.set_value("Sales Invoice", si.name, "workflow_state", workflow_state)

		si.reload()
		return si

	def _run(self, si, payments):
		client = _mock_client({"Payments": payments})
		with patch(f"{SINV_MODULE}.get_xero_client", return_value=client):
			from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
				create_payment_entry_from_xero,
			)
			result = create_payment_entry_from_xero(
				{"name": si.name}, {"InvoiceID": si.custom_xero_invoice_number}, 0
			)
		return result, client

	def _payment_entries(self, si):
		return frappe.get_all(
			"Payment Entry Reference",
			filters={"reference_doctype": "Sales Invoice", "reference_name": si.name, "docstatus": 1},
			pluck="parent",
		)

	def _payment(self, payment_id, amount, status="AUTHORISED"):
		return {"PaymentID": payment_id, "Amount": amount, "Status": status, "Date": _xero_date(today())}

	def test_creates_one_payment_entry_per_xero_payment_and_submits_draft(self):
		si = self._make_invoice(300, "xero-inv-pay-001")
		self.assertEqual(si.docstatus, 0)

		result, client = self._run(si, [
			self._payment("xp-001-a", 100),
			self._payment("xp-001-b", 50),
		])

		self.assertEqual(result["status"], "success", result)
		self.assertEqual(len(result["payment_entries"]), 2)
		self.assertIn('Invoice.InvoiceID==Guid("xero-inv-pay-001")', client.make_request.call_args.kwargs["params"]["where"])

		ids = {
			frappe.db.get_value("Payment Entry", pe, "custom_xero_payment_id")
			for pe in result["payment_entries"]
		}
		self.assertEqual(ids, {"xp-001-a", "xp-001-b"})
		for pe in result["payment_entries"]:
			self.assertEqual(frappe.db.get_value("Payment Entry", pe, "docstatus"), 1)

		si.reload()
		self.assertEqual(si.docstatus, 1)
		self.assertEqual(si.workflow_state, "Submitted")
		self.assertEqual(flt(si.outstanding_amount), 150)

	def test_rerun_creates_nothing_new(self):
		si = self._make_invoice(200, "xero-inv-pay-002")
		payments = [self._payment("xp-002-a", 80)]

		first, _ = self._run(si, payments)
		self.assertEqual(first["status"], "success", first)

		second, _ = self._run(si, payments)
		self.assertEqual(second["status"], "info", second)
		self.assertEqual(second["message"], "Payment already recorded")
		self.assertEqual(len(self._payment_entries(si)), 1)

	def test_only_new_payments_are_recorded(self):
		si = self._make_invoice(200, "xero-inv-pay-003")
		self._run(si, [self._payment("xp-003-a", 50)])

		result, _ = self._run(si, [self._payment("xp-003-a", 50), self._payment("xp-003-b", 30)])
		self.assertEqual(result["status"], "success", result)
		self.assertEqual(len(result["payment_entries"]), 1)
		self.assertEqual(
			frappe.db.get_value("Payment Entry", result["payment_entry"], "custom_xero_payment_id"),
			"xp-003-b",
		)
		self.assertEqual(len(self._payment_entries(si)), 2)

	def test_deleted_payments_are_ignored(self):
		si = self._make_invoice(200, "xero-inv-pay-004")
		result, _ = self._run(si, [
			self._payment("xp-004-del", 120, status="DELETED"),
			self._payment("xp-004-ok", 40),
		])

		self.assertEqual(result["status"], "success", result)
		self.assertEqual(len(result["payment_entries"]), 1)
		self.assertFalse(frappe.db.exists("Payment Entry", {"custom_xero_payment_id": "xp-004-del"}))
		self.assertTrue(frappe.db.exists("Payment Entry", {"custom_xero_payment_id": "xp-004-ok"}))

	def test_only_deleted_payments_returns_error_and_leaves_invoice_draft(self):
		si = self._make_invoice(200, "xero-inv-pay-005")
		result, _ = self._run(si, [self._payment("xp-005-del", 120, status="DELETED")])

		self.assertEqual(result["status"], "error")
		si.reload()
		self.assertEqual(si.docstatus, 0)
		self.assertEqual(si.workflow_state, "Synced to Xero")

	def test_amount_is_capped_at_outstanding(self):
		si = self._make_invoice(100, "xero-inv-pay-006")
		result, _ = self._run(si, [
			self._payment("xp-006-a", 150),
			self._payment("xp-006-b", 25),
		])

		self.assertEqual(result["status"], "success", result)
		self.assertEqual(len(result["payment_entries"]), 1)
		self.assertEqual(flt(frappe.db.get_value("Payment Entry", result["payment_entry"], "paid_amount")), 100)
		si.reload()
		self.assertEqual(flt(si.outstanding_amount), 0)

	def test_already_submitted_invoice_is_paid_directly(self):
		si = self._make_invoice(120, "xero-inv-pay-007", workflow_state="Submitted")
		self.assertEqual(si.docstatus, 1)

		result, _ = self._run(si, [self._payment("xp-007-a", 120)])

		self.assertEqual(result["status"], "success", result)
		si.reload()
		self.assertEqual(flt(si.outstanding_amount), 0)
		self.assertEqual(si.status, "Paid")
