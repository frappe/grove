# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import json
import re

import bcrypt
import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import cint, get_url

# The SD token rides in a query string: URL-unreserved characters only.
SD_TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._~-]{16,}$")
GO_DURATION_PATTERN = re.compile(r"^(0|([0-9]{1,5}(\.[0-9]{1,3})?(ns|us|µs|ms|s|m|h))+)$")


def verify_scrape_password(password: str, stored: str) -> bool:
	"""False for anything unreadable — a hash from the older sha256-crypt scheme lands here and is
	simply replaced."""
	if not stored:
		return False
	try:
		return bcrypt.checkpw(password.encode(), stored.encode())
	except ValueError:
		return False


class GroveSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from grove.grove.doctype.allowed_ip.allowed_ip import AllowedIP

		acme_email: DF.Data | None
		admin_allowed_ips: DF.Table[AllowedIP]
		central_report_secret: DF.Password | None
		central_token: DF.Password | None
		central_url: DF.Data | None
		dns_provider: DF.Link | None
		monitoring_extra_labels: DF.SmallText | None
		pathway_repo: DF.Data | None
		pause_usage_report: DF.Check
		pod_geography: DF.Link | None
		realtime_max_duration: DF.Data | None
		report_resend_days: DF.Int
		scrape_password: DF.Password | None
		scrape_password_hash: DF.Data | None
		sd_token: DF.Password | None
		synthetic_session_ttl: DF.Data | None
		upstream_keepalive_timeout: DF.Data | None
		usage_retention: DF.Data | None
		weights_bucket: DF.Data | None
		weights_s3_access_key_id: DF.Data | None
		weights_s3_region: DF.Data | None
		weights_s3_secret_access_key: DF.Password | None
		weights_s3_write_access_key_id: DF.Data | None
		weights_s3_write_secret_access_key: DF.Password | None
	# end: auto-generated types

	def validate(self):
		self.validate_sd_token()
		self.validate_report_resend_days()
		self.validate_realtime_max_duration()
		self.set_scrape_password_hash()
		for row in self.admin_allowed_ips:
			row.set_cidr_range()
		if self.monitoring_extra_labels:
			try:
				labels = json.loads(self.monitoring_extra_labels)
			except json.JSONDecodeError as e:
				frappe.throw(f"Extra Labels is not valid JSON: {e}")
			if not isinstance(labels, dict):
				frappe.throw('Extra Labels must be a JSON object, e.g. {"env": "prod"}.')

	def validate_sd_token(self):
		"""The only guard on an endpoint that returns the fleet's inventory. Checked as it is set:
		a site holding an older token keeps saving until someone replaces it."""
		token = self.get_password("sd_token", raise_exception=False) or ""
		if token and self.has_value_changed("sd_token") and not SD_TOKEN_PATTERN.match(token):
			frappe.throw(
				"Service Discovery Token must be at least 16 characters of letters, digits, "
				"'-', '_', '.' or '~'. Generate one with: openssl rand -hex 32"
			)

	def validate_report_resend_days(self):
		self.report_resend_days = self.resend_days
		if self.report_resend_days < 1:
			frappe.throw(_("Resend Days must be at least 1: every report sends today again."))

	def validate_realtime_max_duration(self):
		raw = (self.realtime_max_duration or "").strip()
		self.realtime_max_duration = raw
		if raw and not GO_DURATION_PATTERN.fullmatch(raw):
			frappe.throw(_("Realtime Max Duration must be a non-negative Go duration (e.g. 0, 30m, 1h)."))

	@property
	def resend_days(self):
		"""Resend Days, or its default on a site that has never stored one."""
		if self.report_resend_days in (None, ""):
			return cint(self.meta.get_field("report_resend_days").default)
		return self.report_resend_days

	def get_unset_field_problems(self, fields):
		"""Each of `fields` left blank, named."""
		return [
			f"Set {self.meta.get_label(field)} in Grove Settings."
			for field in fields
			if not self.is_field_set(field)
		]

	def is_field_set(self, field):
		if self.meta.get_field(field).fieldtype == "Password":
			return bool(self.get_password(field, raise_exception=False))
		return bool(self.get(field))

	def set_scrape_password_hash(self):
		"""The hash each box writes into its htpasswd file, derived here so the password never reaches a
		box or an Ansible argv. bcrypt because three things verify this one file — the gateway's Go
		process, the nginx fronting every inference box, and anything else reading an htpasswd — and
		it is the only format all three accept. Recomputed only when the password CHANGES: bcrypt salts
		randomly, so hashing every save would rewrite the file on every box and reload nginx for nothing."""
		password = self.get_password("scrape_password", raise_exception=False) or ""
		if len(password.encode()) > 72:
			frappe.throw("Scrape Password must be at most 72 bytes — bcrypt ignores anything beyond it.")

		stored = self.scrape_password_hash or ""
		if not password:
			self.scrape_password_hash = ""
		elif not verify_scrape_password(password, stored):
			self.scrape_password_hash = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

	@property
	def monitoring_variables(self):
		"""The fleet-wide half of a Monitoring Agent's vars. What identifies ONE agent — its token,
		its intervals — comes from its own doc, and where it pushes from its Region."""
		return {
			"monitoring_extra_labels": json.loads(self.monitoring_extra_labels or "{}"),
			"monitoring_sd_url": f"{get_url()}/api/method/grove.monitoring.targets",
			"monitoring_sd_token": self.get_password("sd_token", raise_exception=False) or "",
			"monitoring_scrape_password": self.get_password("scrape_password", raise_exception=False) or "",
		}

	@property
	def gateway_variables(self):
		"""Ansible vars for the gateway's config.json — the half that is re-read on a signal rather
		than requiring a restart. Tuning only. Identity and secrets go to agent.env instead, and
		nothing appears in both, so there is never a question of which won. `synthetic_session_ttl`
		is stored as a bare "0" here, which Go reads as a zero duration. `usage_retention`,
		`upstream_keepalive_timeout` and `realtime_max_duration` blank keep the gateway's own default."""
		return {
			"synthetic_session_ttl": self.synthetic_session_ttl or "0",
			"usage_retention": self.usage_retention or "",
			"upstream_keepalive_timeout": self.upstream_keepalive_timeout or "",
			"realtime_max_duration": self.realtime_max_duration or "",
		}

	@property
	def admin_variables(self):
		"""Ansible vars for agent.env: where a box's /grove-admin may be called from, as the comma
		list pathway reads. Blank is anywhere."""
		return {"admin_allowed_ips": ",".join(sorted({row.ip_range for row in self.admin_allowed_ips}))}

	@property
	def weights_s3_engine_environment(self):
		"""Env for an engine that touches the weights bucket: read-only keys plus the streamer
		tuning AWS benchmarks best (4 GB chunks). Empty when the bucket isn't configured."""
		if not (self.weights_bucket and self.weights_s3_access_key_id):
			return {}
		return {
			"AWS_ACCESS_KEY_ID": self.weights_s3_access_key_id,
			"AWS_SECRET_ACCESS_KEY": self.get_password("weights_s3_secret_access_key", raise_exception=False)
			or "",
			"AWS_DEFAULT_REGION": self.weights_s3_region or "",
			"RUNAI_STREAMER_CHUNK_BYTESIZE": "4294967296",
			"RUNAI_STREAMER_S3_REQUEST_TIMEOUT_MS": "3000",
			"RUNAI_STREAMER_S3_LOW_SPEED_LIMIT": "1048576",
		}

	@property
	def weights_s3_write_environment(self):
		"""Env for the mirror job — the pair that may write under models/*."""
		if not (self.weights_bucket and self.weights_s3_write_access_key_id):
			return {}
		return {
			"AWS_ACCESS_KEY_ID": self.weights_s3_write_access_key_id,
			"AWS_SECRET_ACCESS_KEY": self.get_password(
				"weights_s3_write_secret_access_key", raise_exception=False
			)
			or "",
			"AWS_DEFAULT_REGION": self.weights_s3_region or "",
		}

	@property
	def scrape_auth_variables(self):
		"""Ansible vars every BOX needs to put its exporters behind basic auth. The hash, never
		the password: a box verifies a credential, it never presents one. No username here. It is a
		constant on both sides — `scrape_username` in the grove_https role writes the htpasswd,
		`monitoring_scrape_username` in the vmagent role presents it — and a settable one only added
		a way for the two to disagree."""
		return {"scrape_password_hash": self.scrape_password_hash or ""}
