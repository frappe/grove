# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt
"""Route53 records for a named fleet box. Customer traffic resolves through ONE multivalue A set at
`api.<zone>`: one row per GATEWAY, each a single value with its own health check, and up to eight
healthy ones are returned. With every row unhealthy Route53 still answers, so the last gateway is never
dropped from DNS. Each box also gets a plain A record at its own name.

An ingress gets only its own name — it is addressed by the gateway's route table, not by DNS, and a
gateway ejects one that stops answering: DNS cannot tell a broken ingress from a model with nowhere to
go behind it.

Deliberately NOT a CloudClient: that contract is one account in one REGION, and Route53 is global."""

from grove.infrastructure.cloud_provider.base import CloudClientError

TTL = 60
NAME_TTL = 300

HEALTH_CHECK_INTERVAL = 30
HEALTH_CHECK_FAILURES = 2

# Grove's own code for a zone the account does not hold; AWS answers the listing with no error.
NO_ZONE = "NoSuchHostedZone"


class Route53Error(CloudClientError):
	"""Carries AWS's own error code: deleting a record already gone is InvalidChangeBatch, not an
	outage."""


class Route53Client:
	"""One AWS account's public DNS. boto3 on first use, like EC2Client."""

	def __init__(self, access_key_id, secret_access_key):
		import boto3

		self.route53 = boto3.client(
			"route53",
			aws_access_key_id=access_key_id,
			aws_secret_access_key=secret_access_key,
			region_name="us-east-1",
		)
		self._zone_ids = {}

	def get_hosted_zone_id(self, zone):
		"""Memoised per client. Looked up by name rather than configured: a wrong id fails as
		"record not found" long after the save. Private zones are skipped — an account holds
		both."""
		if zone in self._zone_ids:
			return self._zone_ids[zone]
		response = self._call(self.route53.list_hosted_zones_by_name, DNSName=zone, MaxItems="10")
		for hosted_zone in response.get("HostedZones") or []:
			if (
				hosted_zone["Name"].rstrip(".") == zone.rstrip(".")
				and not hosted_zone["Config"]["PrivateZone"]
			):
				self._zone_ids[zone] = hosted_zone["Id"].split("/")[-1]
				return self._zone_ids[zone]
		raise Route53Error(f"No public Route53 hosted zone for '{zone}' in this account.", NO_ZONE)

	def upsert_gateway_records(self, zone, hostname, gateway_host, public_ip, identifier, health_check_id):
		"""Both records a gateway needs, in one change batch so a box is never half in DNS."""
		row = gateway_row(gateway_host, public_ip, identifier, health_check_id)
		return self._submit(
			zone,
			f"Grove UPSERT {identifier}",
			[
				*self.get_other_policy_deletes(zone, gateway_host, identifier, row),
				{"Action": "UPSERT", "ResourceRecordSet": a_record(hostname, public_ip)},
				{"Action": "UPSERT", "ResourceRecordSet": row},
			],
		)

	def delete_gateway_records(self, zone, hostname, gateway_host, public_ip, identifier, health_check_id):
		"""Both records on the way out. A DELETE must repeat the record EXACTLY as created — value,
		TTL, routing policy, health check — which is why this takes the upsert's arguments. A row
		left in a live set is a black hole for whoever resolves to it."""
		return self._submit(
			zone,
			f"Grove DELETE {identifier}",
			[
				{"Action": "DELETE", "ResourceRecordSet": a_record(hostname, public_ip)},
				{
					"Action": "DELETE",
					"ResourceRecordSet": gateway_row(gateway_host, public_ip, identifier, health_check_id),
				},
			],
		)

	def get_other_policy_deletes(self, zone, gateway_host, identifier, row):
		"""This box's row at the shared name under another routing policy, as DELETEs, because
		Route53 will not UPSERT one policy into another. Verbatim as listed, and in the write's own
		batch: a batch of their own would leave the name empty in between, and resolvers cache that
		NXDOMAIN for the zone's negative TTL."""
		return [
			{"Action": "DELETE", "ResourceRecordSet": record}
			for record in self.find_record_sets(zone, gateway_host)
			if record.get("SetIdentifier") == identifier
			and record.get("Type") == "A"
			and not same_routing_policy(record, row)
		]

	def upsert_ingress_records(self, zone, hostname, public_ip, identifier):
		"""UPSERT, so a box that came back on a new address is corrected by running it again."""
		return self._submit(
			zone,
			f"Grove UPSERT {identifier}",
			[{"Action": "UPSERT", "ResourceRecordSet": a_record(hostname, public_ip)}],
		)

	def delete_ingress_records(self, zone, hostname, public_ip, identifier):
		return self._submit(
			zone,
			f"Grove DELETE {identifier}",
			[{"Action": "DELETE", "ResourceRecordSet": a_record(hostname, public_ip)}],
		)

	def replace_gateway_rows(self, zone, gateway_host, rows):
		"""The multivalue set at `gateway_host` made to be `rows`, in one change batch so the name is
		never empty. A listed row nobody wants, or one under another routing policy, is deleted
		verbatim; that is also what clears a row written under a doc name since renamed."""
		wanted = {row["SetIdentifier"]: row for row in rows}

		def is_kept(record):
			row = wanted.get(record.get("SetIdentifier"))
			return bool(row) and same_routing_policy(record, row)

		changes = [
			{"Action": "DELETE", "ResourceRecordSet": record}
			for record in self.find_record_sets(zone, gateway_host)
			if record.get("Type") == "A" and not is_kept(record)
		]
		changes += [{"Action": "UPSERT", "ResourceRecordSet": row} for row in rows]
		return self._submit(zone, f"Grove REPLACE {gateway_host}", changes) if changes else None

	def delete_records_at(self, zone, names):
		"""Every A set listed at `names`, deleted verbatim as listed: a DELETE has to repeat the
		record exactly, and one written before a rename or an address change cannot be rebuilt
		here. Nothing listed, nothing sent."""
		changes = [
			{"Action": "DELETE", "ResourceRecordSet": record}
			for name in names
			for record in self.find_record_sets(zone, name)
			if record.get("Type") == "A"
		]
		return self._submit(zone, f"Grove DELETE {len(changes)} records", changes) if changes else None

	def find_record_sets(self, zone, name):
		"""The listing starts at this name and is sorted, so one page holds them all."""
		response = self._call(
			self.route53.list_resource_record_sets,
			HostedZoneId=self.get_hosted_zone_id(zone),
			StartRecordName=name,
			MaxItems="100",
		)
		return [
			record
			for record in response.get("ResourceRecordSets") or []
			if record.get("Name", "").rstrip(".") == name.rstrip(".")
		]

	def _submit(self, zone, comment, changes):
		response = self._call(
			self.route53.change_resource_record_sets,
			HostedZoneId=self.get_hosted_zone_id(zone),
			ChangeBatch={"Comment": comment, "Changes": changes},
		)
		return (response.get("ChangeInfo") or {}).get("Id", "")

	def create_endpoint_health_check(self, public_ip, hostname, caller_reference):
		"""Answered by pathway itself. HTTP on :80 because the plaintext listener serves /healthz
		outright rather than redirecting, and HTTPS is priced and buys nothing here."""
		config = {
			"IPAddress": public_ip,
			"Port": 80,
			"Type": "HTTP",
			"ResourcePath": "/healthz",
			"RequestInterval": HEALTH_CHECK_INTERVAL,
			"FailureThreshold": HEALTH_CHECK_FAILURES,
		}
		if hostname:
			config["FullyQualifiedDomainName"] = hostname
		return self._create_health_check(caller_reference, config)

	def update_health_check(self, health_check_id, public_ip, hostname):
		"""A box back from a stop on a new IP, or moved under a new zone, keeps its check, which
		would otherwise go on probing the old address under the old name. The failure count goes
		along, so a check made under an older one follows the constant."""
		fields = {
			"HealthCheckId": health_check_id,
			"IPAddress": public_ip,
			"FailureThreshold": HEALTH_CHECK_FAILURES,
		}
		if hostname:
			fields["FullyQualifiedDomainName"] = hostname
		self._call(self.route53.update_health_check, **fields)

	def delete_health_check(self, health_check_id):
		"""One already gone is not worth blocking a teardown over. A check a record still names is
		REFUSED, which is why the rows come off first."""
		try:
			self._call(self.route53.delete_health_check, HealthCheckId=health_check_id)
		except Route53Error as e:
			if e.code != "NoSuchHealthCheck":
				raise

	def _create_health_check(self, caller_reference, config):
		"""Create, or recover the one this reference already made: a crash between the create and
		the db_set orphans a check that costs money, and the retry would fail forever on the
		duplicate reference."""
		try:
			response = self._call(
				self.route53.create_health_check, CallerReference=caller_reference, HealthCheckConfig=config
			)
		except Route53Error as e:
			if e.code != "HealthCheckAlreadyExists":
				raise
			return self.find_health_check(caller_reference)
		return response["HealthCheck"]["Id"]

	def find_health_check(self, caller_reference):
		"""Route53 has no lookup by reference, so this is a paginated scan. Only reached when
		recovering from a crash mid-create."""
		for page in self.route53.get_paginator("list_health_checks").paginate():
			for check in page.get("HealthChecks") or []:
				if check.get("CallerReference") == caller_reference:
					return check["Id"]
		return None

	@staticmethod
	def _call(operation, **kwargs):
		"""AWS names the exact record it rejected, so the message is worth surfacing whole."""
		from botocore.exceptions import BotoCoreError, ClientError

		try:
			return operation(**kwargs)
		except ClientError as e:
			raise Route53Error(str(e), (e.response.get("Error") or {}).get("Code"))
		except BotoCoreError as e:
			raise Route53Error(f"AWS API error: {e}")


def same_routing_policy(record, row):
	"""Route53 will not UPSERT one policy into another, so a row that says no here has to be deleted
	and written again."""
	return bool(record.get("MultiValueAnswer")) == bool(row.get("MultiValueAnswer")) and record.get(
		"Region"
	) == row.get("Region")


def a_record(name, public_ip):
	return {"Name": name, "Type": "A", "TTL": NAME_TTL, "ResourceRecords": [{"Value": public_ip}]}


def gateway_row(gateway_host, public_ip, identifier, health_check_id):
	"""One gateway's row in the shared multivalue set. One value and one check per row is what lets
	Route53 drop this box alone out of the answer."""
	row = {
		**a_record(gateway_host, public_ip),
		"TTL": TTL,
		"SetIdentifier": identifier,
		"MultiValueAnswer": True,
	}
	if health_check_id:
		row["HealthCheckId"] = health_check_id
	return row
