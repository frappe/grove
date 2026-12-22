# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ModelProviderBodyField(Document):
	"""One field the gateway sets on the body of every JSON request to the parent record's fronts
	(child of Model Provider). The parent checks the value and refuses the gateway's own fields."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		add_if_absent: DF.Check
		field: DF.Data
		parent: DF.Data
		parentfield: DF.Data
		parenttype: DF.Data
		value: DF.Data
	# end: auto-generated types
