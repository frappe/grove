import frappe

from grove.infrastructure.ansible import AnsibleHost
from grove.infrastructure.doctype.geography.geography import get_fleet_zone
from grove.naming import GeneratedName, rezone, short_name
from grove.utils import validate_label_name


class Server(GeneratedName, AnsibleHost):
	def get_generated_name(self):
		return self.machine

	def autoname(self):
		super().autoname()
		validate_label_name(self.doctype, self.short_name)
		if self.short_name != self.name and self.name != f"{self.short_name}.{self.fleet_zone}":
			frappe.throw(
				f"{self.doctype} name '{self.name}' must be one label, or one label under its "
				f"Geography's zone ('{self.fleet_zone or 'none set'}')."
			)

	@property
	def short_name(self):
		return short_name(self.name)

	@property
	def fleet_zone(self):
		return get_fleet_zone(self.geography)

	def rename_to_zone(self, former_zone):
		"""A Geography Endpoint Move's first half for this box: Machine and server off `former_zone`
		and onto the Geography's; a one-label name stays. rename_doc carries every Link to them.
		→ the server doc as it is now named."""
		zone = self.fleet_zone
		for doctype, name in (("Machine", self.machine), (self.doctype, self.name)):
			if (renamed := rezone(name, former_zone, zone)) != name:
				frappe.rename_doc(doctype, name, renamed)
		return frappe.get_doc(self.doctype, rezone(self.name, former_zone, zone))

	def move_records(self, former_zone, **play_reference):
		"""The second half, once renamed: whatever holds this box's name follows it. Nothing here:
		a box reached by address has no record. → the play, if one ran."""

	@property
	def archive_blockers(self):
		return []

	@frappe.whitelist()
	def archive(self):
		if blockers := self.archive_blockers:
			frappe.throw("<br>".join(blockers), title=f"{self.name} cannot be archived")

		machine = frappe.get_doc("Machine", self.machine) if self.machine else None
		if machine and machine.cloud_provider:
			machine.terminate()
		self.reload()
		if self.status != "Terminated":
			self.status = "Terminated"
			self.save()

		frappe.msgprint(f"Archiving {self.name}.", alert=True)
