"""Data for the bilingual (English / Arabic) ZATCA tax invoice print format.

The format itself only lays things out; everything is worked out here so it can be tested.
Company texts that ERPNext has no field for (Arabic name and address, bank account, footer)
come from Xero Settings > ZATCA Invoice PDF.
"""

import base64
import mimetypes

import frappe
from frappe.utils import date_diff, flt, fmt_money, formatdate

PRINT_FORMAT = "ZATCA Tax Invoice (English Arabic)"
KSA_PRINT_FORMAT = "ZATCA Phase 2 Print Format"

# ZATCA category of a line -> row of the VAT summary
VAT_GROUPS = (
	("standard", "Standard Rated Supplies/Services", "سلع/خدمات خاضعة للنسبة الأساسية"),
	("zero", "Zero Rated Supplies/Services", "سلع/خدمات خاضعة للنسبة الصفرية"),
	("exempt", "Exempt Supplies/Services", "سلع/خدمات معفاة"),
	("outside", "Out of Scope Supplies/Services", "سلع/خدمات خارج نطاق الضريبة"),
)

TITLES = {
	# (simplified, kind) -> (English, Arabic)
	(False, "invoice"): ("Tax Invoice", "فاتورة ضريبية"),
	(False, "credit"): ("Tax Credit Note", "إشعار دائن ضريبي"),
	(False, "debit"): ("Tax Debit Note", "إشعار مدين ضريبي"),
	(True, "invoice"): ("Simplified Tax Invoice", "فاتورة ضريبية مبسطة"),
	(True, "credit"): ("Simplified Credit Note", "إشعار دائن مبسط"),
	(True, "debit"): ("Simplified Debit Note", "إشعار مدين مبسط"),
}


def invoice_print_format():
	"""The format used for the PDF attached in Xero: the one chosen in Xero Settings, else ours, else ksa's"""
	chosen = frappe.get_cached_doc("Xero Settings").get("zatca_print_format")
	for name in (chosen, PRINT_FORMAT, KSA_PRINT_FORMAT):
		if name and frappe.db.exists("Print Format", name):
			return name
	return None


def zatca_invoice_details(doc):
	"""Everything the bilingual format prints, for a Sales Invoice"""
	settings = frappe.get_cached_doc("Xero Settings")
	zatca = _zatca_settings(doc.company)
	siaf = _latest_siaf(doc.name)
	money = lambda value: fmt_money(abs(flt(value)), precision=2)  # noqa: E731
	date = lambda value: formatdate(value, "dd-MM-yyyy") if value else ""  # noqa: E731

	title, title_ar = TITLES[(_is_simplified(siaf), _kind(doc))]
	lines = _lines(doc, money)

	return frappe._dict(
		title=title,
		title_ar=title_ar,
		qr=siaf.get("qr_image_src") if siaf else None,
		logo=_logo(doc.company),
		number=_number(doc),
		date=date(doc.posting_date),
		supply_date=date(doc.posting_date),
		currency=doc.currency,
		seller=_seller(doc, zatca, settings),
		customer=_customer(doc, siaf),
		ship_to=_address(doc.get("shipping_address_name")),
		reference=_reference(doc),
		exchange_rate=flt(doc.conversion_rate) or 1,
		po_no=doc.get("po_no") or "",
		terms=_terms(doc),
		due_date=date(doc.get("due_date")),
		job_no=doc.get("project") or "",
		lines=lines,
		summary=_summary(doc, money),
		vat_summary=_vat_summary(lines, money),
		bank=_bank(doc, settings),
		notes=doc.get("terms") or "",
		footer=settings.get("invoice_footer") or "",
	)


def _logo(company):
	"""The company logo as a data URI, so the PDF never depends on fetching it over the network"""
	url = frappe.db.get_value("Company", company, "company_logo")
	if not url:
		return None
	if url.startswith("data:"):
		return url
	try:
		file = frappe.get_doc("File", {"file_url": url})
		content = file.get_content()
	except Exception:
		return None
	if isinstance(content, str):
		content = content.encode()
	mime = mimetypes.guess_type(url)[0] or "image/png"
	return f"data:{mime};base64,{base64.b64encode(content).decode()}"


def _zatca_settings(company):
	name = frappe.db.exists("ZATCA Business Settings", {"company": company, "enable_zatca_integration": 1})
	return frappe.get_cached_doc("ZATCA Business Settings", name) if name else None


def _latest_siaf(invoice_name):
	if not frappe.db.exists("DocType", "Sales Invoice Additional Fields"):
		return None
	name = frappe.db.get_value(
		"Sales Invoice Additional Fields", {"sales_invoice": invoice_name, "is_latest": 1}, "name"
	) or frappe.db.get_value(
		"Sales Invoice Additional Fields", {"sales_invoice": invoice_name}, "name", order_by="creation desc"
	)
	if not name:
		return None
	siaf = frappe.get_doc("Sales Invoice Additional Fields", name)
	# qr_image_src is worked out from qr_code, it is not stored
	return frappe._dict(
		qr_image_src=siaf.qr_image_src,
		invoice_type_transaction=siaf.invoice_type_transaction,
		buyer_vat_registration_number=siaf.buyer_vat_registration_number,
	)


def _is_simplified(siaf):
	return bool(siaf and (siaf.get("invoice_type_transaction") or "")[:2] == "02")


def _kind(doc):
	if doc.get("is_return"):
		return "credit"
	if doc.get("is_debit_note"):
		return "debit"
	return "invoice"


def _seller(doc, zatca, settings):
	address = _address(zatca.company_address if zatca else None) or _company_address(doc)
	zatca_name = (zatca.seller_name if zatca else None) or ""
	# ZATCA's seller name may be the Arabic one: then the English name is the company's
	english = zatca_name if zatca_name and not _is_arabic(zatca_name) else doc.company
	arabic = settings.get("seller_name_arabic") or (zatca_name if _is_arabic(zatca_name) else "")
	return frappe._dict(
		name=english,
		name_ar=arabic,
		address=address.text if address else "",
		address_ar=settings.get("seller_address_arabic") or "",
		vat=(zatca.vat_registration_number if zatca else None) or doc.get("company_tax_id") or "",
		crn=_seller_crn(zatca),
	)


def _is_arabic(text):
	return any("\u0600" <= ch <= "\u06ff" for ch in text or "")


def _company_address(doc):
	return _address(doc.get("company_address"))


def _seller_crn(zatca):
	if not zatca:
		return ""
	for row in zatca.get("other_ids") or []:
		if row.get("type_code") == "CRN" and (row.get("value") or "").strip():
			return row.value.strip()
	return ""


def _customer(doc, siaf):
	address = _address(doc.get("customer_address"))
	tax_id = (
		doc.get("tax_id")
		or (siaf.get("buyer_vat_registration_number") if siaf else None)
		or _customer_vat(doc.customer)
	)
	return frappe._dict(
		name=doc.customer_name or doc.customer,
		address=address.text if address else "",
		phone=doc.get("contact_mobile") or doc.get("contact_phone") or (address.phone if address else ""),
		email=doc.get("contact_email") or (address.email if address else ""),
		vat=tax_id or "",
	)


def _customer_vat(customer):
	fields = [
		f for f in ("custom_vat_registration_number", "tax_id") if frappe.get_meta("Customer").has_field(f)
	]
	if not fields:
		return ""
	values = frappe.db.get_value("Customer", customer, fields, as_dict=True) or {}
	return next((values.get(f) for f in fields if values.get(f)), "")


def _address(name):
	if not name or not frappe.db.exists("Address", name):
		return None
	a = frappe.get_cached_doc("Address", name)
	country_code = (frappe.db.get_value("Country", a.country, "code") or "").upper() if a.country else ""
	city_line = " ".join(p for p in (a.city, a.state, a.pincode, country_code) if p)
	text = " ".join(p for p in (a.address_line1, a.address_line2, city_line) if p)
	if a.phone:
		text = f"{text} Contact No: {a.phone}"
	return frappe._dict(
		title=a.address_title or "",
		street=" ".join(p for p in (a.address_line1, a.address_line2) if p),
		city=city_line,
		text=text,
		phone=a.phone or "",
		email=a.email_id or "",
	)


def _number(doc):
	"""The invoice number printed: for invoices imported from Xero, the digits of the Xero number
	(INV-0032 -> 32), which is also the ERPNext name from the ZATCA start date on."""
	xero_number = (doc.get("custom_xero_invoice_no") or "").strip()
	if not xero_number or not doc.get("custom_imported_from_xero") or _kind(doc) != "invoice":
		return doc.name
	return _digits(xero_number) or doc.name


def _reference(doc):
	"""Credit and debit notes: the invoices they correct. An invoice that ZATCA knows under another
	number than the printed one (imported before the ZATCA start date): the ZATCA invoice number."""
	credited = _credited_invoices(doc)
	if credited:
		return ", ".join(credited)
	return doc.name if _number(doc) != doc.name else ""


def _digits(xero_number):
	from xero_erpnext_integration.xero_erpnext_integration.apis.invoice_import import zatca_number

	return zatca_number(xero_number)


def _credited_invoices(doc):
	if not (doc.get("is_return") or doc.get("is_debit_note")):
		return []
	names = [row.sales_invoice for row in doc.get("custom_return_against_additional_references") or []]
	names.append(doc.get("return_against"))
	return sorted({name for name in names if name})


def _terms(doc):
	days = date_diff(doc.get("due_date"), doc.posting_date) if doc.get("due_date") else 0
	return f"{days} NET" if days > 0 else ""


def _lines(doc, money):
	taxes = _item_taxes(doc)
	invoice_category = _category_of("Tax Category", doc.get("tax_category"))
	lines = []
	for row in doc.get("items") or []:
		rate = flt(row.get("tax_rate")) or flt(taxes.get(row.name, {}).get("rate"))
		tax = abs(flt(row.get("tax_amount")) or flt(taxes.get(row.name, {}).get("amount"))) / (
			flt(doc.conversion_rate) or 1
		)
		taxable = abs(flt(row.net_amount))
		discount = (
			abs(flt(row.price_list_rate) - flt(row.rate)) * abs(flt(row.qty))
			if flt(row.price_list_rate) > flt(row.rate)
			else 0
		)
		category = _category_of("Item Tax Template", row.get("item_tax_template")) or invoice_category
		lines.append(
			frappe._dict(
				idx=row.idx,
				description=row.item_name or row.item_code,
				qty=f"{abs(flt(row.qty)):.5f}",
				uom=row.uom or "",
				rate=money(row.rate),
				discount=money(discount),
				taxable=money(taxable),
				tax_rate=f"{rate:.2f}",
				tax=money(tax),
				total=money(taxable + tax),
				group=_group(category, rate),
				taxable_value=taxable,
				tax_value=tax,
			)
		)
	return lines


def _item_taxes(doc):
	"""Per line tax, for invoices whose lines don't carry tax_rate / tax_amount"""
	try:
		from ksa_compliance.jinja import get_item_wise_tax_details

		return get_item_wise_tax_details(doc) or {}
	except Exception:
		return {}


def _category_of(doctype, name):
	if not name:
		return None
	field = "custom_zatca_item_tax_category" if doctype == "Item Tax Template" else "custom_zatca_category"
	if not frappe.get_meta(doctype).has_field(field):
		return None
	return frappe.db.get_value(doctype, name, field)


def _group(category, rate):
	if rate > 0:
		return "standard"
	category = category or ""
	if category.startswith("Exempt"):
		return "exempt"
	if category.startswith("Services outside"):
		return "outside"
	return "zero"


def _summary(doc, money):
	total = abs(flt(doc.total))
	discount = abs(flt(doc.discount_amount))
	return frappe._dict(
		total=money(total),
		discount=money(discount),
		other=money(0),
		net=money(doc.net_total),
		vat=money(doc.total_taxes_and_charges),
		grand=money(doc.grand_total),
	)


def _vat_summary(lines, money):
	rows = []
	for key, label, label_ar in VAT_GROUPS:
		group = [line for line in lines if line.group == key]
		rates = sorted({line.tax_rate for line in group}) if key == "standard" else []
		rows.append(
			frappe._dict(
				label=f"{label} @ {_percent(rates)}" if rates else label,
				label_ar=label_ar,
				taxable=money(sum(line.taxable_value for line in group)),
				tax=money(sum(line.tax_value for line in group)),
			)
		)
	return rows


def _percent(rates):
	return ", ".join(f"{flt(rate):g}%" for rate in rates)


def _bank(doc, settings):
	name = settings.get("invoice_bank_account") or frappe.db.get_value(
		"Bank Account", {"company": doc.company, "is_company_account": 1, "is_default": 1}, "name"
	)
	if not name or not frappe.db.exists("Bank Account", name):
		return None
	account = frappe.get_cached_doc("Bank Account", name)
	return frappe._dict(
		account_name=account.get("account_name") or "",
		account_no=account.get("bank_account_no") or "",
		iban=account.get("iban") or "",
		bank=account.get("bank") or "",
		bic=(frappe.db.get_value("Bank", account.bank, "swift_number") if account.get("bank") else None)
		or "",
		currency=frappe.get_cached_value("Company", doc.company, "default_currency") or doc.currency,
	)
