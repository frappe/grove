# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class KeyRotation(Document):
	"""One change of a Grove API Key's secret, written by `GroveAPIKey.rotate`: the hash it had
	before, `creation` is when and `owner` who. The projection reads it: the hash's bucket is
	rebuilt, so a box drops the record of the old secret."""
