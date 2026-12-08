import frappe


def execute():
	"""Exclude do_not_include_in_total salary components from HRMS's accrual and bank entries.

	tekcom_hrms books these components itself (overrides/payroll_entry.py): with the slip row flag
	do_not_include_in_accounts = 1 it posts component account vs custom_cuenta_secundaria directly,
	so the accrual JV stays clean and HRMS's Make Bank Entry pays exactly net pay.

	Only components that are fully mapped are switched: every company row has a custom_cuenta_secundaria,
	or the component has no account rows at all (informational, e.g. Salario Neto). Partially mapped
	components keep the flag off, so the override raises instead of silently leaving them unbooked.

	Salary slips copy the flag from the Salary Structure row (not editable once the structure is
	submitted), so those rows are updated as well. Slips created before this patch keep their own
	flag and are still booked the old way.
	"""
	if not frappe.db.has_column("Salary Component Account", "custom_cuenta_secundaria"):
		return

	components = []
	for name in frappe.get_all("Salary Component", {"do_not_include_in_total": 1}, pluck="name"):
		secondary_accounts = frappe.get_all(
			"Salary Component Account",
			{"parent": name, "parenttype": "Salary Component"},
			pluck="custom_cuenta_secundaria",
		)
		if all(secondary_accounts):
			components.append(name)

	if not components:
		return

	frappe.db.sql(
		"""update `tabSalary Component` set do_not_include_in_accounts = 1
		where name in %s""",
		[tuple(components)],
	)

	structures = frappe.db.sql_list(
		"""select distinct parent from `tabSalary Detail`
		where parenttype = 'Salary Structure' and do_not_include_in_total = 1 and salary_component in %s""",
		[tuple(components)],
	)
	frappe.db.sql(
		"""update `tabSalary Detail` set do_not_include_in_accounts = 1
		where parenttype = 'Salary Structure' and do_not_include_in_total = 1 and salary_component in %s""",
		[tuple(components)],
	)

	for name in components:
		frappe.clear_document_cache("Salary Component", name)
	for name in structures:
		frappe.clear_document_cache("Salary Structure", name)
