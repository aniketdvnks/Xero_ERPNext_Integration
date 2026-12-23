# Copyright (c) 2026, nasirucode and contributors
# For license information, please see license.txt

"""The bilingual ZATCA invoice PDF attached in Xero. Database lookups are mocked."""

from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from xero_erpnext_integration.xero_erpnext_integration.apis import zatca_print

MODULE = "xero_erpnext_integration.xero_erpnext_integration.apis.zatca_print"


def _row(**values):
	data = {
		"name": "row-1",
		"idx": 1,
		"item_code": "Xero Service Item",
		"item_name": "Freight Surcharge",
		"qty": 8,
		"uom": "PC",
		"rate": 13250,
		"price_list_rate": 13250,
		"net_amount": 106000,
		"tax_rate": 15,
		"tax_amount": 15900,
		"item_tax_template": None,
	}
	data.update(values)
	return frappe._dict(data)


def _invoice(**values):
	data = {
		"doctype": "Sales Invoice",
		"name": "INV-0027",
		"company": "Test Co",
		"customer": "Data Services",
		"customer_name": "Data Services",
		"posting_date": "2026-12-04",
		"due_date": "2027-02-01",
		"currency": "SAR",
		"conversion_rate": 1,
		"po_no": "KSA65765137",
		"is_return": 0,
		"is_debit_note": 0,
		"return_against": None,
		"tax_category": None,
		"total": 106000,
		"discount_amount": 0,
		"net_total": 106000,
		"total_taxes_and_charges": 15900,
		"grand_total": 121900,
		"items": [_row()],
	}
	data.update(values)
	return frappe._dict(data)


class TestZatcaPrint(FrappeTestCase):
	def test_titles(self):
		self.assertEqual(zatca_print.TITLES[(False, zatca_print._kind(_invoice()))][0], "Tax Invoice")
		self.assertEqual(
			zatca_print.TITLES[(False, zatca_print._kind(_invoice(is_return=1)))][0], "Tax Credit Note"
		)
		self.assertEqual(
			zatca_print.TITLES[(True, zatca_print._kind(_invoice(is_debit_note=1)))][1], "إشعار مدين مبسط"
		)

	def test_simplified_comes_from_zatca_transaction_code(self):
		self.assertTrue(zatca_print._is_simplified({"invoice_type_transaction": "0200000"}))
		self.assertFalse(zatca_print._is_simplified({"invoice_type_transaction": "0100000"}))
		self.assertFalse(zatca_print._is_simplified(None))

	def test_terms_are_days_to_due_date(self):
		self.assertEqual(zatca_print._terms(_invoice()), "59 NET")
		self.assertEqual(zatca_print._terms(_invoice(due_date="2026-12-04")), "")

	def test_credit_note_lists_credited_invoices(self):
		doc = _invoice(
			is_return=1,
			return_against="INV-0020",
			custom_return_against_additional_references=[frappe._dict(sales_invoice="INV-0021")],
		)
		self.assertEqual(zatca_print._credited_invoices(doc), ["INV-0020", "INV-0021"])
		self.assertEqual(zatca_print._credited_invoices(_invoice()), [])

	def test_vat_groups(self):
		self.assertEqual(zatca_print._group(None, 15), "standard")
		self.assertEqual(zatca_print._group("Zero rated goods || Export of goods", 0), "zero")
		self.assertEqual(
			zatca_print._group("Exempt from Tax || Qualified Supply of Goods in Duty Free area", 0), "exempt"
		)
		self.assertEqual(
			zatca_print._group("Services outside scope of tax / Not subject to VAT || {manual entry}", 0),
			"outside",
		)
		self.assertEqual(zatca_print._group(None, 0), "zero")

	def test_lines_and_summaries(self):
		doc = _invoice(
			items=[
				_row(),
				_row(
					name="row-2",
					idx=2,
					item_name="Export",
					rate=500,
					price_list_rate=600,
					qty=2,
					net_amount=1000,
					tax_rate=0,
					tax_amount=0,
				),
			],
			total=107200,
			net_total=107000,
			grand_total=122900,
		)
		with (
			patch(f"{MODULE}._item_taxes", return_value={}),
			patch(f"{MODULE}._category_of", return_value=None),
		):
			lines = zatca_print._lines(doc, lambda v: f"{abs(v):.2f}")
		self.assertEqual(lines[0].description, "Freight Surcharge")
		self.assertEqual(lines[0].qty, "8.00000")
		self.assertEqual(lines[0].total, "121900.00")
		self.assertEqual(lines[1].discount, "200.00")
		self.assertEqual(lines[1].group, "zero")

		summary = zatca_print._vat_summary(lines, lambda v: f"{abs(v):.2f}")
		self.assertEqual(summary[0].label, "Standard Rated Supplies/Services @ 15%")
		self.assertEqual((summary[0].taxable, summary[0].tax), ("106000.00", "15900.00"))
		self.assertEqual((summary[1].taxable, summary[1].tax), ("1000.00", "0.00"))

	def test_credit_note_amounts_print_positive(self):
		doc = _invoice(is_return=1, items=[_row(qty=-8, net_amount=-106000, tax_amount=-15900)])
		with (
			patch(f"{MODULE}._item_taxes", return_value={}),
			patch(f"{MODULE}._category_of", return_value=None),
		):
			line = zatca_print._lines(doc, lambda v: f"{abs(v):.2f}")[0]
		self.assertEqual(
			(line.qty, line.taxable, line.tax, line.total), ("8.00000", "106000.00", "15900.00", "121900.00")
		)

	def test_line_tax_falls_back_to_item_wise_details(self):
		doc = _invoice(items=[_row(tax_rate=0, tax_amount=0)])
		taxes = {"row-1": {"rate": 15, "amount": 15900}}
		with (
			patch(f"{MODULE}._item_taxes", return_value=taxes),
			patch(f"{MODULE}._category_of", return_value=None),
		):
			line = zatca_print._lines(doc, lambda v: f"{abs(v):.2f}")[0]
		self.assertEqual((line.tax_rate, line.tax, line.group), ("15.00", "15900.00", "standard"))

	def test_arabic_zatca_seller_name_is_not_printed_as_english(self):
		zatca = frappe._dict(
			seller_name="شركة دانان", company_address=None, vat_registration_number="3", other_ids=[]
		)
		with patch(f"{MODULE}._address", return_value=None):
			seller = zatca_print._seller(_invoice(company="Danann"), zatca, frappe._dict())
		self.assertEqual((seller.name, seller.name_ar), ("Danann", "شركة دانان"))

		zatca.seller_name = "DANANN AIR"
		with patch(f"{MODULE}._address", return_value=None):
			seller = zatca_print._seller(_invoice(), zatca, frappe._dict(seller_name_arabic="دانان"))
		self.assertEqual((seller.name, seller.name_ar), ("DANANN AIR", "دانان"))

	def test_seller_crn(self):
		zatca = frappe._dict(
			other_ids=[
				frappe._dict(type_code="MOM", value="1"),
				frappe._dict(type_code="CRN", value=" 4030576612 "),
			]
		)
		self.assertEqual(zatca_print._seller_crn(zatca), "4030576612")
		self.assertEqual(zatca_print._seller_crn(None), "")

	def test_print_format_choice(self):
		existing = {zatca_print.PRINT_FORMAT, zatca_print.KSA_PRINT_FORMAT, "My Format"}
		exists = lambda doctype, name: name in existing  # noqa: E731
		with (
			patch("frappe.get_cached_doc", return_value=frappe._dict(zatca_print_format="My Format")),
			patch("frappe.db.exists", side_effect=exists),
		):
			self.assertEqual(zatca_print.invoice_print_format(), "My Format")
		with (
			patch("frappe.get_cached_doc", return_value=frappe._dict()),
			patch("frappe.db.exists", side_effect=exists),
		):
			self.assertEqual(zatca_print.invoice_print_format(), zatca_print.PRINT_FORMAT)
		existing.discard(zatca_print.PRINT_FORMAT)
		with (
			patch("frappe.get_cached_doc", return_value=frappe._dict()),
			patch("frappe.db.exists", side_effect=exists),
		):
			self.assertEqual(zatca_print.invoice_print_format(), zatca_print.KSA_PRINT_FORMAT)

	def test_print_format_is_installed(self):
		self.assertTrue(frappe.db.exists("Print Format", zatca_print.PRINT_FORMAT))

	def test_number_is_xero_digits_and_reference_the_zatca_number(self):
		early = _invoice(
			name="ACC-SINV-2026-00020", custom_xero_invoice_no="INV-0032", custom_imported_from_xero=1
		)
		self.assertEqual(zatca_print._number(early), "32")
		self.assertEqual(zatca_print._reference(early), "ACC-SINV-2026-00020")

		new = _invoice(name="35", custom_xero_invoice_no="INV-0035", custom_imported_from_xero=1)
		self.assertEqual((zatca_print._number(new), zatca_print._reference(new)), ("35", ""))

		made_in_erpnext = _invoice(name="ACC-SINV-2026-00030", custom_xero_invoice_no=None)
		self.assertEqual(
			(zatca_print._number(made_in_erpnext), zatca_print._reference(made_in_erpnext)),
			("ACC-SINV-2026-00030", ""),
		)

		credit = _invoice(
			name="CN-0001",
			is_return=1,
			return_against="35",
			custom_xero_invoice_no="CN-0001",
			custom_imported_from_xero=1,
		)
		self.assertEqual((zatca_print._number(credit), zatca_print._reference(credit)), ("CN-0001", "35"))
