import frappe


def execute():
	"""Every team from before the checkbox holds API keys: without it they would all stop minting."""
	team = frappe.qb.DocType("Grove Team")
	frappe.qb.update(team).set(team.can_use_api_platform, 1).run()
