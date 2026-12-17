# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

from datetime import datetime, timedelta
from unittest.mock import MagicMock, call, patch

import frappe
from frappe.tests.utils import FrappeTestCase

XERO_CLIENT_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.get_xero_client"
)


# ---------------------------------------------------------------------------
# sync_voided_invoices
# ---------------------------------------------------------------------------

class TestSyncVoidedInvoices(FrappeTestCase):

	@patch(XERO_CLIENT_PATH)
	def test_returns_early_when_no_response(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = None
		mock_factory.return_value = mock_client

		from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
			sync_voided_invoices,
		)
		# Should not raise
		sync_voided_invoices()

	@patch(XERO_CLIENT_PATH)
	def test_processes_each_voided_invoice(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {
			"Invoices": [
				{"InvoiceID": "xero-id-1", "InvoiceNumber": "INV-001"},
				{"InvoiceID": "xero-id-2", "InvoiceNumber": "INV-002"},
			]
		}
		mock_factory.return_value = mock_client

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.process_voided_invoice"
		) as mock_process:
			from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
				sync_voided_invoices,
			)
			sync_voided_invoices()

		self.assertEqual(mock_process.call_count, 2)

	@patch(XERO_CLIENT_PATH)
	def test_handles_empty_invoices_list(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {"Invoices": []}
		mock_factory.return_value = mock_client

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.process_voided_invoice"
		) as mock_process:
			from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
				sync_voided_invoices,
			)
			sync_voided_invoices()

		mock_process.assert_not_called()


	@patch(XERO_CLIENT_PATH)
	def test_queries_voided_accrec_since_yesterday_without_date_filter(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {"Invoices": []}
		mock_factory.return_value = mock_client

		from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
			sync_voided_invoices,
		)
		sync_voided_invoices()

		mock_client.make_request.assert_called_once()
		args, kwargs = mock_client.make_request.call_args
		self.assertEqual(args[:2], ("GET", "/Invoices"))

		where = kwargs["params"]["where"]
		self.assertEqual(where, 'Type=="ACCREC" AND Status=="VOIDED"')
		self.assertNotIn("Date", where)

		since = kwargs["headers"]["If-Modified-Since"]
		parsed = datetime.strptime(since, "%Y-%m-%dT%H:%M:%S")
		age = datetime.utcnow() - parsed
		self.assertTrue(timedelta(hours=23) < age < timedelta(hours=25), age)

	@patch(XERO_CLIENT_PATH)
	def test_skips_api_call_when_integration_disabled(self, mock_factory):
		mock_client = MagicMock()
		mock_client.settings.enable = 0
		mock_factory.return_value = mock_client

		from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
			sync_voided_invoices,
		)
		sync_voided_invoices()

		mock_client.make_request.assert_not_called()


# ---------------------------------------------------------------------------
# process_voided_invoice
# ---------------------------------------------------------------------------

class TestProcessVoidedInvoice(FrappeTestCase):

	def test_skips_when_no_matching_erpnext_invoice(self):
		# frappe.get_all is patched globally, so frappe.log_error must be patched too
		# (Error Log meta loading would otherwise use the patched get_all)
		with patch("frappe.get_all", return_value=[]), patch("frappe.log_error"):
			from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
				process_voided_invoice,
			)
			# Should not raise
			process_voided_invoice({"InvoiceID": "unknown-id", "InvoiceNumber": "INV-X"})

	def test_skips_already_cancelled_invoice(self):
		with patch("frappe.get_all", return_value=[{"name": "SINV-001", "docstatus": 2, "grand_total": 100}]), \
			 patch("frappe.log_error"):
			with patch(
				"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.cancel_invoice_in_erpnext"
			) as mock_cancel:
				from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
					process_voided_invoice,
				)
				process_voided_invoice({"InvoiceID": "xero-id", "InvoiceNumber": "INV-001"})

		mock_cancel.assert_not_called()

	def test_skips_draft_invoice(self):
		with patch("frappe.get_all", return_value=[{"name": "SINV-002", "docstatus": 0, "grand_total": 100}]), \
			 patch("frappe.log_error"):
			with patch(
				"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.cancel_invoice_in_erpnext"
			) as mock_cancel:
				from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
					process_voided_invoice,
				)
				process_voided_invoice({"InvoiceID": "xero-id", "InvoiceNumber": "INV-002"})

		mock_cancel.assert_not_called()

	def test_cancels_submitted_invoice(self):
		with patch("frappe.get_all", return_value=[{"name": "SINV-003", "docstatus": 1, "grand_total": 100}]), \
			 patch("frappe.log_error"):
			with patch(
				"xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync.cancel_invoice_in_erpnext"
			) as mock_cancel:
				from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
					process_voided_invoice,
				)
				process_voided_invoice({"InvoiceID": "xero-id", "InvoiceNumber": "INV-003"})

		mock_cancel.assert_called_once()


# ---------------------------------------------------------------------------
# cancel_invoice_in_erpnext
# ---------------------------------------------------------------------------

class TestCancelInvoiceInErpnext(FrappeTestCase):

	def test_cancels_and_adds_comment(self):
		mock_doc = MagicMock()
		mock_doc.name = "SINV-004"

		with patch("frappe.get_doc", return_value=mock_doc), patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.zatca.phase2_enabled", return_value=False
		):
			from xero_erpnext_integration.xero_erpnext_integration.schedulers.voided_invoice_sync import (
				cancel_invoice_in_erpnext,
			)
			cancel_invoice_in_erpnext(
				{"name": "SINV-004"}, "xero-uuid", "INV-004"
			)

		mock_doc.cancel.assert_called_once()
		mock_doc.add_comment.assert_called_once()
		comment_text = mock_doc.add_comment.call_args[0][1]
		self.assertIn("xero-uuid", comment_text)
