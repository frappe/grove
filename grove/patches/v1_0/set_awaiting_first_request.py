import frappe


def execute():
	"""Ticked on a team with no Usage Record, cleared on every other."""
	team, record = frappe.qb.DocType("Grove Team"), frappe.qb.DocType("Usage Record")
	used = frappe.qb.from_(record).select(record.team)
	frappe.qb.update(team).set(team.awaiting_first_request, 1).run()
	frappe.qb.update(team).set(team.awaiting_first_request, 0).where(team.name.isin(used)).run()
