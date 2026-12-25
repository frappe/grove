# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe import _
from frappe.model.document import Document

# A block touching one of these would cut a box off from its own Network or from itself.
PROTECTED_NETWORKS = tuple(
	ipaddress.ip_network(network)
	for network in (
		"10.0.0.0/8",
		"172.16.0.0/12",
		"192.168.0.0/16",
		"127.0.0.0/8",
		"169.254.0.0/16",
		"fc00::/7",
		"fe80::/10",
		"::1/128",
	)
)
# The shortest prefix taken, by IP version: a wider range is likelier a typo than a block.
WIDEST_PREFIX = {4: 8, 6: 16}
SYNC_REMINDER = (
	"This change is in Grove only. Open each Geography and press Sync Blocked IPs to push the list "
	"to its gateway and ingress servers."
)


class BlockedIP(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		ip_range: DF.Data
		note: DF.Data | None
	# end: auto-generated types

	"""An address or range every gateway and ingress server drops in its firewall. Saving one changes
	Grove alone: a Geography's Sync Blocked IPs is what puts the list on its boxes."""

	def validate(self):
		try:
			network = ipaddress.ip_network((self.ip_range or "").strip())
		except ValueError as error:
			frappe.throw(f"{self.ip_range!r} is not an IP address or a CIDR range: {error}.")
		widest = WIDEST_PREFIX[network.version]
		if network.prefixlen < widest:
			frappe.throw(f"{network} is wider than a /{widest}: too wide to block as one entry.")
		for protected in PROTECTED_NETWORKS:
			if protected.version == network.version and protected.overlaps(network):
				frappe.throw(f"{network} overlaps {protected}, which the fleet's own boxes use.")
		self.ip_range = str(network)

	def on_update(self):
		self.remind_to_sync()

	def on_trash(self):
		self.remind_to_sync()

	def remind_to_sync(self):
		"""Once a request, however many rows it saved or deleted, and never for an import's rows."""
		reminder = _(SYNC_REMINDER)
		shown = any(message.get("message") == reminder for message in frappe.get_message_log())
		if not shown and not frappe.flags.in_import:
			frappe.msgprint(reminder, title=_("Not on the servers yet"), indicator="orange")

	@staticmethod
	def get_firewall_variables():
		"""The whole list as the play takes it: one sorted list an IP version, for the firewall's two
		sets."""
		networks = [
			ipaddress.ip_network(ip_range) for ip_range in frappe.get_all("Blocked IP", pluck="ip_range")
		]
		return {
			f"blocked_ipv{version}": sorted(
				str(network) for network in networks if network.version == version
			)
			for version in (4, 6)
		}
