"""Entry point: the Grove workbook as JSON on stdout. `apply.py` upserts it into Insights."""

import argparse
import json

from grove_dashboard import add_grove_dashboard
from workbook import Workbook

DATA_SOURCE = "mumbai_telemetry"
TIME_ZONE = "Asia/Kolkata"


def build(data_source: str = DATA_SOURCE, time_zone: str = TIME_ZONE) -> Workbook:
	workbook = Workbook("Grove", data_source, time_zone)
	add_grove_dashboard(workbook)
	return workbook


if __name__ == "__main__":
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument(
		"--data-source", default=DATA_SOURCE, help="the Insights data source of the Region's datum"
	)
	parser.add_argument(
		"--time-zone", default=TIME_ZONE, help="the Insights site's time zone (System Settings)"
	)
	args = parser.parse_args()
	print(json.dumps(build(args.data_source, args.time_zone).export(), indent=1))
