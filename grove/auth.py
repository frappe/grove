# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe

from grove.api.control import CONTROL_ROLE

ALLOWED = "/api/method/grove.api."


def hook():
	"""Everyone signed in but an operator is a control client, kept to `grove.api`."""
	roles = frappe.get_roles()
	if frappe.session.user == "Guest" or "System Manager" in roles:
		return

	path = f"/api/method/{frappe.form_dict.cmd}" if frappe.form_dict.cmd else frappe.request.path
	if CONTROL_ROLE not in roles or not path.startswith(ALLOWED):
		frappe.throw("Access not allowed for this URL", frappe.PermissionError)
