# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document


class AllowedIP(Document):
	def set_cidr_range(self):
		"""Kept as the CIDR range pathway reads, IPv4 or IPv6."""
		text = (self.ip_range or "").strip()
		try:
			network = get_ipv6_network(text) if ":" in text else ipaddress.IPv4Network(text)
		except ValueError as e:
			label = frappe.get_meta(self.parenttype).get_label(self.parentfield)
			frappe.throw(
				f"{label} row {self.idx}: {self.ip_range} is not an IPv4 or IPv6 address or CIDR range ({e})."
			)
		self.ip_range = str(network)


def get_ipv6_network(text):
	"""Refuses the two forms pathway cannot match: a zone, which it does not read in a range, and an
	IPv4-mapped range, which holds no caller once pathway has read their address as IPv4."""
	network = ipaddress.IPv6Network(text)
	if network.network_address.scope_id:
		raise ValueError("leave out the zone")
	if network.network_address.ipv4_mapped is not None:
		raise ValueError("write an IPv4-mapped range as IPv4")
	return network
