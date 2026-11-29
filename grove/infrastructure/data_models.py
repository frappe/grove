from typing import NamedTuple


class PlayResult(NamedTuple):
	play_name: str
	rc: int

	@property
	def ok(self) -> bool:
		return self.rc == 0
