# SPDX-License-Identifier: AGPL-3.0-or-later
"""Rewrite tests/shard_durations.json from the JUnit XML of a CI Test run.

Each ``ci/test shard N`` job uploads its JUnit XML as the artifact
``junit-shard-N``. This script downloads those artifacts from one successful
run with ``gh run download``, takes each test's setup, call and teardown
seconds, and rewrites the durations file with sorted node IDs and rounded
seconds. Tests that no longer ran in that run drop out of the file. It
changes nothing unless the run has a passing report for every shard job.

Run it from the repository root with an authenticated ``gh``:

    python -m scripts.update_test_durations --run-id RUN_ID
"""

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree

from scripts.shard_durations import (
    DURATIONS_PATH,
    JUNIT_NODE_ID_PROPERTY,
    format_durations,
)

ARTIFACT_PREFIX = "junit-shard-"
SHARD_JOB = re.compile(r"ci/test shard ([1-9][0-9]*)")
WORKFLOW = "CI Test"
REPOSITORY = "Open-LEG-ch/openleg"


def _seconds(path: Path, testcase, node_id: str) -> float:
    text = testcase.get("time")
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        seconds = math.nan
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"{path.name}: {node_id!r} needs a finite time >= 0, not {text!r}"
        )
    return seconds


def _node_id(path: Path, testcase) -> str | None:
    """Return the testcase's node ID, or None for a collection skip record.

    pytest writes a module skipped during collection as a testcase with an
    empty classname and a skipped element. It is not a test and has no ID.
    """
    ids = [
        prop.get("value")
        for prop in testcase.iterfind("properties/property")
        if prop.get("name") == JUNIT_NODE_ID_PROPERTY
    ]
    collection_skip = (
        testcase.get("classname") == "" and testcase.find("skipped") is not None
    )
    if not ids and collection_skip:
        return None
    if len(ids) != 1 or not ids[0]:
        raise ValueError(
            f"{path.name}: testcase {testcase.get('classname')!r}"
            f" {testcase.get('name')!r} needs one node ID, not {ids!r}"
        )
    return ids[0]


def read_junit(path: Path) -> dict[str, float]:
    """Return node ID -> seconds for the tests in one passing JUnit XML file.

    Raises ValueError unless the report passed and accounts for every test
    once: no failure or error, as many testcases as the suites declare, one
    node ID per testcase except collection skip records, no node ID twice, a
    finite time >= 0 for every test, and at least one test.
    """
    root = ElementTree.parse(path).getroot()
    suites = list(root.iter("testsuite"))
    testcases = list(root.iter("testcase"))
    for suite in suites:
        if suite.get("failures", "0") != "0" or suite.get("errors", "0") != "0":
            raise ValueError(
                f"{path.name} records {suite.get('failures')} failures and"
                f" {suite.get('errors')} errors"
            )
    declared = [suite.get("tests", "") for suite in suites]
    if not all(count.isdigit() for count in declared) or sum(map(int, declared)) != len(
        testcases
    ):
        raise ValueError(
            f"{path.name} holds {len(testcases)} testcases, but its suites"
            f" declare {declared!r}"
        )
    durations: dict[str, float] = {}
    for testcase in testcases:
        if testcase.find("failure") is not None or testcase.find("error") is not None:
            raise ValueError(f"{path.name} records a failed test")
        node_id = _node_id(path, testcase)
        if node_id is None:
            continue
        if node_id in durations:
            raise ValueError(f"{path.name} records {node_id!r} twice")
        durations[node_id] = _seconds(path, testcase, node_id)
    if not durations:
        raise ValueError(f"{path.name} records no test node IDs")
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


def shard_jobs(jobs: Iterable[Mapping[str, object]]) -> set[int]:
    """Return the shard numbers of a run's ``ci/test shard N`` jobs.

    Each of those jobs must have succeeded.
    """
    shards: set[int] = set()
    for job in jobs:
        name = job.get("name")
        match = SHARD_JOB.fullmatch(name) if isinstance(name, str) else None
        if match is None:
            continue
        if job.get("conclusion") != "success":
            raise ValueError(f"{name} concluded {job.get('conclusion')!r}")
        shards.add(int(match[1]))
    if not shards:
        raise ValueError("the run has no 'ci/test shard N' jobs")
    return shards


def find_shards(directory: Path, expected: Collection[int]) -> dict[str, Path]:
    """Map ``shard N`` to the JUnit XML in each ``junit-shard-N`` directory.

    The artifacts must cover exactly the ``expected`` shards, the shard jobs
    of the run, with one XML file each.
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
    if not expected or sorted(found) != sorted(expected):
        raise ValueError(
            f"expected artifacts for shards {sorted(expected)},"
            f" found shards {sorted(found)}"
        )
    return {f"shard {index}": found[index] for index in sorted(found)}


def download(run_id: str, repo: str, directory: Path) -> dict[str, Path]:
    """Download the shard artifacts of a successful CI Test run.

    Every shard job of the run must have succeeded and uploaded its report.
    """
    view = subprocess.run(
        [
            "gh",
            "run",
            "view",
            run_id,
            "--repo",
            repo,
            "--json",
            "workflowName,conclusion,jobs",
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
    expected = shard_jobs(run.get("jobs") or [])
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
    return find_shards(directory, expected)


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

    args.output.write_text(format_durations(durations), encoding="utf-8")
    for name, shard in shards.items():
        print(f"{name}: {len(shard)} tests, {sum(shard.values()):.0f} s")
    print(f"Wrote {len(durations)} durations to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
