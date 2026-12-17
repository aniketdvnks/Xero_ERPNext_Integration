"""Master data sync (Xero -> ERPNext) and the setup checklist shown on Xero Settings.

Master data must be in place before invoices are imported:
tax rates, revenue accounts, Xero base currency, customers (from Xero contacts) and items.
"""

from datetime import datetime, timezone

import frappe
from frappe import _
from frappe.utils import cint, flt, get_datetime, get_url, nowdate

from .base import get_xero_client

WEBHOOK_PATH = "/api/method/xero_erpnext_integration.xero_erpnext_integration.apis.webhook.webhook"
CONTACT_PAGE_SIZE = 100
MASTER_SYNC_JOB = "xero_master_sync"


# ---------------------------------------------------------------------------
# Master data sync
# ---------------------------------------------------------------------------


@frappe.whitelist()
def sync_master_data():
	"""'Sync Master Data from Xero' button: runs in the background (contacts can be many)"""
	frappe.only_for("System Manager")
	frappe.enqueue(
		"xero_erpnext_integration.xero_erpnext_integration.apis.master_sync.run_master_sync",
		queue="long",
		timeout=3600,
		job_id=MASTER_SYNC_JOB,
		deduplicate=True,
		notify_user=frappe.session.user,
	)
	return {"status": "queued"}


def run_master_sync(incremental=False, notify_user=None):
	"""Sync tax rates, revenue accounts, base currency, customers and items from Xero.

	incremental=True only fetches contacts/items changed since the last master sync.
	"""
	from .invoice_import import load_accounts, load_tax_rates

	client = get_xero_client()
	started_at = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
	since = frappe.db.get_single_value("Xero Settings", "last_master_sync") if incremental else None

	steps = (
		(_("Tax rates"), lambda: load_tax_rates(client)),
		(_("Revenue accounts"), lambda: load_accounts(client)),
		(_("Bank accounts"), lambda: load_bank_accounts(client)),
		(_("Base currency"), lambda: refresh_base_currency(client)),
		(_("Customers"), lambda: sync_customers(client, since)),
		(_("Items"), lambda: sync_items(client, since)),
	)
	summary, errors = {}, []
	for label, step in steps:
		try:
			summary[label] = step()
			frappe.db.commit()
		except Exception as e:
			frappe.db.rollback()
			errors.append(f"{label}: {e}")
			frappe.log_error(title=f"Xero Master Sync: {label}", message=frappe.get_traceback())

	lines = [f"{label}: {_format(value)}" for label, value in summary.items()]
	lines += [f"ERROR {e}" for e in errors]
	values = {"master_sync_summary": "\n".join(lines)}
	if not errors:
		values["last_master_sync"] = started_at
	frappe.db.set_single_value("Xero Settings", values)
	frappe.db.commit()

	result = {"status": "error" if errors else "success", "summary": summary, "errors": errors}
	if notify_user:
		frappe.publish_realtime("xero_master_sync_done", result, user=notify_user)
	return result


def scheduled_master_sync():
	"""Daily: pick up contacts/items/tax rates changed in Xero"""
	settings = frappe.get_single("Xero Settings")
	if not cint(settings.enable) or not cint(settings.get("import_invoices_from_xero")):
		return
	if not settings.get_password("access_token", raise_exception=False):
		return
	run_master_sync(incremental=bool(settings.get("last_master_sync")))


def load_bank_accounts(client):
	"""Xero accounts that can receive payments, for Xero Settings > Payment Accounts"""
	accounts = (client.make_request("GET", "/Accounts") or {}).get("Accounts") or []
	settings = frappe.get_single("Xero Settings")
	existing = {r.xero_account_id or r.xero_account_code: r for r in settings.payment_account_mapping}
	added = 0
	for account in accounts:
		if account.get("Status") not in (None, "ACTIVE"):
			continue
		if account.get("Type") != "BANK" and not account.get("EnablePaymentsToAccount"):
			continue
		account_id = account.get("AccountID")
		row = existing.get(account_id) or existing.get(account.get("Code"))
		if not row:
			row = settings.append("payment_account_mapping", {})
			added += 1
		row.xero_account_id = account_id
		row.xero_account_code = account.get("Code")
		row.xero_account_name = account.get("Name")
	if len(settings.payment_account_mapping) == 1:
		settings.payment_account_mapping[0].is_default = 1
	settings.save()
	return {"total": len(settings.payment_account_mapping), "added": added}


def refresh_base_currency(client):
	from .invoice_import import _xero_base_currency

	frappe.cache().delete_value("xero_base_currency")
	return _xero_base_currency(client)


def sync_customers(client, since=None):
	"""Create / link an ERPNext Customer for every Xero contact marked as customer"""
	from .invoice_import import get_or_create_customer

	force_create = frappe._dict(auto_create_customers=1)
	headers = {"If-Modified-Since": _http_date(since)} if since else {}
	counts = {"created": 0, "linked": 0, "already linked": 0, "failed": 0}
	page = 1
	while True:
		response = client.make_request(
			"GET",
			"/Contacts",
			# Xero rejects where=IsCustomer==true on large contact lists, so filter here
			params={"page": page},
			headers=headers,
		) or {}
		contacts = response.get("Contacts") or []
		for contact in contacts:
			contact_id = contact.get("ContactID")
			if not contact_id or not contact.get("IsCustomer") or contact.get("ContactStatus") == "ARCHIVED":
				continue
			if frappe.db.exists("Customer", {"custom_contact_id": contact_id}):
				counts["already linked"] += 1
				continue
			before = frappe.db.count("Customer")
			frappe.db.savepoint("xero_contact")
			try:
				get_or_create_customer(contact, force_create, client)
				counts["created" if frappe.db.count("Customer") > before else "linked"] += 1
			except Exception:
				frappe.db.rollback(save_point="xero_contact")
				counts["failed"] += 1
				frappe.log_error(
					title="Xero Master Sync: Customer",
					message=f"Contact {contact.get('Name')} ({contact_id}): {frappe.get_traceback()}",
				)
		if len(contacts) < CONTACT_PAGE_SIZE:
			break
		page += 1
	return counts


def sync_items(client, since=None):
	"""Create ERPNext Items for Xero items that are sold (non-stock)"""
	from .invoice_import import _create_item

	headers = {"If-Modified-Since": _http_date(since)} if since else {}
	items = (client.make_request("GET", "/Items", headers=headers) or {}).get("Items") or []
	counts = {"created": 0, "already exist": 0, "not sold (skipped)": 0, "failed": 0}
	for item in items:
		code = (item.get("Code") or "").strip()
		if not code:
			continue
		if item.get("IsSold") is False:
			counts["not sold (skipped)"] += 1
			continue
		if frappe.db.exists("Item", code):
			counts["already exist"] += 1
			continue
		frappe.db.savepoint("xero_item")
		try:
			_create_item(code, item.get("Name") or code, item.get("Description"))
			counts["created"] += 1
		except Exception:
			frappe.db.rollback(save_point="xero_item")
			counts["failed"] += 1
			frappe.log_error(title="Xero Master Sync: Item", message=f"Item {code}: {frappe.get_traceback()}")
	return counts


def _http_date(value):
	return get_datetime(value).strftime("%Y-%m-%dT%H:%M:%S")


def _format(value):
	if isinstance(value, dict):
		return ", ".join(f"{k} {v}" for k, v in value.items() if v or k in ("total", "created"))
	return str(value)


# ---------------------------------------------------------------------------
# Setup checklist
# ---------------------------------------------------------------------------


def blocking_setup_issues(settings, client=None):
	"""Problems that would make invoice import fail; import does not run until they are fixed"""
	return [c["message"] for c in _setup_checks(settings, client) if c["status"] == "error"]


@frappe.whitelist()
def get_setup_status():
	frappe.only_for("System Manager")
	settings = frappe.get_single("Xero Settings")
	client = None
	if settings.get_password("access_token", raise_exception=False):
		try:
			client = get_xero_client()
		except Exception:
			client = None
	return {
		"checks": _setup_checks(settings, client, full=True),
		"webhook_url": get_url(WEBHOOK_PATH),
		"realtime": bool(settings.webhook_secret),
	}


def _setup_checks(settings, client=None, full=False):
	checks = []

	def add(label, status, message):
		checks.append({"label": label, "status": status, "message": message})

	connected = bool(client and client.access_token) if client else bool(
		settings.get_password("access_token", raise_exception=False)
	)
	if full:
		if connected:
			add(_("Connection"), "ok", _("Connected to {0}").format(settings.tenant_name or settings.tenant_id or "Xero"))
		else:
			add(_("Connection"), "error", _("Not connected. Click 'Authorize'."))
		if cint(settings.get("import_invoices_from_xero")):
			add(_("Invoice import"), "ok", _("On. Runs every 30 minutes."))
		else:
			add(_("Invoice import"), "warn", _("Off. Tick 'Import Invoices from Xero'."))

	# Defaults
	company = settings.get("default_company")
	missing = [
		label
		for label, field in ((_("Company"), "default_company"), (_("Default Income Account"), "default_income_account"))
		if not settings.get(field)
	]
	if missing:
		add(_("Defaults"), "error", _("Set {0} in Invoice Sync").format(", ".join(missing)))
	elif full:
		add(_("Defaults"), "ok", _("Company {0}, income account {1}").format(company, settings.default_income_account))

	# Master data sync
	if not settings.get("last_master_sync"):
		add(_("Master data"), "error", _("Click 'Sync Master Data from Xero' first"))
	elif full:
		add(_("Master data"), "ok", _("Last synced {0} (UTC)").format(settings.last_master_sync))

	# Currency
	if company and client and connected:
		checks.extend(_currency_checks(company, client, full))

	if full:
		_mapping_checks(settings, add)
		linked = frappe.db.count("Customer", {"custom_contact_id": ["is", "set"]})
		add(_("Customers"), "ok" if linked else "warn", _("{0} customers linked to Xero contacts").format(linked))
		_payment_account_check(settings, add)
		if settings.webhook_secret:
			add(_("Real-time sync"), "ok", _("On. Xero sends changes instantly through the webhook."))
		else:
			add(
				_("Real-time sync"),
				"warn",
				_("Off. Changes come in every 30 minutes. Add the Webhook Key below to make it instant."),
			)
		_zatca_check(settings, company, add)
	return checks


def _zatca_message(settings):
	from .invoice_import import held_invoices

	start = settings.get("zatca_from_date")
	if not start:
		return _(
			"On for invoices made in ERPNext. Invoices made in Xero are NOT sent: "
			"fill in 'Send Xero Invoices to ZATCA From'."
		)
	message = _("On. Xero invoices dated from {0} go to ZATCA; the ZATCA PDF is then attached in Xero.").format(
		frappe.format(start, "Date")
	)
	held = [row.name for row in held_invoices()]
	if held:
		message += " " + _("Waiting as drafts, see their ZATCA Hold Reason: {0}").format(", ".join(held[:10]))
	return message


def _zatca_check(settings, company, add):
	from . import zatca

	if not zatca.phase2_enabled(company):
		return
	if zatca.ATTACHMENTS_SCOPE in (settings.get("scope") or "").split():
		add(
			_("ZATCA"),
			"ok",
			_zatca_message(settings),
		)
	else:
		add(
			_("ZATCA"),
			"warn",
			_("Add {0} to the Scope and click Authorize, so the ZATCA PDF can be attached in Xero.").format(
				zatca.ATTACHMENTS_SCOPE
			),
		)


def _currency_checks(company, client, full):
	from .invoice_import import XeroImportError, _receivable_account, _xero_base_currency

	try:
		base = _xero_base_currency(client)
	except Exception:
		return [{"label": _("Currency"), "status": "warn", "message": _("Could not read Xero base currency")}]
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	if not base or base == company_currency:
		if full and base:
			return [{"label": _("Currency"), "status": "ok", "message": _("Xero and ERPNext both use {0}").format(base)}]
		return []

	problems = []
	try:
		_receivable_account(company, base)
	except XeroImportError:
		problems.append(_("create a Receivable account in {0} for {1}").format(base, company))
	if not _has_exchange_rate(base, company_currency):
		problems.append(_("add a Currency Exchange {0} → {1}").format(base, company_currency))
	if problems:
		return [
			{
				"label": _("Currency"),
				"status": "error",
				"message": _("Xero uses {0}, company uses {1}: {2}").format(base, company_currency, "; ".join(problems)),
			}
		]
	if full:
		return [
			{
				"label": _("Currency"),
				"status": "ok",
				"message": _("Xero {0} → company {1}: receivable account and exchange rate found").format(
					base, company_currency
				),
			}
		]
	return []


def _has_exchange_rate(from_currency, to_currency):
	if frappe.db.exists("Currency Exchange", {"from_currency": from_currency, "to_currency": to_currency}):
		return True
	try:
		from erpnext.setup.utils import get_exchange_rate

		return bool(flt(get_exchange_rate(from_currency, to_currency, nowdate())))
	except Exception:
		return False


def _payment_account_check(settings, add):
	if cint(settings.get("disable_push_payments_to_xero")):
		add(_("Payments to Xero"), "ok", _("Off"))
		return
	rows = settings.get("payment_account_mapping") or []
	if not rows:
		add(
			_("Payments to Xero"),
			"warn",
			_("No Xero bank account yet. Add one in Xero, then click 'Sync Master Data from Xero'."),
		)
	elif len(rows) > 1 and not any(r.is_default for r in rows):
		add(_("Payments to Xero"), "warn", _("Tick one Xero bank account as Default in Payment Accounts"))
	else:
		default = next((r for r in rows if r.is_default), rows[0])
		add(
			_("Payments to Xero"),
			"ok",
			_("Payments go to Xero account {0}").format(default.xero_account_name or default.xero_account_code),
		)


def _mapping_checks(settings, add):
	taxes = settings.get("tax_mapping") or []
	if not taxes:
		add(_("Tax mapping"), "warn", _("No Xero tax rates loaded yet"))
	else:
		unmapped = [r.xero_tax_name or r.xero_tax_type for r in taxes if not r.tax_account and flt(r.tax_rate)]
		if unmapped:
			add(
				_("Tax mapping"),
				"warn",
				_("Choose an ERPNext tax account for: {0}. Invoices using these taxes will fail.").format(
					", ".join(unmapped)
				),
			)
		else:
			add(_("Tax mapping"), "ok", _("{0} Xero tax rates, all needed ones mapped").format(len(taxes)))

	accounts = settings.get("account_mapping") or []
	mapped = len([r for r in accounts if r.income_account])
	add(
		_("Income accounts"),
		"ok",
		_("{0} of {1} Xero revenue accounts mapped; the rest use the default income account").format(
			mapped, len(accounts)
		),
	)
