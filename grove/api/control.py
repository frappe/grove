# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import hmac

import frappe
from frappe import _
from frappe.rate_limiter import rate_limit
from frappe.utils.password import set_encrypted_password

CONTROL_ROLE = "Grove Control"
WEBHOOK_SECRET = "webhook_secret"


@frappe.whitelist(allow_guest=True, methods=["POST"])  # nosemgrep
@rate_limit(limit=5, seconds=60 * 60)
def create_control_client(email: str):
	# the secret should not be stored in the Request Log.
	token = frappe.form_dict.pop("token", None)
	expected = frappe.conf.get("control_secret")

	if not (expected and token) or not hmac.compare_digest(str(token), str(expected)):
		frappe.throw("Invalid Operation", frappe.AuthenticationError)

	return _mint_credential(_create_control_user(email))


@frappe.whitelist()
def create_control_client_key():
	return _mint_credential(frappe.get_doc("User", frappe.session.user))


def _mint_credential(control_user) -> dict:
	"""New secrets, answered once. The webhook secret is an `__Auth` row with no User field:
	Frappe keeps a User's `api_secret` as a hash, which cannot check a signature."""
	api_secret = frappe.generate_hash(length=15)
	webhook_secret = frappe.generate_hash(length=64)
	control_user.api_key = control_user.api_key or frappe.generate_hash(length=15)
	control_user.api_secret = api_secret
	# generate_keys() and a permitted save both need System Manager; the caller is a Guest
	# behind the control secret, or the control user minting its own.
	control_user.save(ignore_permissions=True)
	set_encrypted_password("User", control_user.name, webhook_secret, WEBHOOK_SECRET)

	return {
		"api_key": control_user.api_key,
		"api_secret": api_secret,
		"webhook_secret": webhook_secret,
		"user": control_user.name,
	}


@frappe.whitelist(methods=["POST"])
def set_report_secret(secret: str):
	"""Central hands Grove the `ai` Service's report secret, which signs every usage report."""
	# the secret should not be stored in the Request Log.
	frappe.form_dict.pop("secret", None)
	if not secret:
		frappe.throw(_("A report secret is required."))
	# Grove Control holds no write on Grove Settings; `auth.hook` is the gate.
	set_encrypted_password("Grove Settings", "Grove Settings", secret, "central_report_secret")
	frappe.db.set_single_value("Grove Settings", "central_report_secret", "*" * len(secret))


def _create_control_user(email):
	if frappe.db.exists("User", {"email": email}):
		frappe.throw("Invalid Operation")

	doc = frappe.new_doc("User")
	doc.email = email
	doc.first_name = "Control Client"
	doc.user_type = "Website User"
	doc.send_welcome_email = 0
	doc.enabled = 1
	doc.append("roles", {"role": CONTROL_ROLE})
	doc.insert(ignore_permissions=True)
	return doc
