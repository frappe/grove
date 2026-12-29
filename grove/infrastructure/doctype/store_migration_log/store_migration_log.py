# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class StoreMigrationLog(Document):
	"""One run of a one-off patch a pathway binary ships, on a Gateway Store: Running from before
	the box is asked, then Success with what the box said it did or Failure with why. Written by a
	Pathway Update with Run Migrations, which reads it too: a patch with a Success here is not run
	on that store again. `creation` is when the box was asked."""
