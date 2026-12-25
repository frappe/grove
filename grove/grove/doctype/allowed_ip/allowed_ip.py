# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document


class AllowedIP(Document):
	def set_cidr_range(self):
		"""Kept as the CIDR range pathway reads. IPv4 only, the gateways having no IPv6 address to
		be reached on."""
		try:
			self.ip_range = str(ipaddress.IPv4Network((self.ip_range or "").strip()))
		except ValueError as e:
			label = frappe.get_meta(self.parenttype).get_label(self.parentfield)
			frappe.throw(
				f"{label} row {self.idx}: {self.ip_range} is not an IPv4 address or CIDR range ({e})."
			)
