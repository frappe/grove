# Copyright (c) 2026, Frappe and contributors
# For license information, please see license.txt

from grove.infrastructure.jobs.geography_endpoint_move import GeographyEndpointMoveJob
from grove.infrastructure.jobs.server_resize import ServerResizeJob

# A Grove Job's `job_type` → the class that holds its steps. A new job type is a module beside
# this one and a line here.
JOB_TYPES = {
	"Geography Endpoint Move": GeographyEndpointMoveJob,
	"Server Resize": ServerResizeJob,
}
