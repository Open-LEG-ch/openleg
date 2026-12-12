# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract for duration-balanced test shards (``pytest --shard=INDEX/COUNT``).

``scripts/shard_durations.py`` packs tests onto shards by the seconds in
``tests/shard_durations.json``; ``scripts/update_test_durations.py`` rewrites
that file from the JUnit XML each CI shard uploads.
"""

import itertools
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import update_test_durations
from scripts.shard_durations import (
    DEFAULT_SECONDS,
    DURATIONS_PATH,
    DurationsFileError,
    assign_shards,
    format_durations,
    load_durations,
)

ROOT = Path(__file__).resolve().parent.parent

COLLECTION = [
    *(f"tests/test_alpha.py::test_case_{number:02d}" for number in range(25)),
    *(f"tests/test_beta.py::TestGroup::test_param[{value}]" for value in range(15)),
    "tests/test_beta.py::test_param[a b-1.5]",
    "tests/test_gamma.py::test_slow",
]


def _shards(node_ids, durations, count):
    assignment = assign_shards(node_ids, durations, count)
    return [
        [
            node
            for node, shard in zip(node_ids, assignment, strict=True)
            if shard == index
        ]
        for index in range(count)
    ]


def _makespan(shards, weights):
    return max(sum(weights[node] for node in shard) for shard in shards)


@pytest.mark.parametrize("count", [1, 2, 3, 6, 7, len(COLLECTION) + 3])
@pytest.mark.parametrize("durations", [{}, {"tests/test_gamma.py::test_slow": 40.0}])
def test_shards_select_every_test_exactly_once(count, durations):
    shards = _shards(COLLECTION, durations, count)
    assert sorted(node for shard in shards for node in shard) == sorted(COLLECTION)
    assert sum(map(len, shards)) == len(COLLECTION)
    if count <= len(COLLECTION):
        assert all(shards)


def test_assignment_is_deterministic():
    rng = random.Random(1179)
    durations = {node: round(rng.uniform(0, 30), 2) for node in COLLECTION[::2]}
    reordered = dict(reversed(list(durations.items())))
    first = assign_shards(COLLECTION, durations, 6)
    assert assign_shards(COLLECTION, durations, 6) == first
    assert assign_shards(COLLECTION, reordered, 6) == first

    # A test's shard depends on the node IDs, not on the collection order.
    shuffled = COLLECTION[:]
    rng.shuffle(shuffled)
    by_node = dict(zip(COLLECTION, first, strict=True))
    assert assign_shards(shuffled, durations, 6) == [by_node[n] for n in shuffled]


def test_unknown_tests_weigh_the_median_known_duration():
    durations = {
        COLLECTION[0]: 2.0,
        COLLECTION[1]: 9.0,
        COLLECTION[2]: 30.0,
        "tests/test_removed.py::test_gone": 50.0,
    }
    median = statistics.median(durations.values())
    filled = durations | {node: median for node in COLLECTION if node not in durations}
    assert assign_shards(COLLECTION, durations, 4) == assign_shards(
        COLLECTION, filled, 4
    )


def test_without_durations_every_test_weighs_the_default():
    uniform = dict.fromkeys(COLLECTION, DEFAULT_SECONDS)
    assignment = assign_shards(COLLECTION, {}, 6)
    assert assignment == assign_shards(COLLECTION, uniform, 6)
    sizes = [assignment.count(index) for index in range(6)]
    assert max(sizes) - min(sizes) <= 1


def test_tests_without_seconds_still_spread_across_shards():
    zeros = dict.fromkeys(COLLECTION, 0.0)
    sizes = [assign_shards(COLLECTION, zeros, 4).count(index) for index in range(4)]
    assert max(sizes) - min(sizes) <= 1


def test_packing_beats_round_robin_on_skewed_durations():
    # The slow tests sit six apart, so a round-robin slice puts them together.
    node_ids = [f"tests/test_skew.py::test_{number:02d}" for number in range(60)]
    weights = {node: 1.0 for node in node_ids}
    for node in node_ids[::6][:5]:
        weights[node] = 100.0
    round_robin = [node_ids[index::6] for index in range(6)]
    packed = _shards(node_ids, weights, 6)

    assert _makespan(packed, weights) < _makespan(round_robin, weights)
    loads = [sum(weights[node] for node in shard) for shard in packed]
    # Greedy packing never leaves two shards further apart than one test.
    assert max(loads) - min(loads) <= max(weights.values())


def test_duplicate_node_ids_each_get_a_shard():
    node_ids = ["tests/test_x.py::test_a", "tests/test_x.py::test_a"]
    assert sorted(assign_shards(node_ids, {}, 2)) == [0, 1]


def test_count_must_be_positive():
    with pytest.raises(ValueError, match="count"):
        assign_shards(COLLECTION, {}, 0)


def test_committed_durations_file_is_valid_and_canonical():
    durations = load_durations(DURATIONS_PATH)
    assert DURATIONS_PATH.read_text(encoding="utf-8") == format_durations(durations)


def test_durations_file_round_trips_sorted_and_rounded(tmp_path):
    durations = {
        "tests/test_b.py::test_two[x-y]": 1.23456,
        "tests/test_a.py::TestOne::test_one[a b]": 0.004,
        'tests/test_a.py::test_odd["quote"ü]': 12.0,
    }
    text = format_durations(durations)
    assert text == format_durations(dict(reversed(list(durations.items()))))
    assert list(json.loads(text)) == sorted(durations)
    path = tmp_path / "durations.json"
    path.write_text(text, encoding="utf-8")
    assert load_durations(path) == {
        "tests/test_a.py::TestOne::test_one[a b]": 0.0,
        'tests/test_a.py::test_odd["quote"ü]': 12.0,
        "tests/test_b.py::test_two[x-y]": 1.23,
    }


def test_missing_durations_file_has_no_entries(tmp_path):
    assert load_durations(tmp_path / "absent.json") == {}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "[]",
        '{"t": -1}',
        '{"t": NaN}',
        '{"t": Infinity}',
        '{"t": true}',
        '{"t": "1"}',
        '{"t": 21601}',
        '{"t": 1e308}',
        '{"t": 1' + "0" * 309 + "}",
    ],
)
def test_malformed_durations_file_is_rejected(tmp_path, text):
    path = tmp_path / "durations.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(DurationsFileError, match=str(path)):
        load_durations(path)


# === Measurement: JUnit XML from a sharded run ===

SAMPLE_IDS = [
    "plain",
    "with space",
    "a::b",
    "[x]",
    "slash/dot.name",
    "quote\"'&<>",
    "ü",
]


class TestJunitNodeIdSample:
    """Collected by the child runs below; each case passes trivially."""

    @pytest.mark.parametrize("value", SAMPLE_IDS, ids=SAMPLE_IDS)
    def test_sample(self, value):
        assert value


def _child_pytest(*args, pythonpath=None):
    env = {**os.environ, "PYTEST_ADDOPTS": ""}
    if pythonpath is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            filter(None, [str(pythonpath), os.environ.get("PYTHONPATH")])
        )
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            f"{Path(__file__).relative_to(ROOT)}::TestJunitNodeIdSample",
            *args,
        ],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _collected(*args, pythonpath=None):
    collected = _child_pytest("--collect-only", *args, pythonpath=pythonpath)
    assert collected.returncode == pytest.ExitCode.OK, collected.stdout
    return [line for line in collected.stdout.splitlines() if "::" in line]


def test_sharded_junit_reports_round_trip_the_collected_node_ids(tmp_path):
    node_ids = _collected()
    assert len(node_ids) == len(SAMPLE_IDS)

    shards = {}
    for index in (1, 2):
        report = tmp_path / f"junit-shard-{index}" / "report.xml"
        run = _child_pytest(f"--shard={index}/2", f"--junitxml={report}")
        assert run.returncode == pytest.ExitCode.OK, run.stdout
        shards[f"shard {index}"] = update_test_durations.read_junit(report)

    assert all(shards.values())
    merged = update_test_durations.merge_shards(shards)
    assert sorted(merged) == sorted(node_ids)
    assert update_test_durations.find_shards(tmp_path, {1, 2}) == {
        "shard 1": tmp_path / "junit-shard-1" / "report.xml",
        "shard 2": tmp_path / "junit-shard-2" / "report.xml",
    }


LATE_DESELECT_PLUGINS = {
    "trylast-registered-after-conftest": """\
import pytest


class Late:
    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, config, items):
        config.hook.pytest_deselected(items=items[2::3])
        del items[2::3]


def pytest_configure(config):
    config.pluginmanager.register(Late(), "late-deselect")
""",
    "wrapper": """\
import pytest


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(config, items):
    result = yield
    config.hook.pytest_deselected(items=items[2::3])
    del items[2::3]
    return result
""",
    "tryfirst-wrapper": """\
import pytest


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config, items):
    result = yield
    config.hook.pytest_deselected(items=items[2::3])
    del items[2::3]
    return result
""",
}


@pytest.mark.parametrize(
    "plugin", LATE_DESELECT_PLUGINS.values(), ids=LATE_DESELECT_PLUGINS
)
def test_shards_split_the_selection_that_late_hooks_leave(tmp_path, plugin):
    """Every shard sees the same final selection, so each test runs once.

    Each probe deselects by position as late as a plugin loaded with -p can.
    If sharding ran before it, each shard would lose a different third of
    its own slice.
    """
    (tmp_path / "late_deselect.py").write_text(plugin, encoding="utf-8")
    load = ("-p", "late_deselect")
    unsharded = _collected(*load, pythonpath=tmp_path)
    assert 0 < len(unsharded) < len(SAMPLE_IDS)

    shards = [
        _collected(*load, f"--shard={index}/3", pythonpath=tmp_path)
        for index in (1, 2, 3)
    ]

    assert sorted(itertools.chain(*shards)) == sorted(unsharded)


# === Refresh script ===


def _report(*testcases, suite=""):
    """A JUnit report whose suite declares its testcase count unless given."""
    if "tests=" not in suite:
        suite += f' tests="{len(testcases)}"'
    return (
        f'<?xml version="1.0"?><testsuites><testsuite{suite}>{"".join(testcases)}'
        "</testsuite></testsuites>"
    )


def _case(node_id="tests/test_a.py::test_x[2]", time=' time="0.1"', body=""):
    return (
        f'<testcase classname="tests.test_a" name="ignored"{time}>'
        f'<properties><property name="nodeid" value="{node_id}"/></properties>'
        f"{body}</testcase>"
    )


def _junit(*cases):
    return _report(
        *(_case(node_id, f' time="{seconds}"') for node_id, seconds in cases)
    )


COLLECTION_SKIP = (
    '<testcase classname="" name="tests.test_c" time="0.000">'
    '<skipped message="collection skipped"/></testcase>'
)


def test_read_junit_reads_each_test_and_leaves_out_collection_skips(tmp_path):
    path = tmp_path / "report.xml"
    path.write_text(
        _report(
            _case("tests/test_a.py::test_one[a&amp;b]", ' time="1.250"'),
            COLLECTION_SKIP,
            _case("tests/test_a.py::test_two", ' time="0.010"'),
            _case(
                "tests/test_a.py::test_three",
                ' time="0.002"',
                '<skipped message="no db"/>',
            ),
        ),
        encoding="utf-8",
    )
    assert update_test_durations.read_junit(path) == {
        "tests/test_a.py::test_one[a&b]": 1.25,
        "tests/test_a.py::test_two": 0.01,
        "tests/test_a.py::test_three": 0.002,
    }


def test_merge_rejects_a_test_in_two_shards():
    with pytest.raises(ValueError, match="shard 1 and shard 2"):
        update_test_durations.merge_shards(
            {"shard 1": {"t::a": 1.0}, "shard 2": {"t::a": 2.0}}
        )


def test_find_shards_requires_exactly_the_shards_of_the_run(tmp_path):
    """Every subset of artifacts other than the run's own shards is refused."""
    expected = {1, 2, 3, 4, 5, 6}
    candidates = range(1, 8)
    for size in range(len(candidates) + 1):
        for present in itertools.combinations(candidates, size):
            directory = tmp_path / ("-".join(map(str, present)) or "none")
            directory.mkdir()
            for index in present:
                (directory / f"junit-shard-{index}").mkdir()
                (directory / f"junit-shard-{index}" / "report.xml").write_text("")
            if set(present) == expected:
                assert list(update_test_durations.find_shards(directory, expected)) == [
                    f"shard {index}" for index in sorted(expected)
                ]
            else:
                with pytest.raises(ValueError, match="found shards"):
                    update_test_durations.find_shards(directory, expected)


UNUSABLE_REPORTS = {
    "failed test": _report(_case(body='<failure message="boom"/>')),
    "errored test": _report(_case(body='<error message="boom"/>')),
    "failure counted on the suite": _report(_case(), suite=' failures="1"'),
    "error counted on the suite": _report(_case(), suite=' errors="1"'),
    "collection error": _report(
        _case(),
        '<testcase classname="" name="tests.test_c"><error message="boom"/></testcase>',
    ),
    "NaN time": _report(_case(time=' time="NaN"')),
    "infinite time": _report(_case(time=' time="Infinity"')),
    "negative time": _report(_case(time=' time="-1"')),
    "missing time": _report(_case(time="")),
    "time that is not a number": _report(_case(time=' time="fast"')),
    "no tests": _report(),
    "only collection skips": _report(COLLECTION_SKIP),
    "test without node ID": _report(
        _case(), '<testcase classname="tests.test_c" name="test_d" time="1"/>'
    ),
    "skipped test without node ID": _report(
        _case(),
        '<testcase classname="tests.test_c" name="test_d" time="0"><skipped/></testcase>',
    ),
    "empty node ID": _report(_case(node_id="")),
    "two node IDs on one test": _report(
        '<testcase classname="tests.test_a" name="n" time="1"><properties>'
        '<property name="nodeid" value="tests/test_a.py::a"/>'
        '<property name="nodeid" value="tests/test_a.py::b"/>'
        "</properties></testcase>"
    ),
    "same node ID twice": _report(_case(), _case()),
    "huge times on a repeated node ID": _report(
        _case(time=' time="1e308"'), _case(time=' time="1e308"')
    ),
    "fewer testcases than declared": _report(_case(), suite=' tests="2"'),
    "more testcases than declared": _report(_case(), _case("t::b"), suite=' tests="1"'),
    "no declared count": _report(_case(), suite=' tests=""'),
    "ordinary skip posing as a collection skip": _report(
        _case(),
        '<testcase classname="" name="tests.test_c" time="0">'
        '<skipped type="pytest.skip" message="collection skipped"/></testcase>',
    ),
    "collection skip with another message": _report(
        _case(),
        '<testcase classname="" name="tests.test_c" time="0">'
        '<skipped message="not collected"/></testcase>',
    ),
    "whitespace node ID": _report(_case(node_id=" ")),
    "node ID with surrounding whitespace": _report(
        _case(node_id=" tests/test_a.py::test_x ")
    ),
    "node ID without a name": _report(_case(node_id="tests/test_a.py")),
    "node ID with an empty path": _report(_case(node_id="::test_x")),
    "node ID property without a value": _report(
        '<testcase classname="tests.test_a" name="n" time="1"><properties>'
        '<property name="nodeid"/></properties></testcase>'
    ),
    "node ID with an empty name": _report(_case(node_id="tests/test_a.py::")),
    "node ID with a padded path": _report(_case(node_id="tests/test_a.py ::test_x")),
    "node ID with a padded name": _report(_case(node_id="tests/test_a.py:: test_x")),
    "time over six hours": _report(_case(time=' time="21600.5"')),
    "huge distinct times": _report(
        _case("t::a", ' time="1e308"'), _case("t::b", ' time="1e308"')
    ),
    "testcase outside a suite": (
        f'<?xml version="1.0"?><testsuites><testsuite tests="1">{_case()}'
        f"</testsuite>{_case('t::b')}</testsuites>"
    ),
    "suite inside a suite": (
        f'<?xml version="1.0"?><testsuites><testsuite tests="1">{_case()}'
        f'<testsuite tests="1">{_case("t::b")}</testsuite></testsuite></testsuites>'
    ),
    "a bare testsuite root": f'<?xml version="1.0"?><testsuite tests="1">{_case()}</testsuite>',
    "suite counts that cancel out": (
        f'<?xml version="1.0"?><testsuites><testsuite tests="0">{_case()}'
        f'</testsuite><testsuite tests="2">{_case("t::b")}</testsuite></testsuites>'
    ),
}


MIXED_OUTCOMES_MODULE = """\
import pytest


def test_pass():
    pass


def test_skip():
    pytest.skip("not here")


@pytest.mark.xfail
def test_xfail():
    assert False


@pytest.mark.xfail
def test_xpass():
    pass
"""


def test_refresh_accepts_real_reports_with_skips_and_expected_failures(tmp_path):
    """Skips, xfails, non-strict xpasses and module skips keep a usable report."""
    project = tmp_path / "project"
    (project / "tests").mkdir(parents=True)
    (project / "scripts").mkdir()
    for package in ("tests", "scripts"):
        (project / package / "__init__.py").write_text("")
    shutil.copy(ROOT / "tests" / "conftest.py", project / "tests")
    shutil.copy(ROOT / "scripts" / "shard_durations.py", project / "scripts")
    (project / "tests" / "shard_durations.json").write_text("{}\n")
    (project / "tests" / "test_mixed.py").write_text(MIXED_OUTCOMES_MODULE)
    (project / "tests" / "test_module_skip.py").write_text(
        'import pytest\n\npytest.skip("whole module", allow_module_level=True)\n'
    )
    report = tmp_path / "report.xml"

    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--shard=1/1",
            f"--junitxml={report}",
            "tests",
        ],
        check=False,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "PYTEST_ADDOPTS": ""},
    )

    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr
    assert sorted(update_test_durations.read_junit(report)) == [
        f"tests/test_mixed.py::test_{name}"
        for name in ("pass", "skip", "xfail", "xpass")
    ]


@pytest.mark.parametrize("mode", ["prepend", "append", "importlib"])
def test_conftest_imports_without_the_repository_on_the_path(mode):
    """Console pytest does not put the working directory on sys.path."""
    env = {**os.environ, "PYTEST_ADDOPTS": ""}
    env.pop("PYTHONPATH", None)
    run = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "pytest",
            f"--import-mode={mode}",
            "-q",
            "-o",
            "addopts=",
            "-p",
            "no:cacheprovider",
            "--collect-only",
            f"{Path(__file__).relative_to(ROOT)}::TestJunitNodeIdSample",
        ],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )
    assert run.returncode == pytest.ExitCode.OK, run.stdout + run.stderr


FAKE_GH = """\
import json, os, shutil, sys
from pathlib import Path

with open(os.environ["GH_CALLS"], "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:3] == ["run", "view"]:
    print(os.environ["GH_RUN"])
elif sys.argv[1:3] == ["run", "download"]:
    target = Path(sys.argv[sys.argv.index("--dir") + 1])
    for artifact in Path(os.environ["GH_ARTIFACTS"]).iterdir():
        shutil.copytree(artifact, target / artifact.name)
"""


@pytest.fixture
def fake_gh(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(f"#!{sys.executable}\n{FAKE_GH}", encoding="utf-8")
    gh.chmod(0o755)
    artifacts = tmp_path / "artifacts"
    for index, cases in enumerate(
        [
            [
                ("tests/test_b.py::test_slow", "12.3456"),
                ("tests/test_a.py::test_x[1]", "0.2"),
            ],
            [("tests/test_a.py::test_x[2]", "0.004")],
        ],
        start=1,
    ):
        shard = artifacts / f"junit-shard-{index}"
        shard.mkdir(parents=True)
        (shard / f"junit-shard-{index}.xml").write_text(
            _junit(*cases), encoding="utf-8"
        )
    calls = tmp_path / "gh-calls"
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("GH_ARTIFACTS", str(artifacts))
    monkeypatch.setenv("GH_CALLS", str(calls))
    monkeypatch.setenv("GH_RUN", json.dumps(_run(_job(1), _job(2))))
    monkeypatch.setattr(update_test_durations, "SHARD_COUNT", 2)
    return calls


def _job(shard, conclusion="success"):
    return {"name": f"ci/test shard {shard}", "conclusion": conclusion}


def _run(*jobs, workflow="CI Test", conclusion="success"):
    return {
        "workflowName": workflow,
        "conclusion": conclusion,
        "jobs": [*jobs, {"name": "ci/test", "conclusion": conclusion}],
    }


def test_refresh_rewrites_the_durations_file_from_a_run(tmp_path, fake_gh, capsys):
    output = tmp_path / "durations.json"
    output.write_text('{"tests/test_old.py::test_gone": 5.0}\n', encoding="utf-8")

    assert update_test_durations.main(["--run-id", "123", "--output", str(output)]) == 0

    assert output.read_text(encoding="utf-8") == (
        "{\n"
        '  "tests/test_a.py::test_x[1]": 0.2,\n'
        '  "tests/test_a.py::test_x[2]": 0.0,\n'
        '  "tests/test_b.py::test_slow": 12.35\n'
        "}\n"
    )
    calls = [json.loads(line) for line in fake_gh.read_text().splitlines()]
    assert calls[0] == [
        "run", "view", "123", "--repo", "Open-LEG-ch/openleg",
        "--json", "workflowName,conclusion,jobs",
    ]  # fmt: skip
    assert calls[1][:7] == [
        "run", "download", "123", "--repo", "Open-LEG-ch/openleg",
        "--pattern", "junit-shard-*",
    ]  # fmt: skip
    assert "shard 1: 2 tests" in capsys.readouterr().out


@pytest.mark.parametrize(
    "run",
    [
        _run(_job(1), _job(2), conclusion="failure"),
        _run(_job(1), _job(2), workflow="CI Lint"),
    ],
)
def test_refresh_refuses_a_run_that_is_not_a_successful_ci_test(
    tmp_path, fake_gh, monkeypatch, capsys, run
):
    monkeypatch.setenv("GH_RUN", json.dumps(run))
    output = tmp_path / "durations.json"
    output.write_text("{}\n", encoding="utf-8")

    assert update_test_durations.main(["--run-id", "123", "--output", str(output)]) == 1

    assert output.read_text(encoding="utf-8") == "{}\n"
    assert "successful 'CI Test' run" in capsys.readouterr().err


def test_shard_jobs_must_be_one_success_per_shard_of_the_matrix():
    """Every multiset of shard jobs but one success each for 1..6 is refused."""
    for counts in itertools.product(range(3), repeat=7):
        jobs = [
            _job(shard)
            for shard, count in enumerate(counts, start=1)
            for _ in range(count)
        ]
        if list(counts) == [1, 1, 1, 1, 1, 1, 0]:
            update_test_durations.check_shard_jobs(jobs, 6)
        else:
            with pytest.raises(ValueError, match="shards 1 to 6"):
                update_test_durations.check_shard_jobs(jobs, 6)
    with pytest.raises(ValueError, match="'cancelled'"):
        update_test_durations.check_shard_jobs(
            [*map(_job, range(1, 6)), _job(6, "cancelled")], 6
        )


@pytest.mark.parametrize(
    ("jobs", "missing_artifact"),
    [
        pytest.param([_job(1)], None, id="artifact-without-shard-job"),
        pytest.param([_job(1)], 2, id="shard-without-job-or-artifact"),
        pytest.param([_job(1), _job(2)], 2, id="shard-job-without-artifact"),
        pytest.param([_job(1), _job(2), _job(3)], None, id="extra-shard-job"),
        pytest.param([_job(1), _job(2), _job(2)], None, id="repeated-shard-job"),
        pytest.param([_job(1), _job(2, "failure")], None, id="failed-shard-job"),
        pytest.param([], None, id="no-shard-jobs"),
    ],
)
def test_refresh_needs_a_report_from_every_passing_shard_job(
    tmp_path, fake_gh, monkeypatch, capsys, jobs, missing_artifact
):
    monkeypatch.setenv("GH_RUN", json.dumps(_run(*jobs)))
    if missing_artifact is not None:
        shutil.rmtree(tmp_path / "artifacts" / f"junit-shard-{missing_artifact}")
    output = tmp_path / "durations.json"
    output.write_text("{}\n", encoding="utf-8")

    assert update_test_durations.main(["--run-id", "123", "--output", str(output)]) == 1

    assert output.read_text(encoding="utf-8") == "{}\n"
    assert "error: " in capsys.readouterr().err


@pytest.mark.parametrize("report", UNUSABLE_REPORTS.values(), ids=UNUSABLE_REPORTS)
def test_refresh_keeps_the_file_when_a_shard_report_is_unusable(
    tmp_path, fake_gh, capsys, report
):
    xml = tmp_path / "artifacts" / "junit-shard-2" / "junit-shard-2.xml"
    xml.write_text(report, encoding="utf-8")
    output = tmp_path / "durations.json"
    output.write_text("{}\n", encoding="utf-8")

    assert update_test_durations.main(["--run-id", "123", "--output", str(output)]) == 1

    assert output.read_text(encoding="utf-8") == "{}\n"
    assert "error: junit-shard-2.xml" in capsys.readouterr().err


def test_refresh_needs_a_numeric_run_id(capsys):
    with pytest.raises(SystemExit) as exit_info:
        update_test_durations.main(["--run-id", "12a"])
    assert exit_info.value.code == 2
    assert "--run-id must be a number" in capsys.readouterr().err
