frappe.ui.form.on("Grove Job", {
	// What the form says is the job type's own: see `onload` in grove_job.py.
	refresh(frm) {
		const { intro, start_message, is_resumable } = frm.doc.__onload || {};
		if (frm.doc.status === "Pending") {
			if (intro) frm.set_intro(intro, "orange");
			frm.add_custom_button(__("Start"), () =>
				grove.confirm_call(frm, start_message, "start")
			).addClass("btn-primary");
		}
		if (frm.doc.status === "Failure" && is_resumable) {
			frm.add_custom_button(__("Continue"), () =>
				grove.confirm_call(frm, __("Run the failed step again and carry on?"), "resume")
			).addClass("btn-primary");
		}
	},
});
