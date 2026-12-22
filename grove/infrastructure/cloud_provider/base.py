# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from abc import ABC, abstractmethod

import frappe


class CloudClientError(Exception):
	"""Carries the provider's own error code, so a caller can tell "the instance is gone" from a
	credential or quota failure without knowing which provider it is talking to."""

	def __init__(self, message, code=None):
		super().__init__(message)
		self.code = code


class InstanceNotFound(CloudClientError):
	"""The provider no longer has the instance."""


class CloudClient(ABC):
	"""One cloud account in one region."""

	@abstractmethod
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
		"""Launch one instance, tagged with the Machine's name and authorised for the given SSH
		public keys however this provider injects them. `ingress_rules` are for a provider that
		firewalls each instance; one with security groups ignores them. See get_instance for the
		shape."""

	@abstractmethod
	def get_instance(self, instance_id):
		"""Fetch one instance → {instance_id, status, public_ip, private_ip, instance_type,
		image_id, root_volume_id}. status is already Grove's own vocabulary — callers never see a
		provider's raw state. The launch facts let Sync backfill a Machine registered by hand."""

	@abstractmethod
	def get_volume_gb(self, volume_id):
		"""One volume's size in GB, 0 when `volume_id` is empty."""

	@abstractmethod
	def get_instance_type_info(self, instance_type):
		"""This instance type's facts in Grove's own shape: {instance_type, instance_store, gpus,
		is_bare_metal, cpu_architecture, vcpus, memory_mb}. The architecture is in DOCKER's
		vocabulary, not the provider's, because that is what an Engine Image is matched against."""

	@abstractmethod
	def list_instance_types(self, cpu_architecture, availability_zone=""):
		"""The types a Grove image can move onto — `cpu_architecture`, virtualised, current
		generation, offered in `availability_zone` when given — each in get_instance_type_info's
		shape, smallest first."""

	@abstractmethod
	def get_image_info(self, image_id):
		"""What launching from this machine image has to agree with: {root_device_name,
		cpu_architecture}."""

	@abstractmethod
	def poll_instance_ready(self, instance_id, timeout_sec=900, poll_interval_sec=10):
		"""Poll until the instance is REACHABLE, not merely running: a provider reports running
		well before the OS answers, and on bare metal that gap is twenty minutes wide."""

	@abstractmethod
	def resize_root_volume(self, instance_id, size_gb, timeout_sec=600, poll_interval_sec=10):
		"""Grow the root volume, returning once the new size is visible to the OS. Growing only.
		The filesystem on top is the box's job, via the grow_root playbook."""

	@abstractmethod
	def stop_instance(self, instance_id):
		"""Durable storage survives; ephemeral local storage does not."""

	@abstractmethod
	def start_instance(self, instance_id):
		"""Start a stopped instance."""

	@abstractmethod
	def set_instance_type(self, instance_id, instance_type):
		"""Change a STOPPED instance's type. The disk and addresses stay; the box boots on the
		new hardware at its next start."""

	@abstractmethod
	def terminate_instance(self, instance_id):
		"""Destroy the instance and its durable storage."""

	@abstractmethod
	def set_termination_protection(self, instance_id, enabled):
		"""Lock or unlock the instance against terminate at the provider, console included."""

	@abstractmethod
	def is_termination_protected(self, instance_id):
		"""Whether the provider will refuse to terminate this instance right now."""

	@abstractmethod
	def allocate_static_ip(self, instance_id):
		"""Give the instance an address that survives a stop. Returns {public_ip,
		allocation_id} — the id is what releases it later."""

	@abstractmethod
	def release_static_ip(self, allocation_id):
		"""Hand a static IP back, detaching it first if it is still attached. Providers bill for
		one while it is allocated, so this runs before the instance it belongs to is destroyed."""

	@abstractmethod
	def create_network(self, name, cidr_block, subnet_cidr_block, availability_zone=""):
		"""Create a VPC with one public subnet — its own Internet Gateway and a route to it.
		A blank availability_zone lets the provider pick one. Returns {vpc_id, subnet_id,
		internet_gateway_id, route_table_id, availability_zone}."""

	@abstractmethod
	def create_security_group(self, name, description, vpc_id):
		"""Create a network security group. Returns its id, with no ingress rules yet."""

	@abstractmethod
	def authorize_ingress(self, security_group_id, rules):
		"""Open the given ingress rules on an existing security group."""

	@abstractmethod
	def revoke_ingress(self, security_group_id, rules):
		"""Close the given ingress rules on an existing security group."""

	@abstractmethod
	def sync_ingress(self, security_group_id, port, cidrs):
		"""Make this port's ingress on the group exactly `cidrs`, leaving every other port
		untouched. Returns {opened, closed} — the sources that changed."""


def build_cloud_client(provider_type, access_key_id, secret_access_key, region):
	"""Add a provider by adding one entry here — Machine and Network never change."""
	from grove.infrastructure.cloud_provider.aws import EC2Client

	clients = {"aws": EC2Client}
	cls = clients.get(provider_type)
	if not cls:
		frappe.throw(f"No client for provider type '{provider_type}'.")

	return cls(access_key_id, secret_access_key, region)
