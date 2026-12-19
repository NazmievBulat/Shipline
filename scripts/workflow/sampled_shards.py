"""Choose which parts of an already-needed CI job to run."""

import hashlib

from workflow_config import Config, ConfigError

# A GitHub Actions matrix holds at most this many jobs: no sharded job has more shards.
MOST_SHARDS = 256


def choose(
    config: Config, job: str, total: int, commit: str, event: str, ref: str,
) -> list[int]:
    """Choose distinct 1-based shards, retaining their numbers in the full job."""
    if not 1 <= total <= MOST_SHARDS:
        raise ValueError(f"the shard total must be from 1 to {MOST_SHARDS}")
    settings = config.sampled_shards.get(job)
    numbers = range(1, total + 1)
    if settings is None:
        return list(numbers)
    count = settings.pull_request
    if count > total:
        raise ConfigError(f"{config.path}: sampled_shards.{job}.pull_request of {count} exceeds its {total} shards")
    gate = event == "workflow_dispatch" and ref.startswith(f"refs/heads/{config.merge.scratch_prefix}")
    # The gate dispatches for the whole server suite: a sample of it could never prove it.
    sample_on_gate = not settings.whole_on_gate and job != config.checks.server_tests
    if count == total or not (event == "pull_request" or (gate and sample_on_gate)):
        return list(numbers)

    def score(number: int) -> bytes:
        return hashlib.sha256(f"{commit}:{job}:{number}".encode()).digest()

    return sorted(sorted(numbers, key=score)[:count])
