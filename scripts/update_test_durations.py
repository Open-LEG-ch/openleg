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
from collections import Counter
from collections.abc import Collection, Iterable, Mapping
from pathlib import Path
from xml.etree.ElementTree import ParseError

from defusedxml import ElementTree

from scripts.shard_durations import (
    DURATIONS_PATH,
    JUNIT_NODE_ID_PROPERTY,
    MAX_SECONDS,
    format_durations,
)

ARTIFACT_PREFIX = "junit-shard-"
SHARD_JOB = re.compile(r"ci/test shard ([1-9][0-9]*)")
# The size of the shard matrix in .github/workflows/deploy.yml.
SHARD_COUNT = 6
# pytest's marker on the record of a module skipped during collection. An
# ordinary skip also has a type attribute.
COLLECTION_SKIPPED = "collection skipped"
WORKFLOW = "CI Test"
REPOSITORY = "Open-LEG-ch/openleg"


def _seconds(path: Path, testcase, node_id: str) -> float:
    text = testcase.get("time")
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        seconds = math.nan
    if not 0 <= seconds <= MAX_SECONDS:
        raise ValueError(
            f"{path.name}: {node_id!r} needs a time from 0 to {MAX_SECONDS},"
            f" not {text!r}"
        )
    return seconds


def _is_collection_skip(testcase) -> bool:
    children = [child for child in testcase if child.tag != "properties"]
    return (
        testcase.get("classname") == ""
        and testcase.find("properties") is None
        and len(children) == 1
        and children[0].tag == "skipped"
        and children[0].get("message") == COLLECTION_SKIPPED
        and children[0].get("type") is None
    )


def _is_node_id(value: str | None) -> bool:
    # A property element without a value attribute yields None.
    if not isinstance(value, str):
        return False
    path, separator, name = value.partition("::")
    return all(part and part == part.strip() for part in (separator, path, name))


def _node_id(path: Path, testcase) -> str | None:
    """Return the testcase's node ID, or None for a collection skip record.

    pytest writes a module skipped during collection as a testcase with an
    empty classname, no properties and only a "collection skipped" skip. It
    is not a test and has no ID. Every other testcase needs exactly one node
    ID of the form ``path::name``: a nonempty path and name, split at the
    first ``::``, neither with surrounding whitespace. The name may hold
    further ``::``, as in ``path::Class::test[a::b]``.
    """
    if _is_collection_skip(testcase):
        return None
    ids = [
        prop.get("value")
        for prop in testcase.iterfind("properties/property")
        if prop.get("name") == JUNIT_NODE_ID_PROPERTY
    ]
    if len(ids) != 1 or not _is_node_id(ids[0]):
        raise ValueError(
            f"{path.name}: testcase {testcase.get('classname')!r}"
            f" {testcase.get('name')!r} needs one node ID, not {ids!r}"
        )
    return ids[0]


def read_junit(path: Path) -> dict[str, float]:
    """Return node ID -> seconds for the tests in one passing JUnit XML file.

    Raises ValueError unless the report has pytest's shape, passed, and
    accounts for every test once: testsuite elements directly under
    testsuites, testcases directly under a suite, as many testcases in each
    suite as it declares, no failure or error, one node ID per testcase
    except collection skip records, no node ID twice, a time from 0 to
    MAX_SECONDS for every test, and at least one test.
    """
    root = ElementTree.parse(path).getroot()
    suites = root.findall("testsuite")
    testcases = [testcase for suite in suites for testcase in suite.findall("testcase")]
    if (
        root.tag != "testsuites"
        or len(suites) != len(list(root.iter("testsuite")))
        or len(testcases) != len(list(root.iter("testcase")))
    ):
        raise ValueError(
            f"{path.name} needs testsuites > testsuite > testcase elements only"
        )
    for suite in suites:
        if suite.get("failures", "0") != "0" or suite.get("errors", "0") != "0":
            raise ValueError(
                f"{path.name} records {suite.get('failures')} failures and"
                f" {suite.get('errors')} errors"
            )
        declared = suite.get("tests", "")
        held = len(suite.findall("testcase"))
        if declared != str(held):
            raise ValueError(
                f"{path.name}: a suite holds {held} testcases, but declares"
                f" {declared!r}"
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


def check_shard_jobs(jobs: Iterable[Mapping[str, object]], count: int) -> None:
    """Require one successful ``ci/test shard N`` job for each N in 1..count.

    Raises ValueError for a missing, repeated, extra or unsuccessful shard job.
    """
    found: Counter[int] = Counter()
    for job in jobs:
        name = job.get("name")
        match = SHARD_JOB.fullmatch(name) if isinstance(name, str) else None
        if match is None:
            continue
        if job.get("conclusion") != "success":
            raise ValueError(f"{name} concluded {job.get('conclusion')!r}")
        found[int(match[1])] += 1
    if sorted(found.elements()) != list(range(1, count + 1)):
        raise ValueError(
            f"expected one successful job for each of shards 1 to {count},"
            f" found {sorted(found.elements())}"
        )


def find_shards(directory: Path, expected: Collection[int]) -> dict[str, Path]:
    """Map ``shard N`` to the JUnit XML in each ``junit-shard-N`` directory.

    The artifacts must cover exactly the ``expected`` shards, with one XML
    file each.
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

    The run must hold one successful job and one report for each of the
    SHARD_COUNT shards.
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
    check_shard_jobs(run.get("jobs") or [], SHARD_COUNT)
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
    return find_shards(directory, range(1, SHARD_COUNT + 1))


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
