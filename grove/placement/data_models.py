from dataclasses import dataclass


@dataclass(frozen=True)
class BoxClaims:
	"""One box's cards and replicas, read together so this and the allocation panel agree."""

	free_gpus: list
	vram_by_card: dict
	capability_by_card: dict
	replicas: int = 0
	unpinned: int = 0


@dataclass(frozen=True)
class Candidate:
	"""One box, already measured against ONE deployment's shape — all a policy needs to read."""

	inference_server: str
	region: str = ""
	# GPU docnames, not CUDA indices: a MIG slice has no index, and a scan may renumber them.
	fitting_gpus: tuple = ()
	surplus: int = 0
	has_local_weights: bool = False
	active_replicas: int = 0
	replicas_in_region: int = 0
	rejection: str = ""

	@property
	def is_viable(self):
		return not self.rejection
