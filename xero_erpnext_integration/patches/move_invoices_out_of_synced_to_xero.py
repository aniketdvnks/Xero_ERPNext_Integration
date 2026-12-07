import frappe


def execute():
	"""The 'Synced to Xero' workflow step is gone: invoices are sent to Xero on submit.
	Move invoices still in that state to Draft / Submitted."""
	if not frappe.db.has_column("Sales Invoice", "workflow_state"):
		return
	frappe.db.sql(
		"""update `tabSales Invoice` set workflow_state = 'Draft'
		where workflow_state = 'Synced to Xero' and docstatus = 0"""
	)
	frappe.db.sql(
		"""update `tabSales Invoice` set workflow_state = 'Submitted'
		where workflow_state = 'Synced to Xero' and docstatus > 0"""
	)
