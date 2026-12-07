import frappe


def execute():
	"""New setting 'Import Credit Notes' is on by default; existing sites start empty"""
	value = frappe.db.sql(
		"select value from `tabSingles` where doctype = 'Xero Settings' and field = 'import_credit_notes'"
	)
	if not value:
		frappe.db.set_single_value("Xero Settings", "import_credit_notes", 1)
