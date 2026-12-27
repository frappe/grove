# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress

import frappe
from frappe.model.document import Document

from grove.infrastructure.doctype.gateway_store.gateway_store import REDIS_PORT
from grove.monitoring import BOX_HTTP_PORT, BOX_HTTPS_PORT

PROXY_INGRESS_RULES = [
	{"protocol": "tcp", "from_port": 22, "to_port": 22, "cidr": "0.0.0.0/0"},
	{"protocol": "tcp", "from_port": 80, "to_port": 80, "cidr": "0.0.0.0/0"},
	{"protocol": "tcp", "from_port": 443, "to_port": 443, "cidr": "0.0.0.0/0"},
]
# 443 is NOT here: it carries the engine proxy, so its sources are computed per box.
INFERENCE_BASE_INGRESS_RULES = [
	{"protocol": "tcp", "from_port": 22, "to_port": 22, "cidr": "0.0.0.0/0"},
]

CIDR_POOL = ipaddress.ip_network("10.0.0.0/8")
CIDR_PREFIX = 16
SUBNET_PREFIX = 24

FRONT_PORTS = (BOX_HTTP_PORT, BOX_HTTPS_PORT)
# Not FRONT_PORTS: an Ingress Server holds the fleet certificate and keeps 443 when inference drops it.
INGRESS_PORTS = (BOX_HTTP_PORT, BOX_HTTPS_PORT)
ANYWHERE = "0.0.0.0/0"

GONE_STATUS = "Terminated"


class Network(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		availability_zone: DF.Data | None
		cidr_block: DF.Data | None
		cloud_provider: DF.Link | None
		geography: DF.Link | None
		inference_security_group_ids: DF.Data | None
		ingress_security_group_ids: DF.Data | None
		internet_gateway_id: DF.Data | None
		machine_image: DF.Data | None
		provider_type: DF.Data | None
		proxy_security_group_ids: DF.Data | None
		region: DF.Link
		route_table_id: DF.Data | None
		store_security_group_ids: DF.Data | None
		subnet_cidr_block: DF.Data | None
		subnet_id: DF.Data | None
		vpc_id: DF.Data | None
	# end: auto-generated types

	def validate(self):
		"""The whole address plan is derived: an operator picks a provider and a region, Grove
		carves the ranges out, and every field below is read-only on the form."""
		if not self.cloud_provider:
			return
		if not self.cidr_block:
			self.cidr_block = self.next_available_cidr_block
		if not self.subnet_cidr_block:
			self.subnet_cidr_block = self.first_subnet_cidr_block

	@property
	def next_available_cidr_block(self):
		filters = {"name": ["!=", self.name]} if not self.is_new() else {}
		used = {row for row in frappe.get_all("Network", pluck="cidr_block", filters=filters) if row}
		for block in CIDR_POOL.subnets(new_prefix=CIDR_PREFIX):
			if str(block) not in used:
				return str(block)
		frappe.throw(f"No /16 CIDR block available within {CIDR_POOL}.")

	@property
	def first_subnet_cidr_block(self):
		"""First /24 of the VPC CIDR; the rest of the /16 is left for subnets Grove does not
		create today."""
		try:
			block = ipaddress.ip_network(self.cidr_block)
		except ValueError as e:
			frappe.throw(f"CIDR Block '{self.cidr_block}' on Network {self.name} is not valid: {e}")
		return str(next(block.subnets(new_prefix=SUBNET_PREFIX)))

	@property
	def proxy_security_group_id_list(self):
		return parse_security_group_ids(self.proxy_security_group_ids)

	@property
	def ingress_security_group_id_list(self):
		return parse_security_group_ids(self.ingress_security_group_ids)

	@property
	def inference_security_group_id_list(self):
		return parse_security_group_ids(self.inference_security_group_ids)

	@property
	def store_security_group_id_list(self):
		return parse_security_group_ids(self.store_security_group_ids)

	@property
	def cloud_client(self):
		if not self.cloud_provider:
			frappe.throw(f"Network {self.name} has no Cloud Provider set.")
		if not self.region:
			frappe.throw(f"Network {self.name} has no Region set.")
		return frappe.get_doc("Cloud Provider", self.cloud_provider).client(self.region)

	@frappe.whitelist()
	def create_network(self):
		"""Button: create the VPC and public subnet on AWS — an Internet Gateway route and
		auto-assigned public IPs, so a launched Machine is reachable over SSH — then its security
		groups, so one click gets a Network fully ready."""
		if self.vpc_id:
			frappe.throw(f"Network {self.name} already has a VPC ID set.")

		network = self.cloud_client.create_network(
			self.name, self.cidr_block, self.subnet_cidr_block, self.availability_zone
		)
		self.db_set(
			{
				"vpc_id": network["vpc_id"],
				"subnet_id": network["subnet_id"],
				"internet_gateway_id": network["internet_gateway_id"],
				"route_table_id": network["route_table_id"],
				"availability_zone": network["availability_zone"],
			}
		)
		frappe.msgprint(f"VPC and subnet created for {self.name}.", alert=True)
		self.create_security_groups()

	@frappe.whitelist()
	def create_security_groups(self):
		"""Skips a role whose field is already set, so re-clicking never creates a duplicate. Only
		ever creates — what an ingress, inference or store group allows past SSH is
		sync_inference_ingress's, not fixed at creation."""
		if not self.vpc_id:
			frappe.throw(f"Set a VPC ID on Network {self.name} before creating security groups.")

		if not self.proxy_security_group_ids:
			proxy_sg_id = self.cloud_client.create_security_group(
				f"{self.name}-proxy", "Grove-managed: SSH + gateway (80/443)", self.vpc_id
			)
			self.cloud_client.authorize_ingress(proxy_sg_id, PROXY_INGRESS_RULES)
			self.db_set("proxy_security_group_ids", proxy_sg_id)

		if not self.ingress_security_group_ids:
			ingress_sg_id = self.cloud_client.create_security_group(
				f"{self.name}-ingress", "Grove-managed: SSH + ingress (80, 443)", self.vpc_id
			)
			self.cloud_client.authorize_ingress(ingress_sg_id, INFERENCE_BASE_INGRESS_RULES)
			self.db_set("ingress_security_group_ids", ingress_sg_id)

		if not self.inference_security_group_ids:
			inference_sg_id = self.cloud_client.create_security_group(
				f"{self.name}-inference", "Grove-managed: SSH + engine proxy (80, 443)", self.vpc_id
			)
			self.cloud_client.authorize_ingress(inference_sg_id, INFERENCE_BASE_INGRESS_RULES)
			self.db_set("inference_security_group_ids", inference_sg_id)

		if not self.store_security_group_ids:
			store_sg_id = self.cloud_client.create_security_group(
				f"{self.name}-store", "Grove-managed: SSH + redis (6379)", self.vpc_id
			)
			# SSH only, like an inference box: 6379 is opened to the VPC below.
			self.cloud_client.authorize_ingress(store_sg_id, INFERENCE_BASE_INGRESS_RULES)
			self.db_set("store_security_group_ids", store_sg_id)

		frappe.msgprint(f"Security groups created for {self.name}.", alert=True)
		self.sync_inference_ingress()

	@frappe.whitelist()
	def sync_inference_ingress(self):
		"""Button + scheduled tick. Both 80 and 443, to the same sources — the box's nginx fronts
		every engine and both exporters, so those ports stay on loopback and need no hole of their
		own. RECONCILES rather than adds: a proxy back on a new address leaves its old /32 behind,
		and a pre-existing 0.0.0.0/0 is closed here. Port 22 is deliberately untouched — Ansible
		reaches these boxes from wherever bench runs. An ingress box's front ports and a store's
		6379 are reconciled the same way."""
		if not (
			self.ingress_security_group_ids
			or self.inference_security_group_ids
			or self.store_security_group_ids
		):
			frappe.msgprint(f"Network {self.name} has no ingress, inference or gateway store security group.")
			return None
		client = self.cloud_client
		results = {}
		if self.ingress_security_group_ids:
			results["ingress"] = reconcile_ingress(
				client, self.ingress_security_group_id_list, INGRESS_PORTS, self.ingress_server_cidrs
			)
		if self.inference_security_group_ids:
			results["inference"] = reconcile_ingress(
				client, self.inference_security_group_id_list, FRONT_PORTS, self.inference_ingress_cidrs
			)
		if self.store_security_group_ids:
			results["gateway_store"] = reconcile_ingress(
				client, self.store_security_group_id_list, (REDIS_PORT,), self.store_ingress_cidrs
			)
		return results

	@property
	def gateways(self):
		"""This geography's Gateway Servers, each with its Machine's addresses."""
		return _with_machine(
			frappe.get_all(
				"Gateway Server",
				filters={"geography": self.geography},
				fields=["machine", "public_ip", "status"],
			)
		)

	@property
	def ingress_server_cidrs(self):
		"""Who may reach an Ingress Server box on this Network's front ports, read live."""
		settings = frappe.get_single("Grove Settings")
		return ingress_server_cidrs(self.gateways, [row.ip_range for row in settings.admin_allowed_ips])

	@property
	def inference_ingress_cidrs(self):
		"""Who may reach an inference box on this Network's front ports, read live: anything in
		this VPC, and from outside it only this geography's gateways and the agents scraping a box here."""
		return [self.cidr_block, *inference_ingress_cidrs(self.gateways, self.scraping_agents, self.name)]

	@property
	def scraping_agents(self):
		"""The Monitoring Agents named by an inference box in this Network, membership read off the
		Machine live."""
		boxes = frappe.get_all("Machine", filters={"network": self.name}, pluck="name")
		names = boxes and frappe.get_all(
			"Inference Server",
			filters={
				"machine": ("in", boxes),
				"monitoring_agent": ("is", "set"),
				"status": ("!=", GONE_STATUS),
			},
			pluck="monitoring_agent",
		)
		if not names:
			return []
		return _with_machine(
			frappe.get_all(
				"Monitoring Agent", filters={"name": ("in", names)}, fields=["machine", "public_ip", "status"]
			)
		)

	@property
	def store_ingress_cidrs(self):
		"""The whole VPC may reach this Network's store on 6379, and nothing outside it: every box
		in it is Grove's, and redis still wants its password."""
		return [self.cidr_block]


def reconcile_ingress(client, group_ids, ports, cidrs):
	changes = [client.sync_ingress(group_id, port, cidrs) for group_id in group_ids for port in ports]
	opened = sorted({cidr for change in changes for cidr in change["opened"]})
	closed = sorted({cidr for change in changes for cidr in change["closed"]})
	frappe.msgprint(
		f"Ports {', '.join(str(port) for port in ports)} now allow {', '.join(cidrs) or 'nothing'}."
		+ (f"<br>Opened: {', '.join(opened)}." if opened else "")
		+ (f"<br>Closed: {', '.join(closed)}." if closed else "")
	)
	return {"allowed": cidrs, "opened": opened, "closed": closed}


def _with_machine(rows):
	"""Each row's Machine joined on, read live rather than mirrored onto the server doc, where the
	copy is only as fresh as that doc's last save."""
	if not rows:
		return []
	found = frappe.get_all(
		"Machine",
		filters={"name": ("in", [row["machine"] for row in rows if row.get("machine")])},
		fields=["name", "network", "public_ip", "private_ip"],
	)
	machines = {machine["name"]: machine for machine in found}
	return [{**row, **machines.get(row.get("machine"), {})} for row in rows]


def inference_ingress_cidrs(gateways, agents, network):
	"""Every address outside `network`'s VPC allowed to reach an inference box in it, as /32s. The
	control plane is not a caller — it reaches a box over SSH and a server at its own admin URL.

	Each contributes the address the box will actually SEE it arrive from. A gateway dials the box's
	public IP, so even same-VPC traffic arrives from the public side: every gateway is listed, by its
	public address. An agent in this Network dials privately and the VPC range already covers it. A
	Terminated box is gone, and its address belongs to whoever AWS hands it to next."""
	outside_agents = [agent for agent in agents if agent.get("network") != network]
	return sorted(public_cidrs(gateways) | public_cidrs(outside_agents))


def ingress_server_cidrs(gateways, admin_ranges):
	"""Every address allowed on an Ingress Server box's front ports: its geography's gateways, and
	whoever may call /grove-admin, which shares the port with them. Nothing in its own VPC dials it.

	`admin_ranges` is Grove Settings' Admin Allowed IPs. With no row /grove-admin answers anyone and
	the control plane's own address is not known, so the ports stay open. An IPv6 range is left out:
	no box has an IPv6 address."""
	if not admin_ranges:
		return [ANYWHERE]
	return sorted(public_cidrs(gateways) | {cidr for cidr in admin_ranges if ":" not in cidr})


def public_cidrs(rows):
	"""The public address of each live row, as a /32."""
	return {f"{row['public_ip']}/32" for row in get_live_rows(rows) if row.get("public_ip")}


def get_live_rows(rows):
	return [row for row in rows if row.get("status") != GONE_STATUS]


def parse_security_group_ids(raw):
	return [group.strip() for group in (raw or "").split(",") if group.strip()]
