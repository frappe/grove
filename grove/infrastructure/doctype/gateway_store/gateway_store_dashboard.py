def get_data():
	return {
		"fieldname": "server",
		"non_standard_fieldnames": {"Gateway Server": "gateway_store", "Grove Job": "reference_name"},
		"dynamic_links": {
			"server": ["Gateway Store", "server_type"],
			"reference_name": ["Gateway Store", "reference_doctype"],
		},
		"transactions": [
			{"label": "Gateways", "items": ["Gateway Server"]},
			{"label": "Automation", "items": ["Ansible Play", "Grove Job"]},
		],
	}
