# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rewrite tests/shard_durations.json from the JUnit XML of a CI Test run.

Each ``ci/test shard N`` job uploads its JUnit XML as the artifact
``junit-shard-N``. This script downloads those artifacts from one successful
run with ``gh run download``, takes each test's setup, call and teardown
seconds, and rewrites the durations file with sorted node IDs and rounded
seconds. Tests that no longer ran in that run drop out of the file.

Run it from the repository root with an authenticated ``gh``:

    python -m scripts.update_test_durations --run-id RUN_ID
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree

from scripts.shard_durations import (
    DURATIONS_PATH,
    JUNIT_NODE_ID_PROPERTY,
    format_durations,
)

ARTIFACT_PREFIX = "junit-shard-"
WORKFLOW = "CI Test"
REPOSITORY = "Open-LEG-ch/openleg"


def read_junit(path: Path) -> dict[str, float]:
    """Return node ID -> seconds for the testcases in one JUnit XML file.

    Testcases without the node ID property, such as a module skipped during
    collection, are not tests and are left out. pytest writes a second
    testcase for a test whose call failed and whose teardown then errored;
    its seconds are added up.
    """
    durations: dict[str, float] = {}
    for testcase in ElementTree.parse(path).getroot().iter("testcase"):
        node_id = next(
            (
                prop.get("value")
                for prop in testcase.iterfind("properties/property")
                if prop.get("name") == JUNIT_NODE_ID_PROPERTY
            ),
            None,
        )
        if node_id is not None:
            seconds = float(testcase.get("time", "0"))
            durations[node_id] = durations.get(node_id, 0.0) + seconds
    return durations


def merge_shards(shards: Mapping[str, Mapping[str, float]]) -> dict[str, float]:
    """Combine the durations of every shard. A test in two shards is an error."""
    merged: dict[str, float] = {}
    owner: dict[str, str] = {}
    for shard, durations in shards.items():
        for node_id, seconds in durations.items():
            if node_id in owner:
                raise ValueError(
                    f"{node_id!r} ran in both {owner[node_id]} and {shard}"
                )
            owner[node_id] = shard
            merged[node_id] = seconds
    return merged


def find_shards(directory: Path) -> dict[str, Path]:
    """Map ``shard N`` to the JUnit XML in each ``junit-shard-N`` directory.

    The shards must be numbered 1 to N without gaps, one XML file each.
    """
    found: dict[int, Path] = {}
    for artifact in directory.iterdir():
        match = re.fullmatch(
            rf"{re.escape(ARTIFACT_PREFIX)}([1-9][0-9]*)", artifact.name
        )
        if match is None or not artifact.is_dir():
            continue
        files = sorted(artifact.glob("*.xml"))
        if len(files) != 1:
            raise ValueError(f"{artifact.name} holds {len(files)} XML files, not 1")
        found[int(match[1])] = files[0]
    if not found or sorted(found) != list(range(1, len(found) + 1)):
        raise ValueError(
            f"expected artifacts {ARTIFACT_PREFIX}1 to {ARTIFACT_PREFIX}N,"
            f" found shards {sorted(found)}"
        )
    return {f"shard {index}": found[index] for index in sorted(found)}


def download(run_id: str, repo: str, directory: Path) -> dict[str, Path]:
    """Download the shard artifacts of a successful CI Test run."""
    view = subprocess.run(
        [
            "gh",
            "run",
            "view",
            run_id,
            "--repo",
            repo,
            "--json",
            "workflowName,conclusion",
        ],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    )
    run = json.loads(view.stdout)
    if run.get("workflowName") != WORKFLOW or run.get("conclusion") != "success":
        raise ValueError(
            f"run {run_id} is {run.get('workflowName')!r} with conclusion"
            f" {run.get('conclusion')!r}; use a successful {WORKFLOW!r} run"
        )
    subprocess.run(
        [
            "gh",
            "run",
            "download",
            run_id,
            "--repo",
            repo,
            "--pattern",
            f"{ARTIFACT_PREFIX}*",
            "--dir",
            str(directory),
        ],
        check=True,
    )
    return find_shards(directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.update_test_durations",
        description=(
            "Rewrite tests/shard_durations.json from the JUnit XML artifacts"
            " of a successful CI Test run."
        ),
    )
    parser.add_argument(
        "--run-id",
        required=True,
        help="ID of a successful CI Test run, as shown by gh run list",
    )
    parser.add_argument(
        "--repo",
        default=REPOSITORY,
        help=f"repository of the run (default: {REPOSITORY})",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DURATIONS_PATH,
        help="durations file to rewrite (default: tests/shard_durations.json)",
    )
    args = parser.parse_args(argv)
    if not args.run_id.isdigit():
        parser.error(f"--run-id must be a number, not {args.run_id!r}")

    with tempfile.TemporaryDirectory(prefix="openleg-durations-") as directory:
        try:
            files = download(args.run_id, args.repo, Path(directory))
            shards = {name: read_junit(path) for name, path in files.items()}
            durations = merge_shards(shards)
        except (ValueError, ParseError, subprocess.CalledProcessError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 1
    if not durations:
        print(f"error: run {args.run_id} recorded no test node IDs", file=sys.stderr)
        return 1

    args.output.write_text(format_durations(durations), encoding="utf-8")
    for name, shard in shards.items():
        print(f"{name}: {len(shard)} tests, {sum(shard.values()):.0f} s")
    print(f"Wrote {len(durations)} durations to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
