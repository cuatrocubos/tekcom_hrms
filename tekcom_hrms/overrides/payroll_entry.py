import frappe
from frappe import _
from frappe.utils import cint, comma_and, flt, get_link_to_form

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)


def create_do_not_include_in_total_entries(payroll_entry, submitted_salary_slips):
	"""Create one JV per custom_cuenta_secundaria for do_not_include_in_total components.

	Called right after the main accrual JV is created/submitted. Each Salary Detail row carries its own
	copy of do_not_include_in_accounts (taken from the Salary Component when the slip was built), and
	HRMS's accrual JV uses that same row flag, so it tells us what the accrual already did with the row:

	- do_not_include_in_accounts = 0: the accrual booked the row against the payroll payable account
	  (Dr component account / Cr payable for earnings), so the payable side is moved to the secondary
	  account: earnings Dr payable / Cr secondary; deductions Dr secondary / Cr payable.
	- do_not_include_in_accounts = 1: the accrual ignored the row, so it is booked here in full between
	  the component account and the secondary account, without touching payable:
	  earnings Dr component account / Cr secondary; deductions Dr secondary / Cr component account.

	Both paths leave the same net GL (component account vs secondary account) and payable equal to net pay.
	"""
	if not submitted_salary_slips:
		return {"created": [], "skipped": []}

	payroll_payable_account = payroll_entry.payroll_payable_account
	if not payroll_payable_account:
		return {"created": [], "skipped": []}

	component_accounts = {}
	groups = {}
	missing_secondary = set()
	missing_account = set()

	for salary_slip in submitted_salary_slips:
		for component_type in ("earnings", "deductions"):
			for row in salary_slip.get(component_type) or []:
				if not row.do_not_include_in_total or not flt(row.amount):
					continue

				if row.salary_component not in component_accounts:
					component_accounts[row.salary_component] = frappe.db.get_value(
						"Salary Component Account",
						{"parent": row.salary_component, "company": payroll_entry.company},
						["account", "custom_cuenta_secundaria"],
						as_dict=True,
						cache=True,
					) or frappe._dict()

				accounts = component_accounts[row.salary_component]
				included_in_accrual = not cint(row.get("do_not_include_in_accounts"))
				custom_cuenta_secundaria = accounts.get("custom_cuenta_secundaria")

				if not custom_cuenta_secundaria:
					# Excluded from accounts with no secondary account: nothing to book (upstream meaning).
					# Included in the accrual with no secondary account: the amount would stay in payable.
					if included_in_accrual:
						missing_secondary.add(row.salary_component)
					continue

				if included_in_accrual:
					counter_account = payroll_payable_account
				else:
					counter_account = accounts.get("account")
					if not counter_account:
						missing_account.add(row.salary_component)
						continue

				cost_centers = payroll_entry.get_payroll_cost_centers_for_employee(
					salary_slip.employee, salary_slip.salary_structure
				)

				bucket = groups.setdefault(custom_cuenta_secundaria, {})
				for cost_center, percentage in cost_centers.items():
					amount = flt(row.amount) * percentage / 100
					sub_key = (component_type, counter_account, cost_center)
					bucket[sub_key] = bucket.get(sub_key, 0) + amount

	if missing_secondary or missing_account:
		messages = []
		if missing_secondary:
			messages.append(
				_(
					"Set the Cuenta Secundaria for company {0} on these components, or enable Do Not Include In Accounts on them: {1}"
				).format(frappe.bold(payroll_entry.company), comma_and(sorted(missing_secondary)))
			)
		if missing_account:
			messages.append(
				_("Set the Account for company {0} on these components: {1}").format(
					frappe.bold(payroll_entry.company), comma_and(sorted(missing_account))
				)
			)
		frappe.throw("<br>".join(messages), title=_("Salary components not included in total"))

	if not groups:
		return {"created": [], "skipped": []}

	accounting_dimensions = get_accounting_dimensions() or []
	company_currency = erpnext.get_company_currency(payroll_entry.company)
	precision = frappe.get_precision("Journal Entry Account", "debit_in_account_currency")
	created = []
	skipped = []

	for custom_cuenta_secundaria, bucket in groups.items():
		# a secondary account is only ever booked once per Payroll Entry, regardless of who triggers it
		if frappe.db.exists(
			"Journal Entry Account",
			{
				"reference_type": "Payroll Entry",
				"reference_name": payroll_entry.name,
				"account": custom_cuenta_secundaria,
				"docstatus": 1,
			},
		):
			skipped.append(custom_cuenta_secundaria)
			continue

		je_accounts = []
		currencies = []

		for (component_type, counter_account, cost_center), amount in bucket.items():
			if not amount:
				continue

			if component_type == "earnings":
				debit_account, credit_account = counter_account, custom_cuenta_secundaria
			else:
				debit_account, credit_account = custom_cuenta_secundaria, counter_account

			for acc, amount_field in (
				(debit_account, "debit_in_account_currency"),
				(credit_account, "credit_in_account_currency"),
			):
				exchange_rate, amt = payroll_entry.get_amount_and_exchange_rate_for_journal_entry(
					acc, amount, company_currency, currencies
				)

				je_row = {
					"account": acc,
					"exchange_rate": flt(exchange_rate),
					"cost_center": cost_center,
					amount_field: flt(amt, precision),
					# every row carries the reference: it links the JV to the Payroll Entry (so it is
					# cancelled along with it) and lets a re-run detect an already booked account
					"reference_type": "Payroll Entry",
					"reference_name": payroll_entry.name,
				}

				payroll_entry.update_accounting_dimensions(je_row, accounting_dimensions)

				if amt:
					je_accounts.append(je_row)

		if je_accounts:
			journal_entry = payroll_entry.make_journal_entry(
				je_accounts,
				currencies,
				payroll_payable_account=payroll_payable_account,
				voucher_type="Journal Entry",
				user_remark=_("Non-total salary component entries for {0} to {1}").format(
					payroll_entry.start_date, payroll_entry.end_date
				),
				submit_journal_entry=True,
			)
			created.append(journal_entry.name)

	return {"created": created, "skipped": skipped}


@frappe.whitelist()
def run_do_not_include_in_total_entries(payroll_entry):
	"""Manually (re)create split JVs for a Payroll Entry whose salary slips are already submitted."""
	pe = frappe.get_doc("Payroll Entry", payroll_entry)
	pe.check_permission("write")

	salary_slip_names = frappe.get_all(
		"Salary Slip", {"payroll_entry": pe.name, "docstatus": 1}, pluck="name"
	)
	if not salary_slip_names:
		frappe.throw(_("No submitted Salary Slips found for this Payroll Entry."))

	submitted_salary_slips = [frappe.get_doc("Salary Slip", name) for name in salary_slip_names]
	result = create_do_not_include_in_total_entries(pe, submitted_salary_slips) or {
		"created": [],
		"skipped": [],
	}

	if not result["created"]:
		if result["skipped"]:
			return _("No new Journal Entries were needed - all secondary accounts are already booked.")
		return _("No Journal Entries were needed for this Payroll Entry.")

	return _("Created {0} Journal Entry(s): {1}").format(
		len(result["created"]),
		comma_and([get_link_to_form("Journal Entry", je) for je in result["created"]]),
	)
