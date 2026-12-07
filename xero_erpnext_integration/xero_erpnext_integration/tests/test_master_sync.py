# Copyright (c) 2025, nasirucode and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe

from xero_erpnext_integration.xero_erpnext_integration.apis import invoice_import, master_sync, webhook
from xero_erpnext_integration.xero_erpnext_integration.tests.test_invoice_import import (
	COMPANY,
	IMPORT_CLIENT_PATH,
	XeroImportTestCase,
	_uid,
)

MASTER_CLIENT_PATH = "xero_erpnext_integration.xero_erpnext_integration.apis.master_sync.get_xero_client"
BASE_CLIENT_PATH = "xero_erpnext_integration.xero_erpnext_integration.apis.base.get_xero_client"


class MasterSyncTestCase(XeroImportTestCase):
	def setUp(self):
		super().setUp()
		for path in (MASTER_CLIENT_PATH, IMPORT_CLIENT_PATH, BASE_CLIENT_PATH):
			patcher = patch(path, return_value=self.client)
			patcher.start()
			self.addCleanup(patcher.stop)
		for method in ("commit", "rollback"):
			patcher = patch.object(frappe.db, method)
			patcher.start()
			self.addCleanup(patcher.stop)


class TestSyncCustomers(MasterSyncTestCase):
	def test_creates_links_skips_and_pages(self):
		existing_name = f"Existing Customer {_uid()}"
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": existing_name,
				"customer_group": "Commercial",
				"territory": "United States",
			}
		).insert(ignore_permissions=True)
		linked_id = _uid()
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"Linked {_uid()}",
				"customer_group": "Commercial",
				"territory": "United States",
				"custom_contact_id": linked_id,
			}
		).insert(ignore_permissions=True)

		new_id, existing_id = _uid(), _uid()
		page_one = [{"ContactID": _uid(), "Name": f"Bulk {i} {_uid()}", "IsCustomer": True} for i in range(96)]
		page_one += [
			{"ContactID": new_id, "Name": f"Fresh Customer {_uid()}", "IsCustomer": True},
			{"ContactID": existing_id, "Name": existing_name, "IsCustomer": True},
			{"ContactID": linked_id, "Name": "Whatever", "IsCustomer": True},
			{"ContactID": _uid(), "Name": f"Supplier only {_uid()}", "IsCustomer": False},
		]
		page_two = [{"ContactID": _uid(), "Name": "Archived", "ContactStatus": "ARCHIVED", "IsCustomer": True}]

		def contacts(method, endpoint, data, params, headers):
			self.assertNotIn("where", params)
			return {"Contacts": page_one if params["page"] == 1 else page_two}

		self.responses["/Contacts"] = contacts
		counts = master_sync.sync_customers(self.client)

		self.assertEqual(counts, {"created": 97, "linked": 1, "already linked": 1, "failed": 0})
		self.assertTrue(frappe.db.exists("Customer", {"custom_contact_id": new_id}))
		self.assertEqual(frappe.db.get_value("Customer", {"customer_name": existing_name}, "custom_contact_id"), existing_id)

	def test_contact_linked_customer_is_linked_not_created(self):
		contact_id = _uid()
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": f"Via Contact {_uid()}",
				"customer_group": "Commercial",
				"territory": "United States",
			}
		).insert(ignore_permissions=True)
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": f"Person {_uid()}",
				"custom_contact_id": contact_id,
				"links": [{"link_doctype": "Customer", "link_name": customer.name}],
			}
		).insert(ignore_permissions=True)
		self.responses["/Contacts"] = {
			"Contacts": [{"ContactID": contact_id, "Name": "Different Name In Xero", "IsCustomer": True}]
		}
		counts = master_sync.sync_customers(self.client)
		self.assertEqual(counts["linked"], 1)
		self.assertEqual(counts["created"], 0)
		self.assertEqual(frappe.db.get_value("Customer", customer.name, "custom_contact_id"), contact_id)

	def test_incremental_sends_if_modified_since(self):
		self.responses["/Contacts"] = {"Contacts": []}
		master_sync.sync_customers(self.client, since="2026-12-01 05:00:00")
		call = self.client.make_request.call_args
		self.assertEqual(call.kwargs["headers"], {"If-Modified-Since": "2026-12-01T05:00:00"})


class TestSyncItems(MasterSyncTestCase):
	def test_creates_sold_items_only(self):
		new_code, existing_code, purchase_code = f"XI-{_uid()}", f"XI-{_uid()}", f"XI-{_uid()}"
		invoice_import._create_item(existing_code, "Existing")
		self.responses["/Items"] = {
			"Items": [
				{"Code": new_code, "Name": "New thing", "Description": "Desc", "IsSold": True},
				{"Code": existing_code, "Name": "Existing", "IsSold": True},
				{"Code": purchase_code, "Name": "Bought only", "IsSold": False},
				{"Name": "No code"},
			]
		}
		counts = master_sync.sync_items(self.client)

		self.assertEqual(counts, {"created": 1, "already exist": 1, "not sold (skipped)": 1, "failed": 0})
		item = frappe.get_doc("Item", new_code)
		self.assertEqual(item.item_name, "New thing")
		self.assertEqual(item.is_stock_item, 0)
		self.assertFalse(frappe.db.exists("Item", purchase_code))


class TestRunMasterSync(MasterSyncTestCase):
	def setUp(self):
		super().setUp()
		self.responses["/TaxRates"] = {"TaxRates": [{"TaxType": "OUTPUT", "Name": "Tax", "EffectiveRate": 10}]}
		self.responses["/Accounts"] = {"Accounts": [{"Code": "200", "Name": "Sales"}]}
		self.responses["/Organisation"] = {"Organisations": [{"BaseCurrency": "USD"}]}
		self.responses["/Contacts"] = {"Contacts": [{"ContactID": _uid(), "Name": f"MS {_uid()}", "IsCustomer": True}]}
		self.responses["/Items"] = {"Items": [{"Code": f"MS-{_uid()}", "Name": "MS item", "IsSold": True}]}
		frappe.db.set_single_value("Xero Settings", "last_master_sync", None)

	def test_success_sets_last_sync_and_summary(self):
		result = master_sync.run_master_sync()
		self.assertEqual(result["status"], "success", result)
		self.assertEqual(result["summary"]["Base currency"], "USD")
		self.assertEqual(result["summary"]["Customers"]["created"], 1)
		self.assertEqual(result["summary"]["Items"]["created"], 1)
		self.assertTrue(frappe.db.get_single_value("Xero Settings", "last_master_sync"))
		self.assertIn("Customers: created 1", frappe.db.get_single_value("Xero Settings", "master_sync_summary"))

	def test_failure_keeps_last_sync_empty(self):
		def boom(*args):
			raise Exception("Xero down")

		self.responses["/Items"] = boom
		with patch.object(frappe, "log_error"):
			result = master_sync.run_master_sync()
		self.assertEqual(result["status"], "error")
		self.assertIn("Xero down", result["errors"][0])
		# Other steps still ran
		self.assertEqual(result["summary"]["Customers"]["created"], 1)
		raw = frappe.db.sql(
			"select value from `tabSingles` where doctype='Xero Settings' and field='last_master_sync'"
		)
		raw = raw[0][0] if raw else None
		self.assertFalse(raw)


class TestSetupGate(MasterSyncTestCase):
	def test_import_blocked_until_master_sync(self):
		self.settings.last_master_sync = None
		result = invoice_import.import_invoices_from_xero()
		self.assertEqual(result["status"], "error")
		self.assertIn("Sync Master Data", result["message"])
		self.assertFalse([c for c in self.client.make_request.call_args_list if c.args[1] == "/Invoices"])

	def test_import_blocked_when_foreign_base_currency_not_set_up(self):
		self.responses["/Organisation"] = {"Organisations": [{"BaseCurrency": "XAF"}]}
		result = invoice_import.import_invoices_from_xero()
		self.assertEqual(result["status"], "error")
		self.assertIn("Receivable account in XAF", result["message"])

	def test_import_blocked_without_defaults(self):
		self.settings.default_income_account = None
		result = invoice_import.import_invoices_from_xero()
		self.assertEqual(result["status"], "error")
		self.assertIn("Default Income Account", result["message"])

	def test_setup_status_lists_checks(self):
		self.responses["/Organisation"] = {"Organisations": [{"BaseCurrency": "USD"}]}
		frappe.db.set_single_value("Xero Settings", "webhook_secret", None)
		with patch.object(master_sync.frappe, "only_for"), patch(
			"frappe.model.document.Document.get_password", return_value="token"
		):
			status = master_sync.get_setup_status()
		labels = {c["label"]: c["status"] for c in status["checks"]}
		self.assertEqual(labels["Currency"], "ok")
		self.assertEqual(labels["Master data"], "ok")
		self.assertEqual(labels["Real-time sync"], "warn")
		self.assertFalse(status["realtime"])
		self.assertTrue(status["webhook_url"].endswith("apis.webhook.webhook"))
		self.assertEqual(frappe.db.get_value("Company", COMPANY, "default_currency"), "USD")


class TestContactWebhook(MasterSyncTestCase):
	def test_contact_event_creates_customer(self):
		contact_id = _uid()
		self.responses[f"/Contacts/{contact_id}"] = {
			"Contacts": [{"ContactID": contact_id, "Name": f"Webhook Cust {_uid()}", "IsCustomer": True}]
		}
		webhook.process_webhook_event({"eventCategory": "CONTACT", "eventType": "CREATE", "resourceId": contact_id})
		self.assertTrue(frappe.db.exists("Customer", {"custom_contact_id": contact_id}))

	def test_non_customer_contact_ignored(self):
		contact_id = _uid()
		self.responses[f"/Contacts/{contact_id}"] = {
			"Contacts": [{"ContactID": contact_id, "Name": f"Supplier {_uid()}", "IsCustomer": False}]
		}
		webhook.process_webhook_event({"eventCategory": "CONTACT", "eventType": "UPDATE", "resourceId": contact_id})
		self.assertFalse(frappe.db.exists("Customer", {"custom_contact_id": contact_id}))
