# Copyright (c) 2026, nasirucode and contributors
# For license information, please see license.txt

"""Working together with ZATCA (ksa_compliance). ksa_compliance itself is mocked, so these
tests also run on sites where it is not installed."""

import random
import sys
import types
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase
from frappe.utils import flt

from xero_erpnext_integration.xero_erpnext_integration.apis import invoice_import, zatca
from xero_erpnext_integration.xero_erpnext_integration.custom_scripts import sales_invoice as si_events
from xero_erpnext_integration.xero_erpnext_integration.schedulers import voided_invoice_sync
from xero_erpnext_integration.xero_erpnext_integration.tests.test_invoice_import import (
	COMPANY,
	COST_CENTER,
	TAX_ACCOUNT,
	TAX_RATE,
	XeroImportTestCase,
	_line,
	make_xero_invoice,
)
from xero_erpnext_integration.xero_erpnext_integration.tests.test_push_on_submit import CREATE_PATH, _doc


def _invoice(**values):
	data = {
		"name": "ACC-SINV-TEST-1",
		"company": "Test Co",
		"posting_date": "2026-12-16",
		"custom_imported_from_xero": 0,
		"is_consolidated": 0,
		"is_return": 0,
	}
	data.update(values)
	return frappe._dict(data)


class TestHandledByZatca(FrappeTestCase):
	def test_new_invoice_with_phase2_on(self):
		with patch.object(zatca, "phase2_enabled", return_value=True):
			self.assertTrue(zatca.handled_by_zatca(_invoice()))

	def test_not_handled(self):
		with patch.object(zatca, "phase2_enabled", return_value=True):
			self.assertFalse(zatca.handled_by_zatca(_invoice(is_consolidated=1)))
			self.assertFalse(zatca.handled_by_zatca(_invoice(posting_date="2024-02-29")))
		with patch.object(zatca, "phase2_enabled", return_value=False):
			self.assertFalse(zatca.handled_by_zatca(_invoice()))

	def test_imported_invoice_from_the_start_date_on(self):
		with patch.object(zatca, "phase2_enabled", return_value=True), patch.object(
			zatca, "_start_date", return_value="2026-12-17"
		):
			handled = lambda **values: zatca.handled_by_zatca(_invoice(custom_imported_from_xero=1, **values))
			self.assertTrue(handled(posting_date="2026-12-17"))
			self.assertFalse(handled(posting_date="2026-12-16"))
			# A credit note follows the invoice it corrects
			with patch.object(zatca, "was_sent", return_value=True):
				self.assertTrue(handled(posting_date="2026-12-18", is_return=1, return_against="INV-1"))
			with patch.object(zatca, "was_sent", return_value=False):
				self.assertFalse(handled(posting_date="2026-12-18", is_return=1, return_against="INV-OLD"))

	def test_imported_invoice_without_a_start_date(self):
		with patch.object(zatca, "phase2_enabled", return_value=True), patch.object(
			zatca, "_start_date", return_value=None
		):
			self.assertFalse(zatca.handled_by_zatca(_invoice(custom_imported_from_xero=1)))

	def test_manual_push_refused_until_accepted(self):
		with patch.object(zatca, "handled_by_zatca", return_value=True):
			with patch.object(zatca, "is_accepted", return_value=False):
				self.assertRaises(frappe.ValidationError, zatca.check_can_push, _invoice())
			with patch.object(zatca, "is_accepted", return_value=True):
				zatca.check_can_push(_invoice())

	def test_phase2_off_without_ksa_compliance(self):
		with patch.object(zatca.frappe, "get_installed_apps", return_value=["frappe", "erpnext"]):
			self.assertFalse(zatca.phase2_enabled("Test Co"))


class TestPushWaitsForZatca(FrappeTestCase):
	def setUp(self):
		settings = frappe._dict(enable=1, disable_push_to_xero=0)
		for target, kwargs in (("get_cached_doc", {"return_value": settings}), ("msgprint", {})):
			patcher = patch.object(si_events.frappe, target, **kwargs)
			patcher.start()
			self.addCleanup(patcher.stop)

	def test_submit_does_not_push_while_zatca_decides(self):
		with patch.object(zatca, "handled_by_zatca", return_value=True), patch(CREATE_PATH) as create:
			si_events.on_submit(_doc())
		create.assert_not_called()

	def test_submit_pushes_when_zatca_is_off(self):
		with patch.object(zatca, "handled_by_zatca", return_value=False), patch(CREATE_PATH) as create:
			si_events.on_submit(_doc())
		create.assert_called_once()

	def test_reference_carries_zatca_uuid(self):
		with patch.object(zatca, "zatca_uuid", return_value="uuid-1"):
			self.assertEqual(zatca.zatca_reference("INV-1"), "INV-1 | ZATCA uuid-1")
		with patch.object(zatca, "zatca_uuid", return_value=None):
			self.assertEqual(zatca.zatca_reference("INV-1", "CN-1 (return)"), "CN-1 (return)")


class TestImportedInvoicesSkipZatca(FrappeTestCase):
	def setUp(self):
		# Stand-in for ksa_compliance.standard_doctypes.sales_invoice
		self.ksa = types.ModuleType("ksa_compliance.standard_doctypes.sales_invoice")
		self.ksa.IGNORED_INVOICES = set()
		self.ksa.ignore_additional_fields_for_invoice = self.ksa.IGNORED_INVOICES.add
		parent = types.ModuleType("ksa_compliance.standard_doctypes")
		parent.sales_invoice = self.ksa
		patcher = patch.dict(
			sys.modules,
			{
				"ksa_compliance": types.ModuleType("ksa_compliance"),
				"ksa_compliance.standard_doctypes": parent,
				"ksa_compliance.standard_doctypes.sales_invoice": self.ksa,
			},
		)
		patcher.start()
		self.addCleanup(patcher.stop)
		patcher = patch.object(zatca, "is_installed", return_value=True)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_imported_invoice_is_ignored_until_commit(self):
		after_commit, after_rollback = MagicMock(), MagicMock()
		with patch.object(zatca.frappe.db, "after_commit", after_commit), patch.object(
			zatca.frappe.db, "after_rollback", after_rollback
		):
			zatca.skip_zatca_for_imported(frappe._dict(name="SINV-IMP-1", custom_imported_from_xero=1))
		self.assertIn("SINV-IMP-1", self.ksa.IGNORED_INVOICES)
		forget = after_commit.add.call_args[0][0]
		forget()
		self.assertNotIn("SINV-IMP-1", self.ksa.IGNORED_INVOICES)
		after_rollback.add.assert_called_once()

	def test_new_invoice_is_not_ignored(self):
		zatca.skip_zatca_for_imported(frappe._dict(name="SINV-NEW-1", custom_imported_from_xero=0))
		self.assertEqual(self.ksa.IGNORED_INVOICES, set())

	def test_before_submit_ignores_imported_invoice_from_import(self):
		frappe.flags.in_xero_import = True
		try:
			with patch.object(zatca.frappe.db, "after_commit", MagicMock()), patch.object(
				zatca.frappe.db, "after_rollback", MagicMock()
			):
				si_events.before_submit(frappe._dict(name="SINV-IMP-2", custom_imported_from_xero=1))
		finally:
			frappe.flags.in_xero_import = False
		self.assertIn("SINV-IMP-2", self.ksa.IGNORED_INVOICES)


class TestZatcaResult(FrappeTestCase):
	def test_accepted_invoice_is_queued_for_xero(self):
		siaf = frappe._dict(invoice_doctype="Sales Invoice", sales_invoice="INV-1", integration_status="Accepted")
		with patch.object(zatca.frappe, "enqueue") as enqueue:
			zatca.on_zatca_result(siaf)
		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["invoice"], "INV-1")
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])

	def test_rejected_invoice_is_not_sent(self):
		siaf = frappe._dict(
			name="SIAF-1", invoice_doctype="Sales Invoice", sales_invoice="INV-1", integration_status="Rejected"
		)
		invoice = MagicMock()
		with patch.object(zatca.frappe, "enqueue") as enqueue, patch.object(
			zatca.frappe, "get_doc", return_value=invoice
		):
			zatca.on_zatca_result(siaf)
		enqueue.assert_not_called()
		invoice.add_comment.assert_called_once()

	def test_payment_entry_results_are_ignored(self):
		siaf = frappe._dict(invoice_doctype="Payment Entry", sales_invoice="PE-1", integration_status="Accepted")
		with patch.object(zatca.frappe, "enqueue") as enqueue:
			zatca.on_zatca_result(siaf)
		enqueue.assert_not_called()


class TestPushClearedInvoice(FrappeTestCase):
	def setUp(self):
		self.doc = MagicMock()
		self.doc.docstatus = 1
		self.data = {"custom_xero_invoice_number": None, "custom_zatca_pdf_in_xero": 0, "is_return": 0}
		self.doc.get.side_effect = lambda key, default=None: self.data.get(key, default)
		self.doc.name = "INV-1"
		for target, obj, kwargs in (
			("get_doc", zatca.frappe, {"return_value": self.doc}),
			("commit", zatca.frappe.db, {}),
			("rollback", zatca.frappe.db, {}),
			("log_error", zatca.frappe, {}),
			("is_accepted", zatca, {"return_value": True}),
			("_push_waiting_payments", zatca, {}),
			("should_push", si_events, {"return_value": True}),
		):
			patcher = patch.object(obj, target, **kwargs)
			setattr(self, target, patcher.start())
			self.addCleanup(patcher.stop)

	def _pushed(self, doc):
		self.data["custom_xero_invoice_number"] = "xero-1"

	def test_push_then_attach(self):
		with patch.object(si_events, "push_to_xero", side_effect=self._pushed) as push, patch.object(
			zatca, "attach_zatca_documents"
		) as attach:
			zatca.push_cleared_invoice("INV-1")
		push.assert_called_once_with(self.doc)
		attach.assert_called_once_with(self.doc)
		self.doc.db_set.assert_called_once_with("custom_zatca_pdf_in_xero", 1, update_modified=False)
		self.rollback.assert_not_called()

	def test_failed_attachment_keeps_the_xero_id(self):
		calls = []
		self.commit.side_effect = lambda: calls.append("commit")
		self.rollback.side_effect = lambda: calls.append("rollback")
		with patch.object(si_events, "push_to_xero", side_effect=self._pushed), patch.object(
			zatca, "attach_zatca_documents", side_effect=frappe.ValidationError("no scope")
		):
			zatca.push_cleared_invoice("INV-1")
		# The push was committed before the attachment failed and was rolled back
		self.assertEqual(calls[0], "commit")
		self.assertEqual(calls[-1], "rollback")
		self.doc.db_set.assert_not_called()
		self.log_error.assert_called_once()

	def test_failed_push_stops(self):
		with patch.object(si_events, "push_to_xero", side_effect=frappe.ValidationError("Xero down")), patch.object(
			zatca, "attach_zatca_documents"
		) as attach:
			zatca.push_cleared_invoice("INV-1")
		attach.assert_not_called()
		self.rollback.assert_called_once()

	def test_already_in_xero_only_attaches(self):
		self.data["custom_xero_invoice_number"] = "xero-1"
		with patch.object(si_events, "push_to_xero") as push, patch.object(zatca, "attach_zatca_documents") as attach:
			zatca.push_cleared_invoice("INV-1")
		push.assert_not_called()
		attach.assert_called_once()

	def test_imported_invoice_only_gets_the_attachments(self):
		self.data.update(custom_imported_from_xero=1, custom_xero_invoice_number="xero-1")
		self.should_push.return_value = False
		with patch.object(si_events, "push_to_xero") as push, patch.object(zatca, "attach_zatca_documents") as attach:
			zatca.push_cleared_invoice("INV-1")
		push.assert_not_called()
		attach.assert_called_once_with(self.doc)

	def test_imported_reversal_without_xero_id_is_left_alone(self):
		self.data.update(custom_imported_from_xero=1, custom_xero_invoice_number=None)
		with patch.object(si_events, "push_to_xero") as push, patch.object(zatca, "attach_zatca_documents") as attach:
			zatca.push_cleared_invoice("INV-1")
		push.assert_not_called()
		attach.assert_not_called()

	def test_not_accepted_is_not_pushed(self):
		self.is_accepted.return_value = False
		with patch.object(si_events, "push_to_xero") as push:
			zatca.push_cleared_invoice("INV-1")
		push.assert_not_called()


class TestAttachments(FrappeTestCase):
	def setUp(self):
		self.client = MagicMock()
		for target, obj, kwargs in (
			("get_xero_client", zatca, {"return_value": self.client}),
			("invoice_pdf", zatca, {"return_value": b"%PDF"}),
		):
			patcher = patch.object(obj, target, **kwargs)
			patcher.start()
			self.addCleanup(patcher.stop)

	def _attach(self, doc, scope):
		settings = frappe._dict(scope=scope)
		with patch.object(zatca.frappe, "get_cached_doc", return_value=settings):
			zatca.attach_zatca_documents(doc)

	def test_invoice_gets_pdf_only(self):
		doc = frappe._dict(name="ACC-SINV-2026-00001", custom_xero_invoice_number="xid", is_return=0)
		self._attach(doc, "openid accounting.attachments offline_access")
		calls = self.client.upload_attachment.call_args_list
		self.assertEqual(calls[0].args, ("/Invoices/xid/Attachments/ACC-SINV-2026-00001.pdf", b"%PDF", "application/pdf"))
		# Xero refuses XML attachments ("isn't a supported file type")
		self.assertEqual(len(calls), 1)

	def test_credit_note_uses_credit_note_endpoint(self):
		doc = frappe._dict(name="CN-1", custom_xero_invoice_number="cid", is_return=1)
		self._attach(doc, "accounting.attachments")
		self.assertTrue(self.client.upload_attachment.call_args.args[0].startswith("/CreditNotes/cid/Attachments/"))

	def test_missing_scope_is_reported(self):
		doc = frappe._dict(name="INV-1", custom_xero_invoice_number="xid", is_return=0)
		self.assertRaises(frappe.ValidationError, self._attach, doc, "openid accounting.invoices")
		self.client.upload_attachment.assert_not_called()


class TestUploadAttachment(FrappeTestCase):
	def _client(self):
		from xero_erpnext_integration.xero_erpnext_integration.apis.base import XeroAPIClient

		client = XeroAPIClient.__new__(XeroAPIClient)
		client.base_url = "https://api.xero.com/api.xro/2.0"
		client.headers = {"Authorization": "Bearer old", "Content-Type": "application/json"}
		client._ensure_valid_token = MagicMock()
		client._log_request = MagicMock()
		client._log_response = MagicMock()
		return client

	@staticmethod
	def _response(status, body=None):
		response = MagicMock(status_code=status, text="")
		response.json.return_value = body or {}
		return response

	def test_retries_once_after_token_refresh(self):
		client = self._client()

		def refresh():
			client.headers["Authorization"] = "Bearer new"
			return True

		client.refresh_access_token = MagicMock(side_effect=refresh)
		responses = [self._response(401), self._response(200, {"Attachments": [{}]})]
		with patch("requests.put", side_effect=responses) as put:
			result = client.upload_attachment("/Invoices/x/Attachments/a.pdf", b"%PDF", "application/pdf")
		self.assertEqual(result, {"Attachments": [{}]})
		self.assertEqual(put.call_count, 2)
		second = put.call_args_list[1]
		self.assertEqual(second.kwargs["headers"]["Authorization"], "Bearer new")
		self.assertEqual(second.kwargs["headers"]["Content-Type"], "application/pdf")
		self.assertEqual(second.kwargs["params"], {"IncludeOnline": "true"})
		self.assertEqual(second.kwargs["data"], b"%PDF")

	def test_error_is_raised(self):
		client = self._client()
		client.refresh_access_token = MagicMock(return_value=False)
		with patch("requests.put", return_value=self._response(400)):
			self.assertRaises(
				frappe.ValidationError, client.upload_attachment, "/Invoices/x/Attachments/a.pdf", b"x", "application/pdf"
			)


class TestZatcaWithImport(XeroImportTestCase):
	def setUp(self):
		super().setUp()
		patcher = patch.object(zatca, "phase2_enabled", return_value=True)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_zero_rated_invoice_gets_a_zero_tax_row(self):
		xero_invoice = make_xero_invoice([_line("Export", 1, 500, tax_type="NONE", tax_rate=0)])
		result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(len(doc.taxes), 1)
		self.assertEqual(doc.taxes[0].account_head, TAX_ACCOUNT)
		self.assertEqual(flt(doc.taxes[0].tax_amount), 0)
		self.assertAlmostEqual(flt(doc.grand_total), 500, places=2)

	def test_voided_imported_invoice_is_reversed_with_credit_note(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 1000)])
		result = self.sync(xero_invoice)
		name = result["sales_invoice"]

		voided = dict(xero_invoice, Status="VOIDED")
		voided_invoice_sync.process_voided_invoice(voided)
		voided_invoice_sync.process_voided_invoice(voided)  # runs every 30 minutes: only one credit note

		self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 1)
		returns = frappe.get_all(
			"Sales Invoice",
			filters={"return_against": name, "docstatus": 1},
			fields=["name", "grand_total", "custom_imported_from_xero", "custom_xero_invoice_number"],
		)
		self.assertEqual(len(returns), 1)
		self.assertAlmostEqual(flt(returns[0].grand_total), -xero_invoice["Total"], places=2)
		self.assertEqual(returns[0].custom_imported_from_xero, 1)
		self.assertFalse(returns[0].custom_xero_invoice_number)
		self.assertAlmostEqual(flt(frappe.db.get_value("Sales Invoice", name, "outstanding_amount")), 0, places=2)

	def test_voided_invoice_issued_here_is_left_for_a_credit_note(self):
		xero_invoice = make_xero_invoice([_line("Consulting", 1, 1000)])
		name = self.sync(xero_invoice)["sales_invoice"]
		# Pretend it was issued in ERPNext (and so cleared by ZATCA)
		frappe.db.set_value("Sales Invoice", name, "custom_imported_from_xero", 0)

		voided = dict(xero_invoice, Status="VOIDED")
		with patch.object(voided_invoice_sync.frappe, "log_error") as log_error:
			voided_invoice_sync.process_voided_invoice(voided)
			voided_invoice_sync.process_voided_invoice(voided)

		self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 1)
		self.assertFalse(frappe.db.exists("Sales Invoice", {"return_against": name}))
		log_error.assert_called_once()
		comments = frappe.get_all(
			"Comment", filters={"reference_name": name, "content": ["like", "%Issue a credit note%"]}
		)
		self.assertEqual(len(comments), 1)


class TestStartDate(FrappeTestCase):
	def test_empty_setting_is_no_date(self):
		# get_single_value would give year 1 here, and every old invoice would go to ZATCA
		settings = frappe.get_single("Xero Settings")
		settings.zatca_from_date = None
		settings.flags.ignore_mandatory = True
		settings.save()
		self.assertIsNone(zatca._start_date())


class TestXeroInvoicesToZatca(XeroImportTestCase):
	"""Xero -> ERPNext -> ZATCA: what happens up to the submit"""

	def setUp(self):
		super().setUp()
		patcher = patch.object(zatca, "phase2_enabled", return_value=True)
		patcher.start()
		self.addCleanup(patcher.stop)
		patcher = patch.object(zatca, "_start_date", return_value="2026-11-01")
		patcher.start()
		self.addCleanup(patcher.stop)
		self.hold = patch.object(zatca, "_customer_problem", return_value=None)
		self.customer_problem = self.hold.start()
		self.addCleanup(self.hold.stop)
		patcher = patch.object(zatca, "_zatca_category", return_value="Standard rate")
		patcher.start()
		self.addCleanup(patcher.stop)
		category = f"_Xero ZATCA {frappe.generate_hash(length=6)}"
		frappe.get_doc({"doctype": "Tax Category", "title": category}).insert(ignore_permissions=True)
		self.template = frappe.get_doc(
			{
				"doctype": "Sales Taxes and Charges Template",
				"title": f"_Xero ZATCA {frappe.generate_hash(length=6)}",
				"company": COMPANY,
				"tax_category": category,
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": TAX_ACCOUNT,
						"description": "VAT",
						"rate": TAX_RATE,
						"cost_center": COST_CENTER,
					}
				],
			}
		).insert(ignore_permissions=True)
		frappe.db.set_value(
			"Sales Taxes and Charges Template",
			{"company": COMPANY, "name": ["!=", self.template.name]},
			"disabled",
			1,
		)

	def _doc(self, result):
		return frappe.get_doc("Sales Invoice", result["sales_invoice"])

	def test_new_invoice_has_template_rate_and_xero_number_digits(self):
		number = str(random.randint(10**7, 10**8 - 1))
		xero_invoice = make_xero_invoice([_line("A", 1, 1000), _line("B", 2, 50)], invoice_number=f"INV-{number}")
		result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "created", result)
		doc = self._doc(result)
		# Like Danann's earlier e-invoicing tool: INV-0035 -> 35
		self.assertEqual(doc.name, number)
		self.assertEqual(doc.custom_xero_invoice_no, f"INV-{number}")
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.taxes_and_charges, self.template.name)
		self.assertEqual([item.item_name for item in doc.items], ["A", "B"])
		self.assertEqual([(t.charge_type, flt(t.rate)) for t in doc.taxes], [("On Net Total", TAX_RATE)])
		self.assertAlmostEqual(flt(doc.grand_total), xero_invoice["Total"], places=2)

	def test_invoice_before_the_start_date_is_imported_as_before(self):
		result = self.sync(make_xero_invoice([_line("A", 1, 1000)], date="2026-10-31T00:00:00"))
		self.assertEqual(result["status"], "created", result)
		self.assertEqual(self._doc(result).taxes[0].charge_type, "Actual")

	def test_mixed_tax_rates_are_held(self):
		lines = [_line("A", 1, 1000), _line("B", 1, 100, tax_type="NONE", tax_rate=0)]
		result = self.sync(make_xero_invoice(lines))
		self.assertEqual(result["status"], "draft", result)
		doc = self._doc(result)
		self.assertEqual(doc.docstatus, 0)
		self.assertIn("VAT", doc.custom_zatca_hold_reason)

	def test_held_invoice_goes_out_once_fixed(self):
		self.customer_problem.return_value = "Customer has no VAT number"
		xero_invoice = make_xero_invoice([_line("A", 1, 1000)])
		result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "draft", result)
		self.assertEqual(self._doc(result).custom_zatca_hold_reason, "Customer has no VAT number")

		self.customer_problem.return_value = None
		self.responses[f"/Invoices/{xero_invoice['InvoiceID']}"] = {"Invoices": [xero_invoice]}
		with patch.object(frappe.db, "commit"), patch.object(frappe.db, "rollback"):
			invoice_import.retry_held_invoices(self.client)
		doc = self._doc(result)
		self.assertEqual(doc.docstatus, 1)
		self.assertFalse(doc.custom_zatca_hold_reason)

	def test_held_invoice_cannot_be_submitted_by_hand(self):
		self.customer_problem.return_value = "Customer has no VAT number"
		doc = self._doc(self.sync(make_xero_invoice([_line("A", 1, 1000)])))
		self.assertRaisesRegex(frappe.ValidationError, "no VAT number", doc.submit)

	def test_failed_submit_keeps_a_draft_with_the_reason(self):
		xero_invoice = make_xero_invoice([_line("A", 1, 1000)])
		with patch.object(invoice_import, "_submit_from_xero", side_effect=frappe.ValidationError("signing failed")):
			result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "draft", result)
		self.assertEqual(self._doc(result).custom_zatca_hold_reason, "signing failed")

	def test_invoice_dated_in_the_future_is_held(self):
		date = frappe.utils.add_days(frappe.utils.nowdate(), 3)
		xero_invoice = make_xero_invoice([_line("A", 1, 1000)], date=f"{date}T00:00:00")
		result = self.sync(xero_invoice)
		self.assertEqual(result["status"], "draft", result)
		self.assertIn("future", self._doc(result).custom_zatca_hold_reason)


class TestCustomerProblem(FrappeTestCase):
	def _problem(self, customer=None, address=None):
		customer = frappe._dict(
			{"name": "C", "customer_type": "Company", "custom_vat_registration_number": "311111111100003"}, **customer or {}
		)
		address = frappe._dict(
			{
				"name": "A",
				"country": "Saudi Arabia",
				"address_line1": "Test Street",
				"custom_building_number": "1234",
				"custom_area": "Test District",
				"city": "Riyadh",
				"pincode": "12345",
			},
			**address or {},
		)
		docs = {"Customer": customer, "Address": address}
		with patch.object(zatca.frappe, "get_doc", side_effect=lambda doctype, name: docs[doctype]):
			return zatca._customer_problem(frappe._dict(customer="C", customer_address="A"))

	def test_complete_customer(self):
		self.assertIsNone(self._problem())

	def test_problems(self):
		self.assertIn("no VAT number", self._problem({"custom_vat_registration_number": ""}))
		self.assertIn("not valid", self._problem({"custom_vat_registration_number": "123"}))
		self.assertIn("postal code", self._problem(address={"pincode": ""}))
		self.assertIn("building number", self._problem(address={"custom_building_number": "12"}))

	def test_individual_needs_no_vat_number(self):
		self.assertIsNone(self._problem({"custom_vat_registration_number": "", "customer_type": "Individual"}))
