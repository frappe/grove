def get_data():
	return {
		"fieldname": "server",
		"non_standard_fieldnames": {"Gateway Server": "gateway_store", "Gateway Store": "replica_of"},
		"dynamic_links": {"server": ["Gateway Store", "server_type"]},
		"transactions": [
			{"label": "Gateways", "items": ["Gateway Server"]},
			{"label": "Replicas", "items": ["Gateway Store"]},
			{"label": "Automation", "items": ["Ansible Play", "Server Resize"]},
		],
	}
