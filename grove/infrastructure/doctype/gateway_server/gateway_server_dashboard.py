def get_data():
	"""Dynamic links, so each is pinned alongside its doctype field. A Grove Job names this box as
	its reference."""
	return {
		"fieldname": "server",
		"non_standard_fieldnames": {"Grove Job": "reference_name"},
		"dynamic_links": {
			"server": ["Gateway Server", "server_type"],
			"reference_name": ["Gateway Server", "reference_doctype"],
		},
		"transactions": [{"label": "Automation", "items": ["Ansible Play", "Grove Job"]}],
	}
