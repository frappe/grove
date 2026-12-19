# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import ipaddress
import re
import socket
import time

import requests

from grove.infrastructure.cloud_provider.base import CloudClient, CloudClientError, InstanceNotFound

REQUEST_TIMEOUT = 60
MIB_PER_GB = 1024
MILLICORES_PER_VCPU = 1000
MINIMUM_CPU_MILLICORES = 100
MAXIMUM_CPU_MILLICORES = 32_000
AUTO_PUBLIC_IP = "auto"
ANYWHERE = ["0.0.0.0/0", "::/0"]
SSH_PORT = 22
# ponytail: every Atlas host is amd64 today. Read it off the image if arm64 hosts arrive.
CPU_ARCHITECTURE = "amd64"

INSTANCE_STATUS = {"running": "Active", "stopped": "Stopped", "destroyed": "Terminated"}
DEAD_STATES = ("failed", "terminating", "destroyed")

SHAPE = re.compile(r"(\d+(?:\.\d+)?)vcpu-(\d+(?:\.\d+)?)gb")
# vCPUs and GB of memory. Atlas takes any shape, so this is only what a resize offers.
RESIZE_SHAPES = [
	(1, 2),
	(2, 4),
	(2, 8),
	(4, 8),
	(4, 16),
	(8, 16),
	(8, 32),
	(16, 32),
	(16, 64),
	(32, 64),
	(32, 128),
]


class AtlasError(CloudClientError):
	"""Carries the HTTP status as its code."""


def parse_shape(instance_type):
	"""`2vcpu-4gb` → (cpu_millicores, memory_mib). Atlas has no instance types, only a free CPU
	and memory figure, so Grove's instance type on Atlas is the shape itself."""
	match = SHAPE.fullmatch(instance_type or "")
	if not match:
		raise AtlasError(f"'{instance_type}' is not an Atlas shape. Write it like 2vcpu-4gb.")
	cpu_millicores = round(float(match[1]) * MILLICORES_PER_VCPU)
	memory_mib = round(float(match[2]) * MIB_PER_GB)
	if not MINIMUM_CPU_MILLICORES <= cpu_millicores <= MAXIMUM_CPU_MILLICORES:
		raise AtlasError(f"'{instance_type}' is outside what Atlas runs: 0.1 to 32 vCPUs.")
	return cpu_millicores, memory_mib


def format_shape(cpu_millicores, memory_mib):
	return f"{cpu_millicores / MILLICORES_PER_VCPU:g}vcpu-{memory_mib / MIB_PER_GB:g}gb"


def machine_status(atlas_state):
	"""An unknown state leaves the box Pending rather than crashing a sync."""
	return INSTANCE_STATUS.get(atlas_state, "Pending")


def build_firewall(ingress_rules):
	"""Atlas's firewall is the VM's own and allows only what is listed, in both directions. With
	no rules an enabled one would refuse SSH, and a disabled one admits everything."""
	if not ingress_rules:
		raise AtlasError("An Atlas box needs ingress rules: its firewall is its own.")
	return {
		"enabled": True,
		"inbound": [build_firewall_rule(rule) for rule in ingress_rules],
		"outbound": [{"protocol": "any", "cidrs": ANYWHERE}],
	}


def build_firewall_rule(rule):
	ports = str(rule["from_port"])
	if rule["to_port"] != rule["from_port"]:
		ports = f"{rule['from_port']}-{rule['to_port']}"
	return {"protocol": rule["protocol"], "ports": ports, "cidrs": [rule["cidr"]]}


def tenant_network(mesh_address):
	"""The /64 around a mesh address, which holds every VM of the tenant in the region."""
	return str(ipaddress.IPv6Network(f"{mesh_address}/64", strict=False))


def is_port_open(address, port, timeout_sec=5):
	try:
		with socket.create_connection((address, port), timeout=timeout_sec):
			return True
	except OSError:
		return False


def error_message(response):
	"""Atlas's own message with its per-field ones, else the raw body."""
	try:
		error = response.json()["error"]
		fields = "; ".join(f"{field['name']}: {field['message']}" for field in error.get("fields") or [])
		return f"{error['message']} ({fields})" if fields else error["message"]
	except (ValueError, KeyError, TypeError):
		return response.text.strip() or "no message"


class AtlasClient(CloudClient):
	"""One Atlas site as one tenant. A site is one region, so the URL picks it. Atlas has no
	networks, security groups or instance types: a VM carries its own firewall and shape, and
	reaches the tenant's other VMs over the mesh, at the address reported as `private_ip`."""

	def __init__(self, url, token, tenant_id):
		self.url = f"{url.rstrip('/')}/api/atlas"
		self.token = token
		self.tenant_id = tenant_id

	def _request(self, method, path, json_body=None):
		headers = {"Authorization": f"Bearer {self.token}", "X-Tenant-ID": str(self.tenant_id)}
		try:
			response = requests.request(
				method, f"{self.url}{path}", headers=headers, json=json_body, timeout=REQUEST_TIMEOUT
			)
		except requests.RequestException as e:
			raise AtlasError(f"Atlas API error: {e}")
		if not response.ok:
			raise AtlasError(
				f"Atlas {method} {path} → {response.status_code}: {error_message(response)}",
				response.status_code,
			)
		return response.json() if response.content else {}

	def _vm_request(self, method, instance_id, action="", json_body=None):
		"""One call about one VM. Atlas answers 404 for a VM it no longer has."""
		try:
			return self._request(method, f"/virtual-machines/{instance_id}{action}", json_body)
		except AtlasError as e:
			if e.code == 404:
				raise InstanceNotFound(str(e), e.code) from e
			raise

	def run_instance(
		self,
		name,
		instance_type,
		image_id,
		subnet_id,
		security_group_ids,
		root_volume_gb,
		ssh_public_keys="",
		termination_protection=False,
		ingress_rules=(),
	):
		"""`subnet_id` and `security_group_ids` have no meaning here: the firewall goes with the
		VM. A public IPv4 is always asked for, since Grove is outside the mesh and reaches the
		box over it. Atlas answers before the VM boots, so poll_instance_ready."""
		cpu_millicores, memory_mib = parse_shape(instance_type)
		body = {
			"image_id": image_id,
			"cpu_millicores": cpu_millicores,
			"memory_mib": memory_mib,
			"disk_mib": int(root_volume_gb) * MIB_PER_GB,
			"ssh_keys": [key.strip() for key in ssh_public_keys.splitlines() if key.strip()],
			"hostname": name,
			"tags": {"name": name, "managed_by": "grove"},
			"ipv4_internet_access": True,
			"public_ipv4": AUTO_PUBLIC_IP,
			"is_termination_protected": bool(termination_protection),
			"firewall": build_firewall(ingress_rules),
		}
		vm = self._request("POST", "/virtual-machines", body)
		if not vm.get("id"):
			raise AtlasError(f"Atlas returned no VM for {name}")
		return {
			"instance_id": vm["id"],
			"status": "Pending",
			"public_ip": None,
			"private_ip": None,
			"instance_type": instance_type,
			"image_id": image_id,
			"root_volume_id": vm["id"],
		}

	def get_instance(self, instance_id):
		return self._parse_instance(self._vm_request("GET", instance_id))

	def get_volume_gb(self, volume_id):
		"""An Atlas VM's one disk is its own, so its volume id is the VM's."""
		if not volume_id:
			return 0
		return self._vm_request("GET", volume_id)["disk"]["size_mib"] // MIB_PER_GB

	def get_instance_type_info(self, instance_type):
		cpu_millicores, memory_mib = parse_shape(instance_type)
		vcpus = cpu_millicores / MILLICORES_PER_VCPU
		return {
			"instance_type": instance_type,
			"instance_store": {"disks": 0, "total_gb": 0},
			"gpus": [],
			"is_bare_metal": False,
			"cpu_architecture": CPU_ARCHITECTURE,
			"vcpus": int(vcpus) if vcpus.is_integer() else vcpus,
			"memory_mb": memory_mib,
		}

	def list_instance_types(self, cpu_architecture, availability_zone=""):
		if cpu_architecture != CPU_ARCHITECTURE:
			return []
		return [
			self.get_instance_type_info(format_shape(vcpus * MILLICORES_PER_VCPU, memory_gb * MIB_PER_GB))
			for vcpus, memory_gb in RESIZE_SHAPES
		]

	def get_image_info(self, image_id):
		"""Refuses an image Atlas cannot boot yet, or any more."""
		image = self._request("GET", f"/images/{image_id}")
		if image.get("status") != "available":
			raise AtlasError(f"Atlas image {image_id} is {image.get('status')}, not available.")
		return {"root_device_name": "", "cpu_architecture": image.get("architecture") or ""}

	def poll_instance_ready(self, instance_id, timeout_sec=900, poll_interval_sec=10):
		"""Atlas reports running before the guest has booted, so the box counts only once sshd
		answers on its public address."""
		start = time.time()
		while time.time() - start < timeout_sec:
			vm = self._vm_request("GET", instance_id)
			state = vm.get("current_state")
			if state in DEAD_STATES:
				raise AtlasError(
					f"Instance {instance_id} went {state} while starting: "
					f"{vm.get('error') or 'no reason given'}"
				)
			instance = self._parse_instance(vm)
			if (
				state == "running"
				and instance["public_ip"]
				and instance["private_ip"]
				and is_port_open(instance["public_ip"], SSH_PORT)
			):
				self.admit_tenant_network(vm)
				return instance
			time.sleep(poll_interval_sec)
		raise AtlasError(f"Instance {instance_id} was not reachable within {timeout_sec}s")

	def admit_tenant_network(self, vm):
		"""Open the box to its own tenant's /64, the counterpart of a VPC range: every VM in it
		is Grove's. Read off the mesh address, which a VM has only once it runs, so it cannot go
		with the create call. Atlas replaces the whole inbound list."""
		network = vm["network"]
		cidr = tenant_network(network["mesh_ipv6"])
		inbound = (network.get("firewall") or {}).get("inbound") or []
		if any(cidr in rule["cidrs"] for rule in inbound):
			return
		self._vm_request(
			"PATCH",
			vm["id"],
			"/network",
			{"firewall": {"inbound": [*inbound, {"protocol": "any", "cidrs": [cidr]}]}},
		)

	def resize_root_volume(self, instance_id, size_gb, timeout_sec=600, poll_interval_sec=10):
		"""Atlas grows the disk under a running VM and answers before it has."""
		disk_mib = int(size_gb) * MIB_PER_GB
		self._vm_request("PATCH", instance_id, "/disk", {"disk_mib": disk_mib})
		start = time.time()
		while time.time() - start < timeout_sec:
			if self._vm_request("GET", instance_id)["disk"]["size_mib"] >= disk_mib:
				return int(size_gb)
			time.sleep(poll_interval_sec)
		raise AtlasError(f"Instance {instance_id}'s disk was still growing after {timeout_sec}s")

	def stop_instance(self, instance_id):
		self._vm_request("POST", instance_id, "/actions/stop")
		return True

	def start_instance(self, instance_id):
		self._vm_request("POST", instance_id, "/actions/start")
		return True

	def set_instance_type(self, instance_id, instance_type):
		cpu_millicores, memory_mib = parse_shape(instance_type)
		self._vm_request(
			"POST",
			instance_id,
			"/actions/resize",
			{"cpu_millicores": cpu_millicores, "memory_mib": memory_mib},
		)
		return True

	def terminate_instance(self, instance_id):
		self._vm_request("DELETE", instance_id)
		return True

	def set_termination_protection(self, instance_id, enabled):
		self._vm_request("PATCH", instance_id, "/termination-protection", {"enabled": bool(enabled)})
		return True

	def is_termination_protected(self, instance_id):
		return bool(self._vm_request("GET", instance_id).get("is_termination_protected"))

	def allocate_static_ip(self, instance_id):
		"""ponytail: not built. An Atlas address stays with its VM until it is detached, so a
		stop does not lose it. Reserve the allocation (PUT /public-ips/{id}/reserve) if one must
		outlive its VM."""
		raise AtlasError("Static IPs are not supported on Atlas.")

	def release_static_ip(self, allocation_id):
		raise AtlasError("Static IPs are not supported on Atlas.")

	def create_network(self, name, cidr_block, subnet_cidr_block, availability_zone=""):
		raise AtlasError("Atlas has no networks: its VMs share the tenant's mesh.")

	def create_security_group(self, name, description, vpc_id):
		raise AtlasError("Atlas has no security groups: each VM carries its own firewall.")

	def authorize_ingress(self, security_group_id, rules):
		raise AtlasError("Atlas has no security groups: each VM carries its own firewall.")

	def revoke_ingress(self, security_group_id, rules):
		raise AtlasError("Atlas has no security groups: each VM carries its own firewall.")

	def sync_ingress(self, security_group_id, port, cidrs):
		raise AtlasError("Atlas has no security groups: each VM carries its own firewall.")

	@staticmethod
	def _parse_instance(vm):
		network, compute = vm["network"], vm["compute"]
		return {
			"instance_id": vm["id"],
			"status": machine_status(vm.get("current_state")),
			"public_ip": network.get("public_ipv4"),
			"private_ip": network.get("mesh_ipv6"),
			"instance_type": format_shape(compute["cpu_millicores"], compute["memory_mib"]),
			"image_id": vm.get("image_id"),
			"root_volume_id": vm["id"],
		}
