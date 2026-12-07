# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

# on_cancel imports cancel_invoice_in_xero locally from apis.sales_invoice,
# so it must be patched at its source module.
CANCEL_IN_XERO_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.apis.sales_invoice.cancel_invoice_in_xero"
)


def _make_doc(**kwargs):
	"""Return a lightweight mock Sales Invoice doc."""
	doc = MagicMock()
	doc.name = "SINV-TEST-DOC"
	doc.customer = "_Test Customer"
	doc.contact_person = "Contact Person"
	doc.custom_contact_id = None
	doc.custom_xero_invoice_number = None
	doc.custom_do_not_sync_to_xero = 0
	doc.workflow_state = "Draft"
	doc.is_return = 0
	doc.custom_imported_from_xero = 0
	for k, v in kwargs.items():
		setattr(doc, k, v)
	doc.get = lambda key, default=None: getattr(doc, key, default)
	return doc


# ---------------------------------------------------------------------------
# before_submit
# ---------------------------------------------------------------------------

STATUS_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice._xero_invoice_status"
)


class TestBeforeSubmit(FrappeTestCase):
	"""Invoices imported as Xero drafts may only be submitted once approved in Xero"""

	def _before_submit(self, doc, xero_status):
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			before_submit,
		)

		with patch(STATUS_PATH, return_value=xero_status) as status:
			before_submit(doc)
		return status

	def test_invoice_made_in_erpnext_is_not_checked(self):
		status = self._before_submit(_make_doc(custom_xero_invoice_number="x-1"), "DRAFT")
		status.assert_not_called()

	def test_imported_draft_cannot_be_submitted_by_hand(self):
		doc = _make_doc(custom_imported_from_xero=1, custom_xero_invoice_number="x-2")
		with self.assertRaises(frappe.ValidationError) as error:
			self._before_submit(doc, "DRAFT")
		self.assertIn("Approve it in Xero", str(error.exception))

	def test_imported_invoice_approved_in_xero_can_be_submitted(self):
		doc = _make_doc(custom_imported_from_xero=1, custom_xero_invoice_number="x-3")
		self._before_submit(doc, "AUTHORISED")  # e.g. kept as draft because totals differed

	def test_xero_unreachable_does_not_block(self):
		doc = _make_doc(custom_imported_from_xero=1, custom_xero_invoice_number="x-4")
		self._before_submit(doc, None)

	def test_import_itself_is_not_checked(self):
		doc = _make_doc(custom_imported_from_xero=1, custom_xero_invoice_number="x-5")
		frappe.flags.in_xero_import = True
		try:
			status = self._before_submit(doc, "DRAFT")
		finally:
			frappe.flags.in_xero_import = False
		status.assert_not_called()


# ---------------------------------------------------------------------------
# on_cancel
# ---------------------------------------------------------------------------

class TestOnCancel(FrappeTestCase):

	def test_skips_when_no_xero_invoice_number(self):
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			on_cancel,
		)
		doc = _make_doc(custom_xero_invoice_number=None)
		# Should return silently, no API call
		on_cancel(doc)

	def test_skips_when_do_not_sync_enabled(self):
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			on_cancel,
		)
		doc = _make_doc(custom_xero_invoice_number="xero-123", custom_do_not_sync_to_xero=1)
		on_cancel(doc)  # Should return silently

	def test_calls_cancel_api_when_xero_invoice_exists(self):
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			on_cancel,
		)
		doc = _make_doc(custom_xero_invoice_number="xero-invoice-abc")

		with patch(
			CANCEL_IN_XERO_PATH,
			return_value={"status": "success"},
		) as mock_cancel, patch("frappe.msgprint"):
			on_cancel(doc)

		mock_cancel.assert_called_once_with("xero-invoice-abc")

	def test_logs_error_and_warns_when_cancel_api_fails(self):
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			on_cancel,
		)
		doc = _make_doc(custom_xero_invoice_number="xero-invoice-abc")

		with patch(
			CANCEL_IN_XERO_PATH,
			return_value={"status": "error", "message": "Not found"},
		), patch("frappe.log_error") as mock_log, patch("frappe.msgprint") as mock_msgprint:
			# Should not raise — on_cancel shows msgprint warning instead
			on_cancel(doc)

		mock_log.assert_called_once()
		mock_msgprint.assert_called_once()
		self.assertEqual(mock_msgprint.call_args.kwargs.get("indicator"), "orange")

	def test_info_status_is_not_treated_as_failure(self):
		"""Already VOIDED/PAID in Xero returns status 'info' — no error log, no warning."""
		from xero_erpnext_integration.xero_erpnext_integration.custom_scripts.sales_invoice import (
			on_cancel,
		)
		doc = _make_doc(custom_xero_invoice_number="xero-invoice-abc")

		with patch(
			CANCEL_IN_XERO_PATH,
			return_value={"status": "info", "message": "already VOIDED"},
		) as mock_cancel, patch("frappe.log_error") as mock_log, patch("frappe.msgprint") as mock_msgprint:
			on_cancel(doc)

		mock_cancel.assert_called_once_with("xero-invoice-abc")
		mock_log.assert_not_called()
		mock_msgprint.assert_not_called()
