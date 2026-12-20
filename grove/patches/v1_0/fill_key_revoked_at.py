import frappe


def execute():
	"""A key revoked before `revoked_at` existed: its last save was the revoke."""
	key = frappe.qb.DocType("Grove API Key")
	(
		frappe.qb.update(key)
		.set(key.revoked_at, key.modified)
		.where((key.status == "revoked") & key.revoked_at.isnull())
		.run()
	)
