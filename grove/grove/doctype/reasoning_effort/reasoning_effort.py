# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from frappe.model.document import Document


class ReasoningEffort(Document):
	"""One `reasoning_effort` word a model may take (`none`, `low`, `xhigh`), named as a caller sends
	it. Seeded from the catalog."""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		description: DF.SmallText | None
		rank: DF.Int
	# end: auto-generated types

	pass
