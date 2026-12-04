# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

import base64
import hashlib
import hmac
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

WEBHOOK_MODULE = "xero_erpnext_integration.xero_erpnext_integration.apis.webhook"


# ---------------------------------------------------------------------------
# handle_intent_to_receive (GET)
# ---------------------------------------------------------------------------

class TestHandleIntentToReceive(FrappeTestCase):

	def _make_get_request(self, challenge=None):
		mock_request = MagicMock()
		mock_request.method = "GET"
		mock_request.args = {"challenge": challenge} if challenge else {}
		return mock_request

	def test_returns_challenge_value_when_present(self):
		mock_request = self._make_get_request(challenge="abc123")

		with patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_intent_to_receive,
			)
			result = handle_intent_to_receive()

		self.assertEqual(result, "abc123")

	def test_returns_400_when_no_challenge(self):
		mock_request = self._make_get_request()

		with patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_intent_to_receive,
			)
			result = handle_intent_to_receive()

		self.assertEqual(result, "Bad Request")


# ---------------------------------------------------------------------------
# handle_webhook_event (POST)
# ---------------------------------------------------------------------------

class TestHandleWebhookEvent(FrappeTestCase):

	def _build_signature(self, secret, body):
		hashed = hmac.new(bytes(secret, "utf8"), body, hashlib.sha256)
		return base64.b64encode(hashed.digest()).decode("utf-8")

	def test_returns_401_when_signature_missing(self):
		mock_request = MagicMock()
		mock_request.headers = {}
		mock_request.data = b"{}"

		mock_settings = MagicMock()
		mock_settings.webhook_secret = "test-secret"

		with patch("frappe.get_single", return_value=mock_settings), \
			 patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_webhook_event,
			)
			result = handle_webhook_event()

		self.assertEqual(result, "Unauthorized")

	def test_returns_401_when_signature_invalid(self):
		body = b'{"events":[]}'
		mock_request = MagicMock()
		mock_request.headers = {"X-Xero-Signature": "invalid-sig"}
		mock_request.data = body

		mock_settings = MagicMock()
		mock_settings.webhook_secret = "test-secret"

		with patch("frappe.get_single", return_value=mock_settings), \
			 patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_webhook_event,
			)
			result = handle_webhook_event()

		self.assertEqual(result, "Unauthorized")

	def test_returns_ok_with_valid_signature_and_no_events(self):
		secret = "test-secret"
		body = b'{"events":[]}'
		sig = self._build_signature(secret, body)

		mock_request = MagicMock()
		mock_request.headers = {"X-Xero-Signature": sig}
		mock_request.data = body
		mock_request.json = {"events": []}

		mock_settings = MagicMock()
		mock_settings.webhook_secret = secret

		with patch("frappe.get_single", return_value=mock_settings), \
			 patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_webhook_event,
			)
			result = handle_webhook_event()

		self.assertEqual(result, "OK")


	def test_valid_signature_with_events_enqueues_background_job(self):
		secret = "test-secret"
		body = b'{"events":[{"eventCategory":"INVOICE","eventType":"UPDATE","resourceId":"inv-1"}]}'
		sig = self._build_signature(secret, body)
		events = [{"eventCategory": "INVOICE", "eventType": "UPDATE", "resourceId": "inv-1"}]

		mock_request = MagicMock()
		mock_request.headers = {"X-Xero-Signature": sig}
		mock_request.data = body
		mock_request.json = {"events": events}

		mock_settings = MagicMock()
		mock_settings.webhook_secret = secret

		with patch("frappe.get_single", return_value=mock_settings), \
			 patch("frappe.enqueue") as mock_enqueue, \
			 patch(f"{WEBHOOK_MODULE}.process_webhook_event") as mock_process, \
			 patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_webhook_event,
			)
			result = handle_webhook_event()

		self.assertEqual(result, "OK")
		self.assertEqual(mock_local.response.http_status_code, 200)
		# Work is deferred to a background job, never processed inline
		mock_process.assert_not_called()
		mock_enqueue.assert_called_once()
		self.assertEqual(mock_enqueue.call_args[0][0], f"{WEBHOOK_MODULE}.process_webhook_events")
		self.assertEqual(mock_enqueue.call_args.kwargs["events"], events)

	def test_valid_signature_without_events_does_not_enqueue(self):
		secret = "test-secret"
		body = b'{"events":[]}'
		sig = self._build_signature(secret, body)

		mock_request = MagicMock()
		mock_request.headers = {"X-Xero-Signature": sig}
		mock_request.data = body
		mock_request.json = {"events": []}

		mock_settings = MagicMock()
		mock_settings.webhook_secret = secret

		with patch("frappe.get_single", return_value=mock_settings), \
			 patch("frappe.enqueue") as mock_enqueue, \
			 patch("frappe.local") as mock_local:
			mock_local.request = mock_request
			mock_local.response = MagicMock()
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import (
				handle_webhook_event,
			)
			result = handle_webhook_event()

		self.assertEqual(result, "OK")
		mock_enqueue.assert_not_called()


# ---------------------------------------------------------------------------
# process_webhook_event
# ---------------------------------------------------------------------------

class TestProcessWebhookEvent(FrappeTestCase):

	def test_invoice_update_event_triggers_update(self):
		event = {
			"eventCategory": "INVOICE",
			"eventType": "UPDATE",
			"resourceId": "xero-invoice-id",
		}

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.webhook.update_invoice_from_xero"
		) as mock_update:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import process_webhook_event
			process_webhook_event(event)

		mock_update.assert_called_once_with("xero-invoice-id")

	def test_non_invoice_event_is_ignored(self):
		event = {
			"eventCategory": "CONTACT",
			"eventType": "UPDATE",
			"resourceId": "xero-contact-id",
		}

		with patch(
			"xero_erpnext_integration.xero_erpnext_integration.apis.webhook.update_invoice_from_xero"
		) as mock_update:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import process_webhook_event
			process_webhook_event(event)

		mock_update.assert_not_called()

	def test_invoice_create_event_triggers_update(self):
		event = {
			"eventCategory": "INVOICE",
			"eventType": "CREATE",
			"resourceId": "new-xero-invoice-id",
		}

		with patch(f"{WEBHOOK_MODULE}.update_invoice_from_xero") as mock_update:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import process_webhook_event
			process_webhook_event(event)

		mock_update.assert_called_once_with("new-xero-invoice-id")

	def test_unknown_invoice_event_type_is_ignored(self):
		event = {"eventCategory": "INVOICE", "eventType": "DELETE", "resourceId": "x"}

		with patch(f"{WEBHOOK_MODULE}.update_invoice_from_xero") as mock_update:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import process_webhook_event
			process_webhook_event(event)

		mock_update.assert_not_called()


# ---------------------------------------------------------------------------
# process_webhook_events (background job)
# ---------------------------------------------------------------------------

class TestProcessWebhookEvents(FrappeTestCase):

	def _run(self, events, tenant_id="tenant-A"):
		from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import process_webhook_events

		with patch("frappe.set_user") as mock_set_user, \
			 patch("frappe.db.get_single_value", return_value=tenant_id), \
			 patch("frappe.db.commit"), \
			 patch(f"{WEBHOOK_MODULE}.process_webhook_event") as mock_process:
			process_webhook_events(events)

		mock_set_user.assert_called_once_with("Administrator")
		return mock_process

	def test_skips_events_for_other_tenants(self):
		events = [
			{"tenantId": "tenant-A", "eventCategory": "INVOICE", "eventType": "UPDATE", "resourceId": "a"},
			{"tenantId": "tenant-B", "eventCategory": "INVOICE", "eventType": "UPDATE", "resourceId": "b"},
		]
		mock_process = self._run(events, tenant_id="tenant-A")

		mock_process.assert_called_once_with(events[0])

	def test_processes_all_events_when_tenant_not_configured(self):
		events = [
			{"tenantId": "tenant-A", "resourceId": "a"},
			{"tenantId": "tenant-B", "resourceId": "b"},
		]
		mock_process = self._run(events, tenant_id=None)

		self.assertEqual(mock_process.call_count, 2)

	def test_handles_empty_events(self):
		mock_process = self._run(None)
		mock_process.assert_not_called()


# ---------------------------------------------------------------------------
# update_invoice_from_xero
# ---------------------------------------------------------------------------

class TestUpdateInvoiceFromXero(FrappeTestCase):

	SYNC_PATH = "xero_erpnext_integration.xero_erpnext_integration.apis.invoice_import.sync_invoice_from_xero"

	def test_delegates_to_invoice_import(self):
		with patch(self.SYNC_PATH, return_value={"status": "success"}) as mock_sync:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import update_invoice_from_xero
			result = update_invoice_from_xero("xero-inv-42")

		mock_sync.assert_called_once_with(invoice_id="xero-inv-42")
		self.assertEqual(result, {"status": "success"})

	def test_rolls_back_and_logs_on_error(self):
		with patch(self.SYNC_PATH, side_effect=Exception("boom")), \
			 patch("frappe.db.rollback") as mock_rollback, \
			 patch("frappe.log_error") as mock_log:
			from xero_erpnext_integration.xero_erpnext_integration.apis.webhook import update_invoice_from_xero
			result = update_invoice_from_xero("xero-inv-42")

		self.assertIsNone(result)
		mock_rollback.assert_called_once()
		mock_log.assert_called_once()
