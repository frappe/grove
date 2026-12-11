"""A Geography's Endpoint and Fleet Zone live on its Endpoints table now, as the primary row. Each
Geography saved before the table gets that row from its two columns, which are no longer read."""

import frappe


def execute():
	if not frappe.db.has_column("Geography", "endpoint"):
		return
	rows = frappe.db.sql(
		"""select name, endpoint, fleet_zone from `tabGeography`
		where name not in (select parent from `tabGeography Endpoint` where is_primary = 1)""",
		as_dict=True,
	)
	for row in rows:
		if row.fleet_zone and not row.endpoint:
			frappe.throw(
				f"Geography {row.name} has the Fleet Zone {row.fleet_zone} and no Endpoint, which a row "
				"cannot hold — set its Endpoint, then migrate again."
			)
		if not row.endpoint:
			continue
		geography = frappe.get_doc("Geography", row.name)
		geography.append(
			"endpoints", {"endpoint": row.endpoint, "hosted_zone": row.fleet_zone, "is_primary": 1}
		)
		geography.save()
