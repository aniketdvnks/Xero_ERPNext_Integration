# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

"""Payments ERPNext -> Xero (Payment Entry on_submit / on_cancel / 'Send to Xero')."""

from unittest.mock import patch

import frappe
from frappe.utils import flt

from xero_erpnext_integration.xero_erpnext_integration.apis import payment_entry
from xero_erpnext_integration.xero_erpnext_integration.tests.test_invoice_import import (
	XeroImportTestCase,
	_line,
	_uid,
	make_xero_invoice,
)

APIS = "xero_erpnext_integration.xero_erpnext_integration.apis"
CASH_ACCOUNT = "Cash - XTC"


class PaymentTestCase(XeroImportTestCase):
	def setUp(self):
		super().setUp()
		for path in (f"{APIS}.payment_entry.get_xero_client", f"{APIS}.base.get_xero_client"):
			patcher = patch(path, return_value=self.client)
			patcher.start()
			self.addCleanup(patcher.stop)
		self.bank_id = frappe.generate_hash(length=32)
		self.settings.set(
			"payment_account_mapping",
			[{"xero_account_id": self.bank_id, "xero_account_code": "090", "xero_account_name": "Business Bank", "is_default": 1}],
		)
		self.settings.disable_push_payments_to_xero = 0
		self.settings.save()
		frappe.clear_document_cache("Xero Settings", "Xero Settings")
		self.puts = []
		self.responses["/Payments"] = self._put_payments

	def _put_payments(self, method, endpoint, data, params, headers):
		if method == "PUT":
			self.puts.append(data)
			return {"Payments": [{"PaymentID": f"xp-{_uid()}"} for _ in data["Payments"]]}
		return {"Payments": []}

	def make_invoice_in_xero(self, amount=100):
		"""A submitted ERPNext invoice that is in Xero (imported from Xero)"""
		result = self.sync(make_xero_invoice([_line("Consulting", 1, amount, tax_type="NONE", tax_rate=0)]))
		self.assertEqual(result["status"], "created", result)
		return frappe.get_doc("Sales Invoice", result["sales_invoice"])

	def make_payment(self, invoice, amount=None, submit=True):
		from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

		pe = get_payment_entry("Sales Invoice", invoice.name)
		pe.paid_to = CASH_ACCOUNT
		pe.reference_no = "BANK-REF-1"
		pe.reference_date = pe.posting_date
		if amount is not None:
			pe.paid_amount = pe.received_amount = amount
			pe.references[0].allocated_amount = amount
		pe.insert(ignore_permissions=True)
		if submit:
			pe.submit()
		return pe


class TestPushPayment(PaymentTestCase):
	def test_payment_against_xero_invoice_is_sent_to_xero(self):
		invoice = self.make_invoice_in_xero(100)
		pe = self.make_payment(invoice, amount=40)

		self.assertEqual(len(self.puts), 1)
		sent = self.puts[0]["Payments"][0]
		self.assertEqual(sent["Invoice"]["InvoiceID"], invoice.custom_xero_invoice_number)
		self.assertEqual(sent["Account"], {"AccountID": self.bank_id})
		self.assertEqual(flt(sent["Amount"]), 40)
		self.assertIn(pe.name, sent["Reference"])
		self.assertTrue(frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id").startswith("xp-"))

	def test_payment_for_invoice_not_in_xero_is_not_sent(self):
		invoice = self.make_invoice_in_xero(100)
		frappe.db.set_value("Sales Invoice", invoice.name, "custom_xero_invoice_number", None)
		self.make_payment(invoice)
		self.assertEqual(self.puts, [])

	def test_push_can_be_switched_off(self):
		frappe.db.set_single_value("Xero Settings", "disable_push_payments_to_xero", 1)
		frappe.clear_document_cache("Xero Settings", "Xero Settings")
		self.make_payment(self.make_invoice_in_xero(100))
		self.assertEqual(self.puts, [])

	def test_payments_synced_from_xero_are_not_sent_back(self):
		invoice = self.make_invoice_in_xero(100)
		pe = self.make_payment(invoice, submit=False)
		pe.custom_xero_payment_id = "from-xero"
		pe.submit()
		self.assertEqual(self.puts, [])

	def test_mapped_erpnext_account_wins_over_default(self):
		mapped_id = frappe.generate_hash(length=32)
		self.settings.reload()
		self.settings.append(
			"payment_account_mapping", {"xero_account_id": mapped_id, "xero_account_code": "091", "erpnext_account": CASH_ACCOUNT}
		)
		self.settings.save()
		frappe.clear_document_cache("Xero Settings", "Xero Settings")
		self.make_payment(self.make_invoice_in_xero(100))
		self.assertEqual(self.puts[0]["Payments"][0]["Account"], {"AccountID": mapped_id})

	def test_xero_error_keeps_payment_and_button_resends(self):
		self.settings.set("payment_account_mapping", [])
		self.settings.save()
		frappe.clear_document_cache("Xero Settings", "Xero Settings")
		invoice = self.make_invoice_in_xero(100)

		with patch("frappe.log_error"):
			pe = self.make_payment(invoice)

		self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
		self.assertFalse(frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id"))

		self.settings.reload()
		self.settings.append("payment_account_mapping", {"xero_account_code": "090", "is_default": 1})
		self.settings.save()
		frappe.clear_document_cache("Xero Settings", "Xero Settings")
		result = payment_entry.send_payment_to_xero(pe.name)

		self.assertEqual(result["status"], "success")
		self.assertEqual(self.puts[-1]["Payments"][0]["Account"], {"Code": "090"})
		self.assertTrue(frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id"))

	def test_payment_pushed_from_erpnext_is_not_recorded_again_from_xero(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice import (
			create_payment_entry_from_xero,
		)

		invoice = self.make_invoice_in_xero(100)
		pe = self.make_payment(invoice, amount=40)
		pushed_id = frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id")
		self.responses["/Payments"] = {
			"Payments": [{"PaymentID": pushed_id, "Amount": 40, "Status": "AUTHORISED", "Date": "/Date(1764806400000+0000)/"}]
		}

		result = create_payment_entry_from_xero(frappe._dict(name=invoice.name), {"InvoiceID": invoice.custom_xero_invoice_number}, 40)

		self.assertEqual(result["status"], "info", result)


class TestCancelPayment(PaymentTestCase):
	def test_cancel_deletes_payment_in_xero(self):
		pe = self.make_payment(self.make_invoice_in_xero(100))
		payment_id = frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id")
		posts = []

		def payment(method, endpoint, data, params, headers):
			if method == "POST":
				posts.append((endpoint, data))
			return {"Payments": [{"PaymentID": payment_id, "Status": "AUTHORISED"}]}

		self.responses[f"/Payments/{payment_id}"] = payment
		pe.reload()
		pe.cancel()

		self.assertEqual(posts, [(f"/Payments/{payment_id}", {"Status": "DELETED"})])

	def test_cancel_is_stopped_when_xero_refuses(self):
		pe = self.make_payment(self.make_invoice_in_xero(100))
		payment_id = frappe.db.get_value("Payment Entry", pe.name, "custom_xero_payment_id")

		def refuse(*args):
			raise Exception("Xero down")

		self.responses[f"/Payments/{payment_id}"] = refuse
		pe.reload()
		frappe.db.savepoint("before_cancel")
		with patch("frappe.log_error"), self.assertRaises(frappe.ValidationError):
			pe.cancel()
		# The request is rolled back on the error
		frappe.db.rollback(save_point="before_cancel")
		self.assertEqual(frappe.db.get_value("Payment Entry", pe.name, "docstatus"), 1)
