import frappe

# What the one patch pathway shipped before a log named its patch answers.
CARRY_SPEND_SAID = "spend carried under the key prefix for %"


def execute():
	"""A log from before it named its patch was written only once the box had answered: each is a
	Success of carry_spend, the one patch there was, so its store is not asked for it again."""
	log = frappe.qb.DocType("Store Migration Log")
	(
		frappe.qb.update(log)
		.set(log.patch, "carry_spend")
		.set(log.status, "Success")
		.set(log.ended_at, log.creation)
		.where(log.patch.isnull() & log.migration.like(CARRY_SPEND_SAID))
		.run()
	)
