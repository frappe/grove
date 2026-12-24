# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document


class KeyRotation(Document):
	"""One change of a Grove API Key's secret, written by `GroveAPIKey.rotate`: the hash it had
	before, `creation` is when and `owner` who. The projection reads it: the hash's bucket is
	rebuilt, and the key goes out naming it so a box moves its spend counter along."""


def former_hashes(keys=None):
	"""{key: the hashes it had, oldest first, comma-joined}, every rotated key's when `keys` is None."""
	if keys is not None and not keys:
		return {}
	rows = frappe.get_all(
		"Key Rotation",
		filters=None if keys is None else {"api_key": ("in", keys)},
		fields=["api_key", "key_hash"],
		order_by="creation asc, name asc",
	)
	former = {}
	for row in rows:
		former.setdefault(row.api_key, []).append(row.key_hash)
	# ponytail: every former hash rides every push of the key; send the last few if a key is ever rotated hundreds of times.
	return {key: ",".join(hashes) for key, hashes in former.items()}
