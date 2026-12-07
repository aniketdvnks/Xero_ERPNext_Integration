# Copyright (c) 2025, nasirucode and contributors
# For license information, please see license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from xero_erpnext_integration.xero_erpnext_integration.custom_scripts import sales_invoice as si_events
from xero_erpnext_integration.xero_erpnext_integration.tests.test_invoice_import import (
	XeroImportTestCase,
	_line,
	make_xero_invoice,
)

CREATE_PATH = "xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.create_invoice"


def _doc(**values):
	doc = MagicMock()
	data = {
		"custom_imported_from_xero": 0,
		"custom_do_not_sync_to_xero": 0,
		"custom_xero_invoice_number": None,
		"is_return": 0,
	}
	data.update(values)
	doc.get.side_effect = lambda key, default=None: data.get(key, default)
	doc.grand_total = values.get("grand_total", 100)
	return doc


class TestPushOnSubmit(FrappeTestCase):
	def setUp(self):
		self.settings = frappe._dict(enable=1, disable_push_to_xero=0)
		patcher = patch.object(si_events.frappe, "get_cached_doc", return_value=self.settings)
		patcher.start()
		self.addCleanup(patcher.stop)
		patcher = patch.object(si_events.frappe, "msgprint")
		self.msgprint = patcher.start()
		self.addCleanup(patcher.stop)

	def test_new_invoice_is_created_in_xero(self):
		with patch(CREATE_PATH) as create:
			doc = _doc()
			si_events.on_submit(doc)
		create.assert_called_once_with(doc, update_invoice=False)

	def test_invoice_already_in_xero_is_updated(self):
		with patch(CREATE_PATH) as create:
			doc = _doc(custom_xero_invoice_number="abc")
			si_events.on_submit(doc)
		create.assert_called_once_with(doc, update_invoice=True)

	def test_skipped_cases(self):
		cases = [
			_doc(grand_total=0),
			_doc(custom_imported_from_xero=1),
			_doc(custom_do_not_sync_to_xero=1),
			_doc(is_return=1),
		]
		with patch(CREATE_PATH) as create:
			for doc in cases:
				si_events.on_submit(doc)
			self.settings.disable_push_to_xero = 1
			si_events.on_submit(_doc())
			self.settings.disable_push_to_xero = 0
			self.settings.enable = 0
			si_events.on_submit(_doc())
		create.assert_not_called()

	def test_xero_error_stops_submit(self):
		with patch(CREATE_PATH, side_effect=frappe.ValidationError("Xero said no")):
			self.assertRaises(frappe.ValidationError, si_events.on_submit, _doc())

	def test_flag_skips_push(self):
		frappe.flags.in_xero_import = True
		try:
			with patch(CREATE_PATH) as create:
				si_events.on_submit(_doc())
		finally:
			frappe.flags.in_xero_import = False
		create.assert_not_called()


class TestCreateInvoiceZeroTotal(FrappeTestCase):
	def test_zero_total_is_refused(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis import sales_invoice

		invoice = frappe._dict(doctype="Sales Invoice", grand_total=0, customer="X")
		with patch.object(sales_invoice, "get_xero_client"), patch.object(frappe, "log_error"):
			with self.assertRaises(frappe.ValidationError) as ctx:
				sales_invoice.create_invoice(invoice)
		self.assertIn("total of 0", str(ctx.exception))


class TestZeroTotalImport(XeroImportTestCase):
	def test_zero_total_xero_invoice_is_not_imported(self):
		xero_invoice = make_xero_invoice([_line("Free", 1, 0)])
		xero_invoice["Total"] = 0
		result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "skipped")
		self.assertEqual(self.invoices_for(xero_invoice), [])
