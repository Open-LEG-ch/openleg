# SPDX-License-Identifier: AGPL-3.0-or-later
"""Duration-balanced test shards for ``pytest --shard=INDEX/COUNT``.

``tests/conftest.py`` assigns the collected tests to shards with
:func:`assign_shards`, weighting each test by its seconds in
``tests/shard_durations.json``. ``scripts/update_test_durations.py`` rewrites
that file from the JUnit XML of a CI run.
"""

import heapq
import json
import statistics
from collections.abc import Mapping, Sequence
from pathlib import Path

DURATIONS_PATH = (
    Path(__file__).resolve().parent.parent / "tests" / "shard_durations.json"
)

# The weight of every test while the durations file has no entries.
DEFAULT_SECONDS = 1.0

# Decimal places kept in the durations file.
PRECISION = 2

# No test can take longer than a GitHub-hosted job may run.
MAX_SECONDS = 6 * 60 * 60

# The JUnit XML testcase property that carries the exact pytest node ID.
JUNIT_NODE_ID_PROPERTY = "nodeid"


class DurationsFileError(ValueError):
    """The durations file is not a JSON object of node ID to seconds."""


def load_durations(path: Path = DURATIONS_PATH) -> dict[str, float]:
    """Read node ID -> seconds from ``path``. A missing file has no entries.

    Raises DurationsFileError unless the file is a JSON object of numbers
    from 0 to MAX_SECONDS.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise DurationsFileError(f"{path} is not valid JSON: {error}") from None
    if not isinstance(data, dict):
        raise DurationsFileError(
            f"{path} must hold a JSON object of node ID to seconds"
        )
    for node_id, seconds in data.items():
        # NaN fails every comparison, and an int too large for a float
        # compares exactly, so the range check also rejects both.
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, int | float)
            or not 0 <= seconds <= MAX_SECONDS
        ):
            raise DurationsFileError(
                f"{path}: {node_id!r} needs seconds from 0 to {MAX_SECONDS},"
                f" not {seconds!r}"
            )
    return {node_id: float(seconds) for node_id, seconds in data.items()}


def format_durations(durations: Mapping[str, float]) -> str:
    """Serialise durations with sorted node IDs and rounded seconds.

    The same timings always produce the same text, so a refresh diff shows
    only the tests whose rounded duration changed.
    """
    rounded = {
        node_id: round(float(durations[node_id]), PRECISION)
        for node_id in sorted(durations)
    }
    return json.dumps(rounded, indent=2) + "\n"


def assign_shards(
    node_ids: Sequence[str], durations: Mapping[str, float], count: int
) -> list[int]:
    """Return the 0-based shard of each position in ``node_ids``.

    Tests are placed longest first, each on the shard with the fewest seconds
    so far. Equal durations are taken in node ID order, and equal shards go
    by fewer tests, then lower index. A test missing from ``durations`` weighs
    the median of its values, or DEFAULT_SECONDS when it has none.

    The result depends only on the arguments, so each shard of one collection
    computes the same assignment and keeps its own part.
    """
    if count < 1:
        raise ValueError(f"count must be at least 1, not {count}")
    unknown = statistics.median(durations.values()) if durations else DEFAULT_SECONDS
    weights = [durations.get(node_id, unknown) for node_id in node_ids]
    order = sorted(
        range(len(node_ids)),
        key=lambda position: (-weights[position], node_ids[position], position),
    )
    # (seconds, tests, index) for each shard; a sorted list is a valid heap.
    shards = [(0.0, 0, index) for index in range(count)]
    assignment = [0] * len(node_ids)
    for position in order:
        seconds, tests, index = shards[0]
        assignment[position] = index
        heapq.heapreplace(shards, (seconds + weights[position], tests + 1, index))
    return assignment
