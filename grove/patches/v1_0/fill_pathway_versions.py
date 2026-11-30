import frappe


def execute():
	"""Grove Settings no longer pins the pathway release; a box that never recorded one takes the last pin."""
	pinned = frappe.db.get_singles_dict("Grove Settings").get("pathway_release")
	if not pinned:
		return
	for doctype in ("Gateway Server", "Ingress Server"):
		frappe.db.set_value(
			doctype,
			{"status": ("!=", "Terminated"), "agent_version": ("is", "not set")},
			"agent_version",
			pinned,
			update_modified=False,
		)
