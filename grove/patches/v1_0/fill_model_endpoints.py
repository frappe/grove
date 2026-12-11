import frappe


def execute():
	"""Every Model gets the Endpoints rows its Output Modalities and its provider's URLs stood for,
	so the gateway serves it where it did before `paths` was pushed. Rows only: nothing else of
	the Model is validated or touched."""
	held = set(frappe.get_all("Model Endpoint", filters={"parenttype": "Model"}, pluck="parent"))
	for name in frappe.get_all("Model", pluck="name"):
		if name in held:
			continue
		model = frappe.get_doc("Model", name)
		model.set_endpoints()
		for row in model.endpoints:
			row.db_insert()
