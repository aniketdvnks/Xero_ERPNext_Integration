# Copyright (c) 2025, nasirucode and Contributors
# See license.txt

"""Credit notes both ways, Xero drafts, bank account sync and the workflow clean-up patch."""

from unittest.mock import patch

import frappe
from frappe.utils import flt

from xero_erpnext_integration.xero_erpnext_integration.apis import invoice_import, master_sync
from xero_erpnext_integration.xero_erpnext_integration.tests.test_invoice_import import (
	XeroImportTestCase,
	_line,
	_uid,
	make_xero_invoice,
)

APIS = "xero_erpnext_integration.xero_erpnext_integration.apis"


def no_tax_line(description, qty, unit, item_code=None):
	return _line(description, qty, unit, item_code=item_code, tax_type="NONE", tax_rate=0)


def make_credit_note(lines, contact, status="AUTHORISED", allocated_to=None, total=None):
	invoice = make_xero_invoice(lines, contact_id=contact["ContactID"], contact_name=contact["Name"], status=status)
	credit_note = {
		key: value
		for key, value in invoice.items()
		if key not in ("InvoiceID", "InvoiceNumber", "DueDateString", "AmountPaid", "AmountDue")
	}
	credit_note.update(
		{
			"Type": "ACCRECCREDIT",
			"CreditNoteID": frappe.generate_hash(length=32),
			"CreditNoteNumber": f"CN-{_uid()}",
			"Allocations": [{"Amount": invoice["Total"], "Invoice": {"InvoiceID": allocated_to}}] if allocated_to else [],
		}
	)
	if total is not None:
		credit_note["Total"] = total
	return credit_note


class CreditNoteTestCase(XeroImportTestCase):
	def setUp(self):
		super().setUp()
		for path in (f"{APIS}.credit_note.get_xero_client", f"{APIS}.base.get_xero_client"):
			patcher = patch(path, return_value=self.client)
			patcher.start()
			self.addCleanup(patcher.stop)

	def make_invoice_in_xero(self, amount=100, **kwargs):
		result = self.sync(make_xero_invoice([no_tax_line("Consulting", 1, amount)], **kwargs))
		self.assertEqual(result["status"], "created", result)
		return frappe.get_doc("Sales Invoice", result["sales_invoice"])

	def contact_of(self, invoice):
		return {"ContactID": invoice.custom_contact_id, "Name": frappe.db.get_value("Customer", invoice.customer, "customer_name")}

	def import_credit_note(self, credit_note):
		self.responses[f"/CreditNotes/{credit_note['CreditNoteID']}"] = {"CreditNotes": [credit_note]}
		return invoice_import.sync_credit_note_from_xero(credit_note=credit_note, client=self.client)


class TestPushCreditNote(CreditNoteTestCase):
	def make_return(self, invoice, reduce_original=True):
		from erpnext.accounts.doctype.sales_invoice.sales_invoice import make_sales_return

		credit = make_sales_return(invoice.name)
		credit.update_outstanding_for_self = 0 if reduce_original else 1
		credit.items[0].qty = -1
		credit.items[0].rate = 30
		credit.insert(ignore_permissions=True)
		return credit

	def respond(self, invoice, amount_due=100):
		self.sent = []
		credit_note_id = frappe.generate_hash(length=32)

		def credit_notes(method, endpoint, data, params, headers):
			self.sent.append((method, endpoint, data))
			return {"CreditNotes": [{"CreditNoteID": credit_note_id, "Total": 30, "RemainingCredit": 30}]}

		self.responses["/CreditNotes"] = credit_notes
		self.responses[f"/CreditNotes/{credit_note_id}/Allocations"] = credit_notes
		self.responses[f"/Invoices/{invoice.custom_xero_invoice_number}"] = {
			"Invoices": [{"InvoiceID": invoice.custom_xero_invoice_number, "Status": "AUTHORISED", "AmountDue": amount_due}]
		}
		return credit_note_id

	def test_return_becomes_xero_credit_note_applied_to_the_invoice(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note_id = self.respond(invoice)
		credit = self.make_return(invoice)
		credit.submit()

		(method, endpoint, data), (alloc_method, alloc_endpoint, alloc) = self.sent
		sent = data["CreditNotes"][0]
		self.assertEqual((method, endpoint), ("POST", "/CreditNotes"))
		self.assertEqual(sent["Type"], "ACCRECCREDIT")
		self.assertEqual(sent["CreditNoteNumber"], credit.name)
		self.assertEqual(sent["Contact"]["ContactID"], invoice.custom_contact_id)
		self.assertEqual(sent["LineItems"][0]["Quantity"], "1.0")
		self.assertEqual(flt(sent["LineItems"][0]["UnitAmount"]), 30)
		self.assertEqual((alloc_method, alloc_endpoint), ("PUT", f"/CreditNotes/{credit_note_id}/Allocations"))
		self.assertEqual(alloc["Allocations"][0]["Invoice"]["InvoiceID"], invoice.custom_xero_invoice_number)
		self.assertEqual(flt(alloc["Allocations"][0]["Amount"]), 30)
		self.assertEqual(frappe.db.get_value("Sales Invoice", credit.name, "custom_xero_invoice_number"), credit_note_id)

	def test_allocation_is_capped_at_amount_due(self):
		invoice = self.make_invoice_in_xero(100)
		self.respond(invoice, amount_due=10)
		self.make_return(invoice).submit()
		self.assertEqual(flt(self.sent[1][2]["Allocations"][0]["Amount"]), 10)

	def test_credit_kept_on_itself_is_not_allocated_in_xero(self):
		invoice = self.make_invoice_in_xero(100)
		self.respond(invoice)
		self.make_return(invoice, reduce_original=False).submit()
		self.assertEqual([endpoint for _m, endpoint, _d in self.sent], ["/CreditNotes"])

	def test_return_of_invoice_not_in_xero_is_not_sent(self):
		invoice = self.make_invoice_in_xero(100)
		self.respond(invoice)
		credit = self.make_return(invoice)
		frappe.db.set_value("Sales Invoice", invoice.name, "custom_xero_invoice_number", None)
		credit.submit()
		self.assertEqual(self.sent, [])

	def test_cancel_removes_allocations_and_voids(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note_id = self.respond(invoice)
		credit = self.make_return(invoice)
		credit.submit()
		calls = []

		def credit_note(method, endpoint, data, params, headers):
			calls.append((method, endpoint, data))
			return {"CreditNotes": [{"CreditNoteID": credit_note_id, "Status": "AUTHORISED", "Allocations": [{"AllocationID": "a-1"}]}]}

		self.responses[f"/CreditNotes/{credit_note_id}"] = credit_note
		self.responses[f"/CreditNotes/{credit_note_id}/Allocations/a-1"] = credit_note
		credit.reload()
		credit.cancel()

		self.assertEqual([(m, e) for m, e, _d in calls], [
			("GET", f"/CreditNotes/{credit_note_id}"),
			("DELETE", f"/CreditNotes/{credit_note_id}/Allocations/a-1"),
			("POST", f"/CreditNotes/{credit_note_id}"),
		])
		self.assertEqual(calls[-1][2]["CreditNotes"][0]["Status"], "VOIDED")


class TestImportCreditNote(CreditNoteTestCase):
	def test_credit_note_applied_in_xero_reduces_the_invoice(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note = make_credit_note(
			[no_tax_line("Consulting", 1, 40)], self.contact_of(invoice), allocated_to=invoice.custom_xero_invoice_number
		)

		result = self.import_credit_note(credit_note)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertEqual(doc.docstatus, 1)
		self.assertEqual(doc.is_return, 1)
		self.assertEqual(doc.return_against, invoice.name)
		self.assertEqual(doc.update_outstanding_for_self, 0)
		self.assertEqual(doc.customer, invoice.customer)
		self.assertEqual(doc.custom_xero_invoice_number, credit_note["CreditNoteID"])
		self.assertEqual(doc.custom_xero_invoice_no, credit_note["CreditNoteNumber"])
		self.assertAlmostEqual(flt(doc.grand_total), -40, places=2)
		self.assertAlmostEqual(flt(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount")), 60, places=2)

		again = self.import_credit_note(credit_note)
		self.assertEqual(again["status"], "skipped")
		self.assertEqual(again["sales_invoice"], doc.name)

	def test_credit_note_with_taxes(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note = make_credit_note([_line("Consulting", 1, 50)], self.contact_of(invoice))

		result = self.import_credit_note(credit_note)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertAlmostEqual(flt(doc.total_taxes_and_charges), -5, places=2)
		self.assertAlmostEqual(flt(doc.grand_total), -55, places=2)

	def test_lines_different_from_invoice_make_a_separate_credit_note(self):
		# ERPNext refuses to return more than was invoiced
		invoice = self.make_invoice_in_xero(100)
		credit_note = make_credit_note(
			[no_tax_line("Consulting", 2, 50)],
			self.contact_of(invoice),
			allocated_to=invoice.custom_xero_invoice_number,
		)

		result = self.import_credit_note(credit_note)

		self.assertEqual(result["status"], "created", result)
		doc = frappe.get_doc("Sales Invoice", result["sales_invoice"])
		self.assertFalse(doc.return_against)
		self.assertEqual(doc.docstatus, 1)
		self.assertAlmostEqual(flt(doc.grand_total), -100, places=2)
		comments = frappe.get_all(
			"Comment", filters={"reference_name": doc.name, "comment_type": "Comment"}, pluck="content"
		)
		self.assertTrue(any(invoice.name in c for c in comments), comments)

	def test_voided_in_xero_cancels_the_return(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note = make_credit_note([no_tax_line("Consulting", 1, 40)], self.contact_of(invoice))
		doc_name = self.import_credit_note(credit_note)["sales_invoice"]

		voided = dict(credit_note, Status="VOIDED")
		result = self.import_credit_note(voided)

		self.assertEqual(result["status"], "cancelled", result)
		self.assertEqual(frappe.db.get_value("Sales Invoice", doc_name, "docstatus"), 2)

	def test_drafts_and_switched_off_are_skipped(self):
		invoice = self.make_invoice_in_xero(100)
		draft = make_credit_note([no_tax_line("Consulting", 1, 40)], self.contact_of(invoice), status="DRAFT")
		self.assertEqual(self.import_credit_note(draft)["status"], "skipped")

		self.settings.import_credit_notes = 0
		credit_note = make_credit_note([no_tax_line("Consulting", 1, 40)], self.contact_of(invoice))
		result = self.import_credit_note(credit_note)
		self.assertEqual(result["status"], "skipped")
		self.assertIn("disabled", result["message"])

	def test_scheduler_imports_credit_notes(self):
		invoice = self.make_invoice_in_xero(100)
		credit_note = make_credit_note([no_tax_line("Consulting", 1, 40)], self.contact_of(invoice))
		self.responses["/Invoices"] = {"Invoices": []}
		self.responses["/CreditNotes"] = {"CreditNotes": [credit_note]}
		self.responses[f"/CreditNotes/{credit_note['CreditNoteID']}"] = {"CreditNotes": [credit_note]}

		with patch(f"{APIS}.invoice_import.get_xero_client", return_value=self.client), patch(
			f"{APIS}.master_sync.blocking_setup_issues", return_value=[]
		):
			result = invoice_import.import_invoices_from_xero()

		self.assertEqual(result["summary"].get("credit note created"), 1, result)
		self.assertTrue(frappe.db.exists("Sales Invoice", {"custom_xero_invoice_number": credit_note["CreditNoteID"]}))


class TestXeroDrafts(CreditNoteTestCase):
	def test_draft_deleted_in_xero_is_removed(self):
		self.settings.import_draft_invoices = 1
		xero_invoice = make_xero_invoice([no_tax_line("Consulting", 1, 100)], status="DRAFT")
		name = self.sync(xero_invoice)["sales_invoice"]
		self.assertEqual(frappe.db.get_value("Sales Invoice", name, "docstatus"), 0)

		result = self.sync(dict(xero_invoice, Status="DELETED"))

		self.assertEqual(result["status"], "deleted", result)
		self.assertFalse(frappe.db.exists("Sales Invoice", name))

	def test_draft_cannot_be_submitted_in_erpnext_before_approval(self):
		self.settings.import_draft_invoices = 1
		xero_invoice = make_xero_invoice([no_tax_line("Consulting", 1, 100)], status="DRAFT")
		doc = frappe.get_doc("Sales Invoice", self.sync(xero_invoice)["sales_invoice"])
		self.responses[f"/Invoices/{xero_invoice['InvoiceID']}"] = {"Invoices": [dict(xero_invoice)]}

		with self.assertRaises(frappe.ValidationError):
			doc.submit()


class TestBankAccounts(CreditNoteTestCase):
	def test_payment_accounts_loaded_from_xero(self):
		self.settings.set("payment_account_mapping", [])
		self.settings.save()
		bank_id, clearing_id = frappe.generate_hash(length=32), frappe.generate_hash(length=32)
		self.responses["/Accounts"] = {
			"Accounts": [
				{"AccountID": bank_id, "Name": "Business Bank", "Type": "BANK", "Status": "ACTIVE"},
				{"AccountID": clearing_id, "Code": "610", "Name": "Clearing", "Type": "CURRLIAB", "EnablePaymentsToAccount": True},
				{"AccountID": frappe.generate_hash(length=32), "Code": "200", "Name": "Sales", "Type": "REVENUE"},
				{"AccountID": frappe.generate_hash(length=32), "Name": "Old Bank", "Type": "BANK", "Status": "ARCHIVED"},
			]
		}

		self.assertEqual(master_sync.load_bank_accounts(self.client), {"total": 2, "added": 2})
		self.assertEqual(master_sync.load_bank_accounts(self.client), {"total": 2, "added": 0})

		rows = frappe.get_single("Xero Settings").payment_account_mapping
		self.assertEqual([(r.xero_account_id, r.xero_account_name) for r in rows], [(bank_id, "Business Bank"), (clearing_id, "Clearing")])


class TestSyncedToXeroPatch(CreditNoteTestCase):
	def test_invoices_leave_the_old_state(self):
		from xero_erpnext_integration.patches import move_invoices_out_of_synced_to_xero

		invoice = self.make_invoice_in_xero(100)
		frappe.db.set_value("Sales Invoice", invoice.name, "workflow_state", "Synced to Xero")

		move_invoices_out_of_synced_to_xero.execute()

		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "workflow_state"), "Submitted")
