# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

XERO_CLIENT_PATH = (
	"xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.get_xero_client"
)


def _make_mock_payment(payment_type="Receive", xero_invoice_id="xero-inv-id", paid_to="Cash - TC"):
	payment = MagicMock()
	payment.payment_type = payment_type
	payment.paid_amount = 500.0
	payment.posting_date = frappe.utils.getdate()
	payment.reference_no = "REF-001"
	payment.paid_to = paid_to

	ref = MagicMock()
	ref.reference_doctype = "Sales Invoice"
	ref.reference_name = "SINV-TEST"
	payment.references = [ref]

	sinv = MagicMock()
	sinv.get = lambda k: xero_invoice_id if k == "custom_xero_invoice_number" else None

	payment.get_doc_side_effects = {"Sales Invoice": sinv}
	return payment


class TestCreatePayment(FrappeTestCase):

	def test_throws_when_payment_type_is_not_receive(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import create_payment
		mock_payment = _make_mock_payment(payment_type="Pay")
		self.assertRaises(frappe.ValidationError, create_payment, mock_payment)

	@patch(XERO_CLIENT_PATH)
	def test_throws_when_no_xero_invoice_id_on_reference(self, mock_factory):
		mock_factory.return_value = MagicMock()

		from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import create_payment
		mock_payment = _make_mock_payment(xero_invoice_id=None)

		sinv = MagicMock()
		sinv.get.return_value = None
		with patch("frappe.get_doc", return_value=sinv):
			self.assertRaises(frappe.ValidationError, create_payment, mock_payment)

	@patch(XERO_CLIENT_PATH)
	def test_successful_create_returns_payment_id(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {
			"Payments": [{"PaymentID": "xero-pay-id-001"}]
		}
		mock_factory.return_value = mock_client

		mock_payment = _make_mock_payment()
		sinv = MagicMock()
		sinv.get.return_value = "xero-inv-id"

		with patch("frappe.get_doc", return_value=sinv), \
			 patch(
				"xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.get_account_code",
				return_value="880",
			 ):
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import create_payment
			result = create_payment(mock_payment)

		self.assertEqual(result["status"], "success")
		self.assertIn("xero-pay-id-001", result["message"])


	@patch(XERO_CLIENT_PATH)
	def test_stores_xero_payment_id_on_payment_entry(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {
			"Payments": [{"PaymentID": "xero-pay-id-002"}]
		}
		mock_factory.return_value = mock_client

		mock_payment = _make_mock_payment()
		mock_payment.name = "PE-TEST-0001"
		mock_payment.get = lambda k, d=None: {"name": "PE-TEST-0001"}.get(k, d)
		sinv = MagicMock()
		sinv.get.return_value = "xero-inv-id"

		with patch("frappe.get_doc", return_value=sinv), \
			 patch("frappe.db.set_value") as mock_set_value, \
			 patch(
				"xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.get_account_code",
				return_value="880",
			 ):
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import create_payment
			result = create_payment(mock_payment)

		self.assertEqual(result["status"], "success")
		mock_set_value.assert_called_once()
		args = mock_set_value.call_args[0]
		self.assertEqual(
			args, ("Payment Entry", "PE-TEST-0001", "custom_xero_payment_id", "xero-pay-id-002")
		)
		# Payload pushed to Xero references the Xero invoice
		payload = mock_client.make_request.call_args.kwargs["data"]["Payments"][0]
		self.assertEqual(payload["Invoice"]["InvoiceID"], "xero-inv-id")

	@patch(XERO_CLIENT_PATH)
	def test_does_not_store_payment_id_when_missing_in_response(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {"Payments": [{}]}
		mock_factory.return_value = mock_client

		mock_payment = _make_mock_payment()
		mock_payment.get = lambda k, d=None: {"name": "PE-TEST-0002"}.get(k, d)
		sinv = MagicMock()
		sinv.get.return_value = "xero-inv-id"

		with patch("frappe.get_doc", return_value=sinv), \
			 patch("frappe.db.set_value") as mock_set_value, \
			 patch(
				"xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.get_account_code",
				return_value="880",
			 ):
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import create_payment
			create_payment(mock_payment)

		mock_set_value.assert_not_called()


class TestGetAccountCode(FrappeTestCase):

	def test_returns_default_code_880(self):
		mock_account = MagicMock()
		with patch("frappe.get_doc", return_value=mock_account):
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import get_account_code
			result = get_account_code("Cash - _TC")
		self.assertEqual(result, "880")

	def test_returns_none_on_missing_account(self):
		# frappe.log_error itself calls frappe.get_doc, so it must be patched as well
		with patch("frappe.get_doc", side_effect=frappe.DoesNotExistError("Account not found")), \
			 patch("frappe.log_error") as mock_log:
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import get_account_code
			result = get_account_code("Non-Existent Account")
		self.assertIsNone(result)
		mock_log.assert_called_once()


class TestSyncPaymentToXero(FrappeTestCase):

	@patch(XERO_CLIENT_PATH)
	def test_delegates_to_create_payment(self, mock_factory):
		mock_client = MagicMock()
		mock_client.make_request.return_value = {
			"Payments": [{"PaymentID": "xero-pay-999"}]
		}
		mock_factory.return_value = mock_client

		mock_payment = _make_mock_payment()
		sinv = MagicMock()
		sinv.get.return_value = "xero-inv-id"

		with patch("frappe.get_doc", side_effect=lambda dt, name=None: (
			mock_payment if dt == "Payment Entry" else sinv
		)), \
			 patch(
				"xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry.get_account_code",
				return_value="880",
			 ):
			from xero_erpnext_integration.xero_erpnext_integration.apis.payment_entry import (
				sync_payment_to_xero,
			)
			result = sync_payment_to_xero("PE-FAKE-001")

		self.assertEqual(result["status"], "success")
