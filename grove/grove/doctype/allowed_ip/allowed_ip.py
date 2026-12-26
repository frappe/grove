# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document


class AllowedIP(Document):
	def set_cidr_range(self):
		"""Kept as the CIDR range pathway reads, IPv4 or IPv6. Not the two IPv6 forms it cannot match:
		a zone, which it refuses, and an IPv4-mapped range, which holds no caller once pathway has
		read their address as IPv4."""
		try:
			network = ipaddress.ip_network((self.ip_range or "").strip())
			address = network.network_address
			if network.version == 6 and (address.scope_id or address.ipv4_mapped is not None):
				raise ValueError("write an IPv4-mapped range as IPv4, and leave out any zone")
			self.ip_range = str(network)
		except ValueError as e:
			label = frappe.get_meta(self.parenttype).get_label(self.parentfield)
			frappe.throw(
				f"{label} row {self.idx}: {self.ip_range} is not an IPv4 or IPv6 address or CIDR range ({e})."
			)
