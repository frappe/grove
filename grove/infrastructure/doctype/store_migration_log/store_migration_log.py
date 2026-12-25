# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class StoreMigrationLog(Document):
	"""One one-off migration a pathway binary ran on a Gateway Store, written by a Pathway Update
	with Run Migrations: `creation` is when. A record only: nothing reads it to decide what runs."""
