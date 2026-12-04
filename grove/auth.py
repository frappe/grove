# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe

ALLOWED = "/api/method/grove.api."


def hook():
	if frappe.session.user == "Guest" or "System Manager" in frappe.get_roles():
		return

	path = f"/api/method/{frappe.form_dict.cmd}" if frappe.form_dict.cmd else frappe.request.path
	if not path.startswith(ALLOWED):
		frappe.throw("Access not allowed for this URL", frappe.PermissionError)
