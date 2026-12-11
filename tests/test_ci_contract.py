# SPDX-License-Identifier: AGPL-3.0-or-later
"""Contract tests for public CI workflow shape."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
import yaml

from scripts import update_test_durations
from scripts.contributor_workbench import setup_environment

PROJECT_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = PROJECT_ROOT / ".github" / "workflows"
DEPENDABOT_CONFIG = PROJECT_ROOT / ".github" / "dependabot.yml"
DOCKERFILE = PROJECT_ROOT / "Dockerfile"
SHARD_PREFIX = "ci/test shard "
SHARDS = [1, 2, 3, 4, 5, 6]


def _on_section(data):
    return data.get("on") or data.get(True) or {}


def _has_mainline_trigger(data):
    on = _on_section(data)
    push = on.get("push", {})
    pull_request = on.get("pull_request", {})
    push_branches = push.get("branches", [])
    pr_branches = pull_request.get("branches", [])
    return "main" in push_branches or "main" in pr_branches


def _gates_pull_requests(data):
    on = _on_section(data)
    pr_branches = (on.get("pull_request", {}) or {}).get("branches", [])
    return "main" in pr_branches


def test_exactly_three_required_check_workflows_with_expected_job_names():
    """The PR-gating workflows must be exactly the three required checks.

    Deploy/CD workflows push to main but do not gate PRs, so they are excluded.
    """
    expected_jobs = {"ci/lint", "ci/test", "ci/security"}
    required_workflows = []
    seen_job_names = set()

    for path in WORKFLOWS_DIR.glob("*.y*ml"):
        with path.open(encoding="utf-8") as handle:
            text = handle.read()
        data = yaml.safe_load(text)
        if not _gates_pull_requests(data):
            continue
        required_workflows.append(path.name)
        jobs = data.get("jobs", {})
        for job_data in jobs.values():
            if "name" in job_data and not job_data["name"].startswith(SHARD_PREFIX):
                seen_job_names.add(job_data["name"])

    assert len(required_workflows) == 3, required_workflows
    assert seen_job_names == expected_jobs, seen_job_names


REQUIRED_CHECKS = {
    "deploy.yml": "ci/test",
    "lint.yml": "ci/lint",
    "secret-scan.yml": "ci/security",
}


@pytest.mark.parametrize(("workflow", "check"), sorted(REQUIRED_CHECKS.items()))
def test_required_checks_run_on_merge_queue_groups(workflow, check):
    """A merge queue needs every required check to report on each merge group.

    A check that never runs on merge_group holds the group until the queue
    times out, and a skipped job would count as passed without running.
    """
    data = yaml.safe_load((WORKFLOWS_DIR / workflow).read_text(encoding="utf-8"))
    assert "merge_group" in _on_section(data), workflow
    (job,) = [job for job in data["jobs"].values() if job.get("name") == check]
    assert job.get("if", "always()") == "always()", workflow


def _render_github_context(script, context):
    """Render ${{ github.* }} lookups like Actions: a missing property is empty."""

    def lookup(match):
        value = context
        for key in match.group(1).split("."):
            value = value.get(key) if isinstance(value, dict) else None
        return value if isinstance(value, str) else ""

    rendered = re.sub(r"\$\{\{\s*github\.([\w.]+)\s*\}\}", lookup, script)
    assert "${{" not in rendered
    return rendered


def _security_steps():
    data = yaml.safe_load(
        (WORKFLOWS_DIR / "secret-scan.yml").read_text(encoding="utf-8")
    )
    return {step.get("name"): step for step in data["jobs"]["security"]["steps"]}


def test_sarif_upload_skips_merge_groups_but_report_artifact_does_not():
    """The queue deletes a group ref once the group resolves.

    Code scanning rejects uploads for a deleted ref, so merge groups keep their
    findings only in the report artifact. It uploads on every event, including
    after gitleaks fails on a leak.
    """
    steps = _security_steps()
    assert "github.event_name != 'merge_group'" in steps["Upload SARIF"]["if"]
    assert steps["Upload report artifact"]["if"] == (
        "always() && hashFiles('gitleaks.sarif') != ''"
    )


@pytest.mark.parametrize("event", ["pull_request", "merge_group", "push"])
def test_forbidden_path_policy_diffs_each_event_against_its_base(tmp_path, event):
    """Only paths added since the event's base commit count as changed."""
    policy = _security_steps()["Enforce forbidden path policy"]
    env = _git_env()

    def git(*args):
        return _git(tmp_path, *args)

    git("init", "-q")
    (tmp_path / ".github").mkdir()
    shutil.copy(PROJECT_ROOT / ".github" / "forbidden-paths.txt", tmp_path / ".github")
    (tmp_path / "PIVOT.md").write_text("already on main\n")
    git("add", ".")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "CLAUDE.md").write_text("added by the change\n")
    git("add", ".")
    git("commit", "-qm", "head")
    head = git("rev-parse", "HEAD")
    contexts = {
        "pull_request": {
            "pull_request": {"base": {"sha": base}, "head": {"sha": head}}
        },
        "merge_group": {"merge_group": {"base_sha": base, "head_sha": head}},
        "push": {"before": base},
    }
    script = _render_github_context(
        policy["run"],
        {"event_name": event, "event": contexts[event], "sha": head},
    )

    completed = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )

    output = completed.stdout + completed.stderr
    assert completed.returncode == 1, output
    assert "::error file=CLAUDE.md::Changed forbidden path" in output
    assert "::error file=PIVOT.md::Tracked forbidden path" in output
    assert "file=PIVOT.md::Changed" not in output


def _ci_test_jobs():
    data = yaml.safe_load((WORKFLOWS_DIR / "deploy.yml").read_text(encoding="utf-8"))
    jobs = data["jobs"]
    required = next(job for job in jobs.values() if job.get("name") == "ci/test")
    return jobs, required


def test_ci_test_runs_six_shards_and_reports_their_joint_result():
    """Six shards split the suite; the required ci/test job always reports on them."""
    jobs, required = _ci_test_jobs()
    assert [
        key for key, job in jobs.items() if job["name"].startswith(SHARD_PREFIX)
    ] == ["shard"]
    shard = jobs["shard"]
    assert shard["name"] == SHARD_PREFIX + "${{ matrix.shard }}"
    assert shard["strategy"] == {"fail-fast": False, "matrix": {"shard": SHARDS}}
    assert SHARDS == list(range(1, update_test_durations.SHARD_COUNT + 1))
    run = next(step for step in shard["steps"] if step.get("name") == "Run tests")
    assert run["env"]["SHARD"] == "${{ matrix.shard }}"
    assert "--shard" not in run["env"]["PYTEST_ADDOPTS"]
    assert run["run"] == (
        'bash scripts/test.sh full --shard="${SHARD}/6" --junitxml="${JUNIT_XML}"'
    )
    assert run["env"]["OPENLEG_REQUIRE_ATHERIS"] == "1"

    assert required["needs"] == "shard"
    assert required["if"] == "always()"
    assert required["permissions"] == {"actions": "read"}
    (check,) = required["steps"]
    assert check["env"]["SHARDS"] == str(len(SHARDS))
    assert check["env"]["RESULT"] == "${{ needs.shard.result }}"
    assert check["env"]["RUN"] == "${{ github.run_id }}"
    assert check["env"]["RUN_ATTEMPT"] == "${{ github.run_attempt }}"
    assert "${{" not in check["run"]


def test_ci_test_shards_upload_the_timings_the_refresh_script_reads():
    """Each shard uploads its JUnit XML under the name the refresh script downloads."""
    jobs, _ = _ci_test_jobs()
    steps = jobs["shard"]["steps"]
    names = [step.get("name") for step in steps]
    run = steps[names.index("Run tests")]
    upload = steps[names.index("Upload test timings")]
    assert names.index("Upload test timings") == names.index("Run tests") + 1
    report = "${{ runner.temp }}/junit-shard-${{ matrix.shard }}.xml"
    assert run["env"]["JUNIT_XML"] == report
    assert "--junitxml" not in run["env"]["PYTEST_ADDOPTS"]
    assert "if" not in upload, "a failed shard must not upload its timings"
    assert upload["uses"] == (
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    )
    assert upload["with"] == {
        "name": update_test_durations.ARTIFACT_PREFIX + "${{ matrix.shard }}",
        "path": report,
        "if-no-files-found": "error",
        "retention-days": 30,
        "overwrite": True,
    }
    deploy = (WORKFLOWS_DIR / "deploy.yml").read_text(encoding="utf-8")
    assert yaml.safe_load(deploy)["name"] == update_test_durations.WORKFLOW


def test_ci_test_installs_the_pinned_fuzzing_engine_before_the_tests():
    """Every shard can draw the bounded Atheris run, so every shard installs it."""
    jobs, _ = _ci_test_jobs()
    steps = jobs["shard"]["steps"]
    names = [step.get("name") for step in steps]
    install = steps[names.index("Install fuzzing engine")]
    assert install["run"] == (
        "python -m pip install --require-hashes -r requirements-fuzz.txt"
    )
    lock = (PROJECT_ROOT / "requirements-fuzz.txt").read_text(encoding="utf-8")
    assert lock.startswith("--only-binary :all:\n")
    assert re.search(r"^atheris==3\.0\.0 \\\n\s+--hash=sha256:", lock, re.MULTILINE)
    assert names.index("Install dependencies") < names.index("Install fuzzing engine")
    assert names.index("Install fuzzing engine") < names.index("Run tests")
    python = next(s for s in steps if "actions/setup-python@" in s.get("uses", ""))
    assert python["with"]["python-version"] == "3.11"
    assert jobs["shard"]["runs-on"].startswith("ubuntu-")
    requirements = (PROJECT_ROOT / "requirements-dev.txt").read_text(encoding="utf-8")
    assert "atheris" not in requirements


RUN_ATTEMPT = 2
GATE_POLLS = 7


def _shard_job(index, conclusion="success", status="completed"):
    return {
        "name": f"{SHARD_PREFIX}{index}",
        "run_attempt": RUN_ATTEMPT,
        "status": status,
        "conclusion": conclusion,
    }


ALL_PASSED = [[_shard_job(index) for index in SHARDS]]
SHARD_4_RUNNING = [
    [
        *map(_shard_job, SHARDS[:3]),
        _shard_job(4, None, "in_progress"),
        *map(_shard_job, SHARDS[4:]),
    ]
]
SHARD_3_NOT_COPIED_YET = [[_shard_job(index) for index in SHARDS if index != 3]]


@pytest.mark.parametrize(
    ("result", "responses", "status", "polls"),
    [
        ("success", [ALL_PASSED], 0, 1),
        (
            "success",
            [
                [
                    [_shard_job(index) for index in SHARDS[:3]],
                    [_shard_job(index) for index in SHARDS[3:]],
                ]
            ],
            0,
            1,
        ),
        ("success", [[[_shard_job(index) for index in SHARDS[:-1]]]], 1, GATE_POLLS),
        (
            "success",
            [[[*map(_shard_job, SHARDS[:-1]), _shard_job(SHARDS[-1], "cancelled")]]],
            1,
            1,
        ),
        ("success", [None], 1, 1),
        ("success", ["invalid"], 1, 1),
        # A failed matrix fails the gate, after one read that names the shards.
        ("failure", [ALL_PASSED], 1, 1),
        ("cancelled", [ALL_PASSED], 1, 1),
        # Run 45491952156, attempt 1: the API still showed the last shard running.
        ("success", [SHARD_4_RUNNING, ALL_PASSED], 0, 2),
        # Attempt 2 of that run: a rerun had not yet copied shard 3's pass.
        ("success", [SHARD_3_NOT_COPIED_YET, SHARD_3_NOT_COPIED_YET, ALL_PASSED], 0, 3),
        (
            "success",
            [
                SHARD_4_RUNNING,
                [
                    [
                        *map(_shard_job, SHARDS[:3]),
                        _shard_job(4, "failure"),
                        *map(_shard_job, SHARDS[4:]),
                    ]
                ],
            ],
            1,
            2,
        ),
        (
            "success",
            [[[*map(_shard_job, SHARDS[:-1]), _shard_job(SHARDS[-1], "failure")]]],
            1,
            1,
        ),
        (
            "success",
            [[[*map(_shard_job, SHARDS[:-1]), _shard_job(SHARDS[-1], "skipped")]]],
            1,
            1,
        ),
        (
            "success",
            [[[*map(_shard_job, SHARDS[:-1]), _shard_job(SHARDS[-1], None, "queued")]]],
            1,
            GATE_POLLS,
        ),
    ],
    ids=[
        "all-passed",
        "paginated",
        "missing-shard",
        "cancelled-shard",
        "api-error",
        "invalid-response",
        "matrix-failed",
        "matrix-cancelled",
        "shard-reported-late",
        "rerun-copies-shard-late",
        "running-shard-then-fails",
        "failed-shard",
        "skipped-shard",
        "shard-never-got-a-runner",
    ],
)
def test_ci_test_gate_fails_closed(tmp_path, result, responses, status, polls):
    """Run the gate with recorded API responses; anything short of six passes fails.

    The jobs API can lag behind the shards, so the gate polls a bounded number
    of times and stops early once a shard has failed.
    """
    if shutil.which("jq") is None:
        pytest.skip("requires jq, as on GitHub-hosted runners")
    _, required = _ci_test_jobs()
    (check,) = required["steps"]
    calls = tmp_path / "calls"
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "with open(os.environ['CALLS'], 'a') as log:\n"
        "    log.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "with open(os.environ['CALLS']) as log:\n"
        "    call = sum(1 for _ in log) - 1\n"
        "responses = json.loads(os.environ['RESPONSES'])\n"
        "pages = responses[min(call, len(responses) - 1)]\n"
        "if pages is None:\n"
        "    print('gh: Forbidden (HTTP 403)', file=sys.stderr)\n"
        "    sys.exit(1)\n"
        "if pages == 'invalid':\n"
        "    print(json.dumps({'message': 'unexpected payload'}))\n"
        "    sys.exit(0)\n"
        "for jobs in pages:\n"
        "    print(json.dumps({'jobs': jobs}))\n"
    )
    sleep = tmp_path / "sleep"
    sleep.write_text('#!/bin/sh\necho "$@" >> "$SLEEPS"\n')
    for stub in (gh, sleep):
        stub.chmod(0o755)
    env = {
        **os.environ,
        **{key: str(value) for key, value in check["env"].items()},
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "CALLS": str(calls),
        "SLEEPS": str(tmp_path / "sleeps"),
        "RESPONSES": json.dumps(responses),
        "RESULT": result,
        "REPO": "owner/repo",
        "RUN": "42",
        "RUN_ATTEMPT": str(RUN_ATTEMPT),
    }
    completed = subprocess.run(
        ["bash", "-c", check["run"]],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == status, output

    made = calls.read_text().splitlines() if calls.exists() else []
    assert len(made) == polls, output
    for call in map(json.loads, made):
        assert "repos/owner/repo/actions/runs/42/attempts/2/jobs?per_page=100" in call
    sleeps = tmp_path / "sleeps"
    slept = sleeps.read_text().split() if sleeps.exists() else []
    assert len(slept) == max(polls - 1, 0), output
    assert sum(map(int, slept)) <= 60

    if status and polls:
        # A failed gate lists every shard with its attempt, status and conclusion.
        last = responses[min(polls, len(responses)) - 1]
        readable = isinstance(last, list)
        if not readable:
            assert "::error::Could not read the jobs of attempt 2" in output
        seen = {job["name"]: job for page in last for job in page} if readable else {}
        for index in SHARDS:
            name = f"{SHARD_PREFIX}{index}"
            job = seen.get(name)
            fields = (
                [name, str(job["run_attempt"]), job["status"], job["conclusion"] or "-"]
                if job
                else [name, "-", "missing" if readable else "unknown", "-"]
            )
            assert "\t".join(fields) + "\n" in completed.stdout, output


def test_no_mainline_workflow_pushes_directly():
    offenders = []

    for path in WORKFLOWS_DIR.glob("*.y*ml"):
        with path.open(encoding="utf-8") as handle:
            text = handle.read()
        data = yaml.safe_load(text)
        if not _has_mainline_trigger(data):
            continue
        if "git push" in text:
            offenders.append(path.name)

    assert offenders == [], offenders


def test_public_repo_never_deploys_production():
    paths = tuple(WORKFLOWS_DIR.glob("*.y*ml"))
    forbidden_patterns = (
        r"\b(?:ssh|scp|rsync)\s+",
        r"\bDEPLOY_(?:HOST|USER|PATH|SSH_KEY|KNOWN_HOSTS)\b",
        r"\b(?:REMOTE_DIR|HEALTH_URL)\b",
        r"(?:ssh-action|rsync-deployments)@",
    )
    for path in paths:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        jobs = data.get("jobs", {})
        assert "deploy" not in jobs, path.name
        assert not any(re.search(pattern, text) for pattern in forbidden_patterns), (
            path.name
        )
        for job in jobs.values():
            environment = job.get("environment")
            name = (
                environment.get("name")
                if isinstance(environment, dict)
                else environment
            )
            assert name != "production", path.name


def test_workflow_set_changes_require_contract_review():
    assert {path.name for path in WORKFLOWS_DIR.glob("*.y*ml")} == {
        "deploy.yml",
        "derived-python-locks.yml",
        "image.yml",
        "lint.yml",
        "announce-release.yml",
        "release-announcement-watchdog.yml",
        "release-ctl.yml",
        "scorecard.yml",
        "secret-scan.yml",
        "secret-scan-all-branches.yml",
    }


@pytest.mark.parametrize(
    "path", sorted(WORKFLOWS_DIR.glob("*.y*ml")), ids=lambda path: path.name
)
def test_workflow_permissions_are_explicit_and_read_only(path):
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert "permissions" in workflow
    permissions = workflow["permissions"]
    if permissions == "read-all":
        return
    assert isinstance(permissions, dict), permissions
    assert all(level in ("read", "none") for level in permissions.values()), permissions


@pytest.mark.parametrize("tag", ["v0.2.0", "v0.2.1", "0.2.0"])
def test_ctl_release_checks_installed_version(tmp_path, tag):
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    check = next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("name") == "Verify wheel version and CLI"
    )
    venv_bin = tmp_path / "ctl-smoke" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").symlink_to(sys.executable)
    help_command = venv_bin / "openleg-ctl"
    help_command.write_text('#!/bin/bash\nprintf "%s\\n" "$1"\n')
    help_command.chmod(0o755)
    metadata = tmp_path / "openleg_ctl-0.2.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Name: openleg-ctl\nVersion: 0.2.0\n")

    completed = subprocess.run(
        ["bash", "-e", "-c", check["run"]],
        env={
            **os.environ,
            "PYTHONPATH": str(tmp_path),
            "RELEASE_TAG": tag,
            "RUNNER_TEMP": str(tmp_path),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if tag == "v0.2.0":
        assert completed.returncode == 0, completed.stderr
        assert completed.stdout.strip() == "--help"
    else:
        assert completed.returncode == 1, completed.stderr
        assert "::error::" in completed.stdout
        assert "--help" not in completed.stdout


@pytest.mark.parametrize(
    ("ref", "exit_code"),
    [
        ("refs/tags/v1.2.3", 0),
        ("refs/heads/main", 1),
        ("refs/tags/v1.2.4", 1),
        ("refs/heads/release%0Acheck", 1),
    ],
)
def test_ctl_release_requires_the_workflow_to_run_at_the_release_tag(ref, exit_code):
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    check = next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("name") == "Verify release ref"
    )
    result = subprocess.run(
        ["bash", "-e", "-c", check["run"]],
        env={**os.environ, "GITHUB_REF": ref, "RELEASE_TAG": "v1.2.3"},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == exit_code, result.stdout
    if exit_code:
        # #1095: say which ref ran and which one was expected. The runner
        # decodes "%0A" in an annotation, so "%" itself must arrive as "%25".
        (line,) = result.stdout.splitlines()
        assert line.startswith("::error::")
        assert ref.replace("%", "%25") in line
        assert "refs/tags/v1.2.3" in line


@pytest.mark.parametrize(
    ("tag", "exit_code"),
    [
        ("v0.2.0", 0),
        ("v10.20.30", 0),
        ("0.2.0", 1),
        ("v0.2", 1),
        ("v0.2.0.1", 1),
        ("v0.2.0-rc1", 1),
        ("v0.2.0/x", 1),
        ("v01.2.3", 1),
        ("v0.2.0 ", 1),
        ("v0.2.0\nv0.2.0", 1),
        ("v0.2.0%0A", 1),
        ("", 1),
    ],
)
def test_ctl_release_rejects_a_tag_that_is_not_a_plain_version(tag, exit_code):
    # #1095: the tag names the wheel, the bundle and the Release. A tag of any
    # other shape fails here, before the build, and says why.
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    steps = workflow["jobs"]["build"]["steps"]
    assert steps[0].get("name") == "Verify release ref"
    result = subprocess.run(
        ["bash", "-e", "-c", steps[0]["run"]],
        env={**os.environ, "GITHUB_REF": f"refs/tags/{tag}", "RELEASE_TAG": tag},
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == exit_code, result.stdout
    if exit_code:
        (line,) = result.stdout.splitlines()
        assert line.startswith("::error::")
        assert "v<major>.<minor>.<patch>" in line
        assert "%0A" not in line.replace("%25", "")


def test_ctl_release_installs_hashed_locks_from_the_tag():
    text = (WORKFLOWS_DIR / "release-ctl.yml").read_text()
    steps = yaml.safe_load(text)["jobs"]["build"]["steps"]
    (checkout,) = (
        step for step in steps if step.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"] == {
        "ref": "${{ github.sha }}",
        "persist-credentials": False,
    }
    assert ".release-workflow" not in text
    assert "workflow_sha" not in text
    commands = {step["name"]: step["run"] for step in steps if "run" in step}
    assert (
        "python -m pip install --require-hashes -r requirements-build.txt"
        in commands["Build wheel and sdist"]
    )
    assert (
        '"${smoke_python}" -m pip install --require-hashes -r requirements-ctl.txt'
        in commands["Install wheel in a clean virtualenv"]
    )


@pytest.mark.parametrize(
    "missing_lock", ["requirements-build.txt", "requirements-ctl.txt", None]
)
def test_ctl_release_checks_tag_dependency_locks(tmp_path, missing_lock):
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    check = next(
        step
        for step in workflow["jobs"]["build"]["steps"]
        if step.get("name") == "Verify release locks"
    )
    for lock in ("requirements-build.txt", "requirements-ctl.txt"):
        if lock != missing_lock:
            (tmp_path / lock).touch()

    result = subprocess.run(
        ["bash", "-e", "-c", check["run"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if missing_lock:
        assert result.returncode == 1
        assert f"::error::Dependency lock {missing_lock} is missing" in result.stderr
    else:
        assert result.returncode == 0, result.stderr


def test_ctl_release_scopes_attestation_permissions_to_build():
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    build = workflow["jobs"]["build"]
    assert workflow["permissions"] == {}
    assert build["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    assert workflow["jobs"]["attach"]["permissions"] == {"contents": "write"}

    (attest,) = (
        step
        for step in build["steps"]
        if step.get("uses", "").startswith("actions/attest-build-provenance@")
    )
    assert re.fullmatch(r"actions/attest-build-provenance@[0-9a-f]{40}", attest["uses"])
    assert attest["with"]["subject-path"].split() == ["dist/*.whl", "dist/*.tar.gz"]


def test_ctl_release_uploads_the_bundle_with_the_checked_distributions(tmp_path):
    workflow = yaml.safe_load((WORKFLOWS_DIR / "release-ctl.yml").read_text())
    jobs = workflow["jobs"]
    checksums = next(
        step
        for step in jobs["build"]["steps"]
        if step.get("name") == "Generate checksums"
    )
    copy = next(
        step
        for step in jobs["build"]["steps"]
        if step.get("name") == "Stage Sigstore bundle"
    )
    build_steps = jobs["build"]["steps"]
    artifact = next(
        step
        for step in build_steps
        if step.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert build_steps.index(copy) < build_steps.index(artifact)
    assert artifact["with"]["path"] == "dist/"
    assert copy["env"]["BUNDLE_PATH"] == "${{ steps.attest.outputs.bundle-path }}"
    (upload,) = (
        step
        for step in jobs["attach"]["steps"]
        if step.get("name") == "Attach assets to the existing Release"
    )
    assert [
        step
        for step in jobs["attach"]["steps"]
        if "gh release upload" in step.get("run", "")
    ] == [upload]

    dist = tmp_path / "dist"
    dist.mkdir()
    wheel = "openleg_ctl-1.2.3-py3-none-any.whl"
    sdist = "openleg_ctl-1.2.3.tar.gz"
    for name in (wheel, sdist):
        (dist / name).write_text(name)
    bundle = tmp_path / "bundle output.json"
    bundle.write_text("{}\n")
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/bash\nprintf "%s\\n" "$@" > "$UPLOAD_ARGS"\n')
    gh.chmod(0o755)
    upload_args = tmp_path / "upload-args"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "RELEASE_TAG": "v1.2.3",
        "GITHUB_REPOSITORY": "Open-LEG-ch/openleg",
        "BUNDLE_PATH": str(bundle),
        "UPLOAD_ARGS": str(upload_args),
    }
    for step in (checksums, copy, upload):
        subprocess.run(
            ["bash", "-e", "-c", step["run"]],
            cwd=tmp_path / step.get("working-directory", "."),
            env=env,
            check=True,
            timeout=10,
        )

    bundle_name = "openleg_ctl-1.2.3.sigstore.json"
    assert (dist / bundle_name).read_bytes() == bundle.read_bytes()
    assert upload_args.read_text().splitlines() == [
        "release",
        "upload",
        "v1.2.3",
        "--repo",
        "Open-LEG-ch/openleg",
        "--clobber",
        "--",
        wheel,
        sdist,
        "SHA256SUMS",
        bundle_name,
    ]


def test_ctl_verification_snippets_run_on_their_own(tmp_path):
    # #1095: readers copy one block at a time. Each block that uses
    # ${version} sets it first and runs against a stub gh.
    doc = (PROJECT_ROOT / "docs" / "openleg-ctl.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```sh\n(.*?)```", doc, flags=re.DOTALL)
    using_version = [block for block in blocks if "${version}" in block]
    assert len(using_version) >= 3
    stub = tmp_path / "bin"
    stub.mkdir()
    (stub / "gh").write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$GH_CALLS"\n')
    (stub / "gh").chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key.lower() != "version"}
    for block in using_version:
        calls = tmp_path / "gh-calls"
        calls.write_text("")
        # -u fails on an unset ${version}; the stub records what gh received.
        subprocess.run(
            ["bash", "-eu", "-c", block],
            env={**env, "PATH": f"{stub}:{env['PATH']}", "GH_CALLS": str(calls)},
            cwd=tmp_path,
            check=True,
            timeout=10,
        )
        recorded = calls.read_text()
        assert recorded and "${version}" not in recorded and "X.Y.Z" in recorded


def _git_env():
    """Git with no inherited repository, configuration or identity."""
    return {
        **{
            key: value
            for key, value in os.environ.items()
            if not key.startswith("GIT_")
        },
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }


def _git(repo, *args):
    return subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=_git_env(),
    ).stdout.strip()


def _commit(repo, name):
    """Commit a file whose only line is `marker-<name>`."""
    (repo / f"{name}.txt").write_text(f"marker-{name}\n", encoding="utf-8")
    _git(repo, "add", f"{name}.txt")
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def branches(tmp_path):
    """main, a PR branch and unrelated branches, as a full-depth checkout has them.

    The PR branch ends in a merge of main whose resolution adds
    `marker-merge-resolution`, a line neither parent has. The octopus branch
    ends in a three-parent merge that adds `marker-octopus-result` the same way.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    shas = {"base": _commit(repo, "base")}
    _git(repo, "checkout", "-q", "-b", "other")
    _commit(repo, "other-branch")
    _git(repo, "checkout", "-q", "main")
    shas["main"] = _commit(repo, "main-later")
    _git(repo, "tag", "-a", "-m", "tag", "v0", shas["main"])
    shas["tag"] = _git(repo, "rev-parse", "v0")
    _git(repo, "checkout", "-q", "-b", "pr", shas["base"])
    _commit(repo, "pr-change")
    _git(repo, "merge", "-q", "--no-commit", "main")
    (repo / "merge-resolution.txt").write_text(
        "marker-merge-resolution\n", encoding="utf-8"
    )
    _git(repo, "add", "merge-resolution.txt")
    _git(repo, "commit", "-q", "-m", "merge main")
    shas["pr"] = _git(repo, "rev-parse", "HEAD")
    for name in ("one", "two"):
        _git(repo, "checkout", "-q", "-b", name, shas["main"])
        _commit(repo, name)
    _git(repo, "checkout", "-q", "-b", "octopus", shas["main"])
    _git(repo, "merge", "-q", "--no-ff", "--no-commit", "one", "two")
    (repo / "octopus-result.txt").write_text(
        "marker-octopus-result\n", encoding="utf-8"
    )
    _git(repo, "add", "octopus-result.txt")
    _git(repo, "commit", "-q", "-m", "octopus")
    shas["octopus"] = _git(repo, "rev-parse", "HEAD")
    assert len(_git(repo, "rev-list", "--parents", "-n1", "HEAD").split()) == 4
    _git(repo, "checkout", "-q", "main")
    return repo, shas


def _gitleaks_step(workflow):
    data = yaml.safe_load((WORKFLOWS_DIR / workflow).read_text(encoding="utf-8"))
    (job,) = data["jobs"].values()
    return data, job, next(s for s in job["steps"] if s.get("name") == "Run gitleaks")


def _run_gitleaks_step(workflow, repo, tmp_path, env=None):
    """Run a workflow's gitleaks step with a stand-in for gitleaks 8.21.2.

    gitleaks runs `git -C . log -p -U0` with --log-opts split on spaces, or with
    `--full-history --all` when --log-opts is absent. It logs each line git
    writes to stderr as a colored ERR line, then exits as if git had read
    everything. The stand-in does the same and prints the patch instead of
    scanning it. An added `marker-leak` line counts as a finding.
    """
    _, _, step = _gitleaks_step(workflow)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gitleaks = bin_dir / "gitleaks"
    gitleaks.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys\n"
        "opts = [a[len('--log-opts='):] for a in sys.argv if a.startswith('--log-opts=')]\n"
        "log = opts[0].split(' ') if opts else ['--full-history', '--all']\n"
        "git = subprocess.run(['git', '-C', '.', 'log', '-p', '-U0', *log],"
        " capture_output=True, text=True)\n"
        "sys.stdout.write(git.stdout)\n"
        "err = '\\x1b[90m5:16PM\\x1b[0m \\x1b[1m\\x1b[31mERR\\x1b[0m\\x1b[0m '\n"
        "for line in git.stderr.splitlines():\n"
        "    sys.stderr.write(err + '[git] ' + line + '\\n')\n"
        "if git.stderr:\n"
        "    sys.stderr.write(err + 'failed to scan Git repository\\n')\n"
        "sys.exit(1 if '\\n+marker-leak\\n' in '\\n' + git.stdout else 0)\n"
    )
    gitleaks.chmod(0o755)
    return subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        env={
            **_git_env(),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            **(env or {}),
        },
    )


def _scanned_markers(workflow, repo, tmp_path, env=None):
    result = _run_gitleaks_step(workflow, repo, tmp_path, env)
    assert result.returncode == 0, result.stdout + result.stderr
    return sorted(set(re.findall(r"^\+marker-([\w-]+)$", result.stdout, re.MULTILINE)))


def test_ci_security_scans_only_what_a_run_can_bring_into_main(branches, tmp_path):
    """A leak on another branch fails that branch's own PR, not every PR (#1191).

    A line added while resolving a merge reaches main in a squash merge, so the
    PR scan reads it too.
    """
    repo, shas = branches
    _, job, step = _gitleaks_step("secret-scan.yml")
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert "--exit-code 1" in step["run"]
    assert step["env"] == {
        "EVENT_NAME": "${{ github.event_name }}",
        "PR_BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "RUN_SHA": "${{ github.sha }}",
    }

    pull_request = _scanned_markers(
        "secret-scan.yml",
        repo,
        tmp_path,
        {
            "EVENT_NAME": "pull_request",
            "PR_BASE_SHA": shas["main"],
            "PR_HEAD_SHA": shas["pr"],
        },
    )
    push = _scanned_markers(
        "secret-scan.yml",
        repo,
        tmp_path,
        {"EVENT_NAME": "push", "RUN_SHA": shas["main"]},
    )

    assert pull_request == ["merge-resolution", "pr-change"]
    assert push == ["base", "main-later"]


UNKNOWN_SHA = "f" * 40


@pytest.mark.parametrize(
    "env",
    [
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "", "PR_HEAD_SHA": "pr"},
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "main", "PR_HEAD_SHA": ""},
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "", "PR_HEAD_SHA": ""},
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": UNKNOWN_SHA, "PR_HEAD_SHA": "pr"},
        {
            "EVENT_NAME": "pull_request",
            "PR_BASE_SHA": "main",
            "PR_HEAD_SHA": UNKNOWN_SHA,
        },
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "main", "PR_HEAD_SHA": "HEAD"},
        {"EVENT_NAME": "push", "RUN_SHA": ""},
        {"EVENT_NAME": "push", "RUN_SHA": UNKNOWN_SHA},
        {"EVENT_NAME": "merge_group", "RUN_SHA": ""},
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "main", "PR_HEAD_SHA": "tag"},
        {"EVENT_NAME": "push", "RUN_SHA": "tag"},
    ],
    ids=[
        "pr-no-base",
        "pr-no-head",
        "pr-neither",
        "pr-unknown-base",
        "pr-unknown-head",
        "pr-head-not-a-sha",
        "push-no-sha",
        "push-unknown-sha",
        "merge-group-no-sha",
        "pr-head-is-a-tag",
        "push-sha-is-a-tag",
    ],
)
def test_ci_security_fails_instead_of_scanning_nothing(branches, tmp_path, env):
    repo, shas = branches
    env = {key: shas.get(value, value) for key, value in env.items()}

    result = _run_gitleaks_step("secret-scan.yml", repo, tmp_path, env)

    assert result.returncode != 0
    assert "is not a commit in this checkout" in result.stdout
    assert "diff --git" not in result.stdout


def test_ci_security_refuses_an_octopus_merge_in_a_pr(branches, tmp_path):
    """A remerge diff is empty for an octopus merge, so a PR must not contain one."""
    repo, shas = branches

    result = _run_gitleaks_step(
        "secret-scan.yml",
        repo,
        tmp_path,
        {
            "EVENT_NAME": "pull_request",
            "PR_BASE_SHA": shas["main"],
            "PR_HEAD_SHA": shas["octopus"],
        },
    )

    assert result.returncode != 0
    assert "octopus merge" in result.stdout
    assert shas["octopus"] in result.stdout
    assert "diff --git" not in result.stdout


def test_ci_security_push_passes_over_an_octopus_in_history(branches, tmp_path):
    """Only a PR range is refused. main requires linear history, so no merge reaches it."""
    repo, shas = branches

    assert _scanned_markers(
        "secret-scan.yml",
        repo,
        tmp_path,
        {"EVENT_NAME": "push", "RUN_SHA": shas["octopus"]},
    ) == ["base", "main-later", "one", "two"]


SCANS = {
    "pr": (
        "secret-scan.yml",
        {"EVENT_NAME": "pull_request", "PR_BASE_SHA": "main", "PR_HEAD_SHA": "pr"},
    ),
    "push": ("secret-scan.yml", {"EVENT_NAME": "push", "RUN_SHA": "main"}),
    "nightly": ("secret-scan-all-branches.yml", {}),
}


@pytest.mark.parametrize(
    "scan,missing",
    [
        ("pr", "pr:pr-change.txt"),
        ("pr", "base"),
        ("push", "main:main-later.txt"),
        ("push", "base"),
        ("nightly", "other:other-branch.txt"),
        ("nightly", "octopus:octopus-result.txt"),
        ("nightly", "base"),
    ],
)
def test_a_scan_fails_when_git_cannot_read_what_it_covers(
    branches, tmp_path, scan, missing
):
    """gitleaks reports no leaks when git log fails, so the step must fail itself."""
    repo, shas = branches
    workflow, env = SCANS[scan]
    env = {key: shas.get(value, value) for key, value in env.items()}
    obj = _git(repo, "rev-parse", shas.get(missing, missing))
    (repo / ".git" / "objects" / obj[:2] / obj[2:]).unlink()

    result = _run_gitleaks_step(workflow, repo, tmp_path, env)

    assert result.returncode != 0, result.stdout


@pytest.mark.parametrize("scan", sorted(SCANS))
@pytest.mark.parametrize("errors", [1, 5000])
def test_a_scan_fails_when_git_log_reports_an_error_but_exits_0(
    branches, tmp_path, scan, errors
):
    """git can skip a patch, print an error and still exit 0.

    5000 error lines fill the pipe that the step reads gitleaks' log through.
    """
    repo, shas = branches
    workflow, env = SCANS[scan]
    env = {key: shas.get(value, value) for key, value in env.items()}
    git_dir = tmp_path / "git"
    git_dir.mkdir()
    git = git_dir / "git"
    git.write_text(
        "#!/bin/sh\n"
        f'"{shutil.which("git")}" "$@" || exit\n'
        'case " $* " in *" log "*)\n'
        f"  yes 'error: unable to read a blob for this patch' | head -n {errors} >&2;;\n"
        "esac\n"
    )
    git.chmod(0o755)
    env["PATH"] = os.pathsep.join(
        [str(tmp_path / "bin"), str(git_dir), os.environ["PATH"]]
    )

    result = _run_gitleaks_step(workflow, repo, tmp_path, env)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "gitleaks could not read all of" in result.stdout


def test_a_merge_group_scans_only_its_own_history(branches, tmp_path):
    """A leak in another queue group or branch fails that one, not this group."""
    repo, shas = branches

    merge_group = _scanned_markers(
        "secret-scan.yml",
        repo,
        tmp_path,
        {"EVENT_NAME": "merge_group", "RUN_SHA": shas["pr"]},
    )

    assert merge_group == ["base", "main-later", "merge-resolution", "pr-change"]


def test_every_branch_is_scanned_nightly_without_gating_merges(branches, tmp_path):
    repo, _ = branches
    data, job, step = _gitleaks_step("secret-scan-all-branches.yml")

    assert set(_on_section(data)) == {"schedule", "workflow_dispatch"}
    assert data["permissions"] == {}
    assert job["permissions"] == {"contents": "read"}
    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert "--exit-code 1" in step["run"]
    assert _scanned_markers("secret-scan-all-branches.yml", repo, tmp_path) == [
        "base",
        "main-later",
        "merge-resolution",
        "octopus-result",
        "one",
        "other-branch",
        "pr-change",
        "two",
    ]


def test_nightly_scan_finishes_every_pass_before_failing(branches, tmp_path):
    """A finding in the first pass still lets the octopus pass report its own."""
    repo, _ = branches
    _git(repo, "checkout", "-q", "other")
    _commit(repo, "leak")
    _git(repo, "checkout", "-q", "main")

    result = _run_gitleaks_step("secret-scan-all-branches.yml", repo, tmp_path)

    assert result.returncode != 0
    assert "\n+marker-leak\n" in result.stdout
    assert result.stdout.count("\n+marker-octopus-result\n") > 1


def test_scorecard_publishes_from_the_default_branch():
    path = WORKFLOWS_DIR / "scorecard.yml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert _on_section(data) == {
        "push": {"branches": ["main"]},
        "schedule": [{"cron": "30 1 * * 6"}],
        "branch_protection_rule": None,
    }
    assert data["permissions"] == {}
    assert not {"env", "defaults"} & data.keys()
    assert set(data["jobs"]) == {"analysis"}
    job = data["jobs"]["analysis"]
    assert job["permissions"] == {"security-events": "write", "id-token": "write"}
    assert job["runs-on"] == "ubuntu-latest"
    assert (
        job["if"] == "${{ github.event.repository.default_branch == github.ref_name }}"
    )
    assert not {"env", "defaults", "container", "services"} & job.keys()

    checkout, scorecard, artifact, sarif = job["steps"]
    assert checkout["uses"].split("@")[0] == "actions/checkout"
    assert checkout["with"]["persist-credentials"] is False
    assert scorecard["uses"] == (
        "ossf/scorecard-action@23f22cd43608bae7a1f1fa2603d7314dee9538a5"
    )
    assert scorecard["with"] == {
        "results_file": "results.sarif",
        "results_format": "sarif",
        "publish_results": True,
        "fail_on_publish_error": True,
    }
    assert checkout["uses"] == (
        "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
    )
    assert artifact["uses"] == (
        "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
    )
    assert sarif["uses"] == (
        "github/codeql-action/upload-sarif@915412ff23e8b7659517e607487dbeae018f2934"
    )
    uploaded = "always() && hashFiles('results.sarif') != ''"
    assert artifact["if"] == uploaded
    assert sarif["if"] == uploaded
    assert artifact["with"]["path"] == "results.sarif"
    assert sarif["with"]["sarif_file"] == "results.sarif"


def test_external_actions_are_pinned_to_full_commit_shas():
    """A truncated or mistyped pin only fails when the workflow runs, so check it here."""
    pin = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
    bad = []
    for path in sorted(WORKFLOWS_DIR.glob("*.yml")):
        for job in (
            yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs") or {}
        ).values():
            for step in job.get("steps") or []:
                uses = step.get("uses")
                if (
                    uses
                    and not uses.startswith(("./", "docker://"))
                    and not pin.match(uses)
                ):
                    bad.append(f"{path.name}: {uses}")
    assert bad == []


def test_release_announcement_is_manual_or_release_driven():
    path = WORKFLOWS_DIR / "announce-release.yml"
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    on = _on_section(data)

    assert on["release"]["types"] == ["published"]
    assert "workflow_dispatch" in on
    assert data["jobs"]["announce"]["permissions"] == {
        "contents": "read",
        "discussions": "write",
    }
    # Forks must not post announcements or fail on disabled discussions.
    assert (
        data["jobs"]["announce"]["if"] == "github.repository == 'Open-LEG-ch/openleg'"
    )
    assert "https://openleg.ch/community" in text
    assert "createDiscussion" in text
    assert '"${DRY_RUN}" = "true"' in text
    assert "github.event.release.node_id" in text
    assert "<!-- openleg-release:${RELEASE_ID} -->" in text
    assert "discussions(first: 100, after: $after, categoryId: $categoryId)" in text
    assert "pageInfo { hasNextPage endCursor }" in text
    assert 'pagination_args=(-f after="${after}")' in text
    assert "pageInfo.hasNextPage" in text
    assert "pageInfo.endCursor" in text
    assert 'if [[ -n "${existing_url}" ]]' in text
    assert "Announcement already exists" in text


def test_dependabot_keeps_python_and_actions_updates():
    data = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    ecosystems = {update["package-ecosystem"] for update in data["updates"]}
    assert {"pip", "github-actions"} <= ecosystems


def test_dependabot_updates_docker_base_images_from_the_repository_root():
    data = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    assert any(
        update["package-ecosystem"] == "docker" and update.get("directory") == "/"
        for update in data["updates"]
    )


def _dockerfile_from_images(text):
    """Return each FROM image the way BuildKit joins continued lines.

    A single trailing backslash, optionally followed by spaces or tabs,
    continues the instruction; an escaped backslash does not. Comment lines
    never continue or end an instruction, blank lines inside a continuation
    are skipped, and the next line is appended without an inserted space.
    A pending instruction at end of file still counts. Heredocs and a
    non-backslash escape character are rejected outright, since this parser
    does not model them and could otherwise miss a stage.
    """
    text = text.removeprefix("\ufeff")
    # This parser only knows backslash continuations. Rather than mirror
    # BuildKit's directive rules, reject any escape-like comment line that
    # names another character, wherever it appears.
    for line in text.split("\n"):
        escape = re.fullmatch(r"\s*#\s*escape\s*=\s*(.*?)\s*", line, re.IGNORECASE)
        if escape and escape[1] != "\\":
            raise ValueError("only the default backslash escape is supported")
        if re.search(r"<<-?\s*\S", line):
            raise ValueError("heredocs are not supported")

    images = []
    logical = None

    def collect(instruction):
        match = re.match(
            r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)", instruction, re.IGNORECASE
        )
        if match:
            images.append(match.group(1))

    # BuildKit splits on LF only; a lone CR inside a line is whitespace.
    for line in text.split("\n"):
        line = line.rstrip("\r")
        stripped = line.strip()
        if stripped.startswith("#") or (logical is not None and not stripped):
            continue
        continuation = re.search(r"(?<!\\)\\[ \t]*$", line)
        if continuation:
            logical = (logical or "") + line[: continuation.start()]
            continue
        collect((logical or "") + line)
        logical = None
    if logical is not None:
        collect(logical)
    return images


@pytest.mark.parametrize(
    ("dockerfile", "images"),
    [
        ("FROM python:3.11-slim\n", ["python:3.11-slim"]),
        ("FR\\\nOM python:3.11-slim\n", ["python:3.11-slim"]),
        ("FR\\ \t\nOM python:3.11-slim\n", ["python:3.11-slim"]),
        ("FR\\\n# comment\n\nOM python:3.11-slim\n", ["python:3.11-slim"]),
        (
            "FROM \\\n  --platform=linux/amd64 \\\n  python:3.11-slim\n",
            ["python:3.11-slim"],
        ),
        ("# FROM python:3.11-slim\nRUN true\n", []),
        ("# note \\\nFROM python:3.11-slim\n", ["python:3.11-slim"]),
        ("FR\\\n\u00a0# comment\nOM python:3.11-slim\n", ["python:3.11-slim"]),
        ("\ufeffFROM python:3.11-slim\n", ["python:3.11-slim"]),
        ("FROM python:3.11-slim \\\n", ["python:3.11-slim"]),
        ("FR\\\r\nOM python:3.11-slim\r\n", ["python:3.11-slim"]),
        ("FROM base:1\nFROM\rpython:3.11-slim\n", ["base:1", "python:3.11-slim"]),
        ("FR\\\r\r\nOM python:3.11-slim\n", ["python:3.11-slim"]),
        (
            "FROM base:1\nRUN echo \\\\\nFROM python:3.11-slim\n",
            ["base:1", "python:3.11-slim"],
        ),
    ],
)
def test_dockerfile_from_parser_follows_buildkit_continuations(dockerfile, images):
    assert _dockerfile_from_images(dockerfile) == images


@pytest.mark.parametrize(
    "dockerfile",
    [
        "# escape=`\nFROM python:3.11-slim\n",
        "# syntax=x\n#ESCAPE = `\nFROM a\n",
        "# note=value\n# escape=`\nFROM a\n",
        "# check=skip=JSONArgsRecommended; error=true\n# escape=`\nFROM a\n",
        "#\vescape=`\r\nFROM a\n",
    ],
)
def test_dockerfile_from_parser_rejects_another_escape_character(dockerfile):
    with pytest.raises(ValueError, match="backslash escape"):
        _dockerfile_from_images(dockerfile)


@pytest.mark.parametrize(
    "dockerfile",
    [
        "FROM a\nCOPY <<EOF /x\nhello \\\nEOF\nFROM python:3.11-slim\n",
        "FROM a\nRUN <<-'END' sh\necho hi\nEND\n",
        "FROM a\nCOPY <<'#END' /tmp/data\nhello \\\n#END\nFROM python:3.11-slim\n",
        'FROM a\nRUN <<"1" sh\necho hi\n1\n',
    ],
)
def test_dockerfile_from_parser_rejects_heredocs(dockerfile):
    with pytest.raises(ValueError, match="heredocs"):
        _dockerfile_from_images(dockerfile)


def test_dockerfile_from_parser_accepts_the_default_escape_directive():
    assert _dockerfile_from_images("# escape=\\\nFROM a\n") == ["a"]


def _read_dockerfile(path):
    # Keep carriage returns: BuildKit treats a lone CR as whitespace, while
    # text-mode reading would turn it into a line break.
    return path.read_bytes().decode("utf-8")


def test_dockerfile_reader_keeps_a_lone_carriage_return(tmp_path):
    dockerfile = tmp_path / "Dockerfile"
    dockerfile.write_bytes(b"#\rescape=`\nFROM a@sha256:" + b"0" * 64 + b"\n")
    with pytest.raises(ValueError, match="backslash escape"):
        _dockerfile_from_images(_read_dockerfile(dockerfile))


def test_dockerfile_base_images_are_pinned_to_sha256():
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", ":(glob,icase)**/*Dockerfile*"],
        cwd=PROJECT_ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    filenames = [name for name in result.stdout.split("\0") if name]
    assert filenames, "no tracked Dockerfile found"
    for filename in filenames:
        images = _dockerfile_from_images(_read_dockerfile(PROJECT_ROOT / filename))
        assert images, f"{filename}: no FROM instruction found"
        for image in images:
            assert re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", image), (
                f"{filename}: {image} requires a SHA-256 digest"
            )


def test_dependabot_excludes_interpreter_specific_lock_pairs():
    data = yaml.safe_load(DEPENDABOT_CONFIG.read_text(encoding="utf-8"))
    (pip_update,) = [
        update for update in data["updates"] if update["package-ecosystem"] == "pip"
    ]
    assert pip_update["directory"] == "/"
    assert set(pip_update["exclude-paths"]) == {
        f"requirements-{name}.{suffix}"
        for name in ("dev-py312", "dev-py313")
        for suffix in ("in", "txt")
    }


def test_required_lint_checks_python_311_locks():
    lint = yaml.safe_load((WORKFLOWS_DIR / "lint.yml").read_text())
    steps = lint["jobs"]["lint"]["steps"]
    assert [
        step["with"]["python-version"]
        for step in steps
        if step.get("uses", "").startswith("actions/setup-python@")
    ] == ["3.11"]
    check = next(
        step for step in steps if step.get("name") == "Check Python dependency locks"
    )
    assert "pip install --require-hashes -r requirements-pip-tools.txt" in check["run"]
    assert "bash scripts/compile_requirements.sh --check" in check["run"]


def test_derived_python_locks_have_a_scheduled_check():
    workflow = yaml.safe_load((WORKFLOWS_DIR / "derived-python-locks.yml").read_text())
    triggers = _on_section(workflow)
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"]
    assert workflow["permissions"] == {"contents": "read"}

    job = workflow["jobs"]["check"]
    assert job["strategy"]["fail-fast"] is False
    assert job["strategy"]["matrix"] == {"python-version": ["3.12", "3.13"]}
    checkout, setup, check = job["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"] == {"persist-credentials": False}
    assert setup["uses"].startswith("actions/setup-python@")
    assert setup["with"]["python-version"] == "${{ matrix.python-version }}"
    assert "pip install --require-hashes -r requirements-pip-tools.txt" in check["run"]
    assert "bash scripts/compile_requirements.sh --check" in check["run"]


def test_release_image_is_immutable_and_attested():
    path = WORKFLOWS_DIR / "image.yml"
    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    job = data["jobs"]["publish"]
    steps = job["steps"]
    image = next(step for step in steps if step.get("name") == "Define image name")
    metadata = next(step for step in steps if step.get("name") == "Image metadata")
    build_steps = [
        step for step in steps if "docker/build-push-action@" in step.get("uses", "")
    ]
    scan = next(
        step
        for step in steps
        if step.get("name") == "Block high-severity image vulnerabilities"
    )
    runtime_assets = next(
        step for step in steps if step.get("name") == "Verify runtime image assets"
    )
    push = next(step for step in steps if step.get("name") == "Push scanned image")
    provenance = next(
        step for step in steps if step.get("name") == "Attest image provenance"
    )
    sbom = next(step for step in steps if step.get("name") == "Attest SBOM")

    assert "type=raw,value=latest" not in text
    assert "latest=false" in text
    assert "${GITHUB_REPOSITORY_OWNER,,}" in image["run"]
    assert metadata["with"]["images"] == "${{ steps.image.outputs.name }}"
    assert len(build_steps) == 1
    assert (
        build_steps[0]["uses"]
        == "docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc"
    )
    assert build_steps[0]["with"]["load"] is True
    assert build_steps[0]["with"].get("push") is not True
    assert "sbom" not in build_steps[0]["with"]
    assert "provenance" not in build_steps[0]["with"]
    assert build_steps[0]["with"]["tags"] == "${{ steps.meta.outputs.tags }}"
    assert scan["with"]["image-ref"].endswith(":${{ steps.meta.outputs.version }}")
    assert scan["with"]["image-ref"].startswith("${{ steps.image.outputs.name }}:")
    assert runtime_assets["env"]["IMAGE_REF"] == scan["with"]["image-ref"]
    assert steps.index(runtime_assets) < steps.index(scan)
    assert "docker run --rm --entrypoint test" in runtime_assets["run"]
    assert "/app/app.py" in runtime_assets["run"]
    assert "/app/templates/index.html" in runtime_assets["run"]
    assert "/app/templates/role_access.html" in runtime_assets["run"]
    assert "/app/templates/dashboard.html" in runtime_assets["run"]
    assert "/app/static/js/landing_segments.js" in runtime_assets["run"]
    assert "/app/static/images/landing/urban.webp" in runtime_assets["run"]
    assert "/app/static/css/openleg.css" in runtime_assets["run"]
    assert PIP_ABSENT in runtime_assets["run"]
    assert job["env"]["TRIVY_IMAGE_SRC"] == "docker"
    assert push["env"]["IMAGE_TAGS"] == build_steps[0]["with"]["tags"]
    assert steps.index(scan) < steps.index(push)
    assert "docker push" in push["run"]
    assert "imagetools inspect" in push["run"]
    assert provenance["with"]["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert sbom["with"]["subject-digest"] == "${{ steps.push.outputs.digest }}"
    assert provenance["with"]["subject-name"] == "${{ steps.image.outputs.name }}"
    assert sbom["with"]["subject-name"] == "${{ steps.image.outputs.name }}"
    assert "docker/setup-buildx-action@" in text
    assert "sbom-path: sbom.cdx.json" in text
    assert "attest-build-provenance" in text
    assert "trivy-action@" in text

    dockerfile = DOCKERFILE.read_text(encoding="utf-8")
    assert "RUN test -f /app/app.py" in dockerfile
    assert "test -f /app/templates/dashboard.html" in dockerfile
    assert "test -f /app/static/css/openleg.css" in dockerfile


# pip vendors an old setuptools copy the image scan flags; the built images
# must not contain it.
PIP_ABSENT = (
    '--entrypoint python "${IMAGE_REF}" -c "import importlib.util, sys; '
    "sys.exit(importlib.util.find_spec('pip') is not None)\""
)


def test_mcp_sidecar_image_is_scanned_and_attested_like_the_release_image():
    data = yaml.safe_load((WORKFLOWS_DIR / "image.yml").read_text(encoding="utf-8"))
    main, job = data["jobs"]["publish"], data["jobs"]["publish-mcp"]
    steps = {step.get("name"): step for step in job["steps"]}
    order = [step.get("name") for step in job["steps"]]

    assert job["name"] == "publish-mcp-image"
    assert job["permissions"] == main["permissions"]
    assert job["env"] == main["env"]
    assert "needs" not in job
    assert (
        "${GITHUB_REPOSITORY_OWNER,,}/openleg-mcp" in steps["Define image name"]["run"]
    )
    build = steps["Build image"]
    main_build = next(s for s in main["steps"] if s.get("name") == "Build image")
    assert build["uses"] == main_build["uses"]
    assert build["with"]["file"] == "Dockerfile.mcp"
    assert "file" not in main_build["with"]
    assert build["with"]["load"] is True
    assert build["with"].get("push") is not True

    checks = steps["Verify sidecar image"]
    ref = "${{ steps.image.outputs.name }}:${{ steps.meta.outputs.version }}"
    assert checks["env"]["IMAGE_REF"] == ref
    for fragment in (
        '--entrypoint id "${IMAGE_REF}" -u',
        "/app/app.py",
        "import mcp_sidecar.server",
        "MCP sidecar is disabled",
        PIP_ABSENT,
    ):
        assert fragment in checks["run"]

    scan = steps["Block high-severity image vulnerabilities"]
    assert scan["with"]["image-ref"] == ref
    assert scan["with"]["exit-code"] == "1"
    assert scan["with"]["severity"] == "HIGH,CRITICAL"
    for name in ("Generate SBOM", "Push scanned image", "Attest image provenance"):
        main_step = next(s for s in main["steps"] if s.get("name") == name)
        assert steps[name] == main_step
    assert steps["Attest SBOM"] == next(
        s for s in main["steps"] if s.get("name") == "Attest SBOM"
    )
    assert (
        "image=${{ steps.image.outputs.name }}@${{ steps.push.outputs.digest }}"
        in (steps["Record immutable release identity"]["run"])
    )
    assert (
        order.index("Build image")
        < order.index("Verify sidecar image")
        < order.index("Block high-severity image vulnerabilities")
        < order.index("Push scanned image")
        < order.index("Attest image provenance")
    )

    dockerfile = (PROJECT_ROOT / "Dockerfile.mcp").read_text(encoding="utf-8")
    assert "apt-get upgrade -y" in dockerfile
    assert "USER 65534:65534" in dockerfile
    assert "COPY *.py" not in dockerfile
    assert "Local development only" not in dockerfile


def test_release_announcement_watchdog_contract():
    text = (WORKFLOWS_DIR / "release-announcement-watchdog.yml").read_text(
        encoding="utf-8"
    )
    data = yaml.safe_load(text)
    on = _on_section(data)
    assert set(on) == {"push", "release", "schedule", "workflow_dispatch"}
    assert on["schedule"] == [{"cron": "17 * * * *"}]
    assert data["jobs"]["watchdog"]["permissions"] == {
        "contents": "read",
        "discussions": "read",
        "issues": "write",
    }
    assert on["push"] == {"branches": ["main"]}
    assert on["release"]["types"] == ["published", "edited", "unpublished", "deleted"]
    assert data["concurrency"] == {
        "group": "release-announcement-watchdog",
        "cancel-in-progress": False,
    }
    for job in data["jobs"].values():
        for step in job["steps"]:
            assert "${{" not in step.get("run", "")
    # Forks have no production releases and often disable issues.
    assert (
        data["jobs"]["watchdog"]["if"] == "github.repository == 'Open-LEG-ch/openleg'"
    )
    script = data["jobs"]["watchdog"]["steps"][0]["run"]
    assert script.startswith("set -euo pipefail")
    assert "https://openleg.ch/health" in script
    assert "--max-time" in script
    assert "--retry 2" in script
    assert ".release.tag" in script
    assert "releases/tags/${tag}" in script
    assert "<!-- openleg-release:${RELEASE_ID} -->" in script
    assert 'select(.slug == "announcements" or .name == "Ankündigungen")' in script
    assert 'owner="${owner}"' in script
    assert 'name="${name}"' in script
    assert "discussions(first: 100, after: $after, categoryId: $categoryId)" in script
    assert "pageInfo { hasNextPage endCursor }" in script
    assert 'pagination_args=(-f after="${after}")' in script
    assert "pageInfo.hasNextPage" in script
    assert "pageInfo.endCursor" in script
    assert "GITHUB_STEP_SUMMARY" in script
    assert "<!-- openleg-release-watchdog -->" in script
    assert "state=open" in script
    assert "gh issue close" in script
    assert "--comment" in script
    assert "::error::" in script
    assert "::warning::" in script


@pytest.mark.parametrize(
    ("scenario", "age", "existing", "status", "action"),
    [
        ("unreachable", 10800, "different", 0, ""),
        ("missing", 10800, "different", 0, ""),
        ("null", 10800, "different", 0, ""),
        ("malformed", 10800, "", 5, ""),
        ("404", 10800, "", 0, "create"),
        ("draft", 10800, "", 0, "create"),
        ("api-error", 10800, "", 1, ""),
        ("no-thread", 1800, "", 0, ""),
        ("no-thread", 1801, "", 0, "create"),
        ("bare", 7200, "", 0, ""),
        ("bare", 7201, "", 0, "create"),
        ("renamed", 10800, "", 0, "create"),
        ("bare", 10800, "different", 0, "edit"),
        ("retitled", 10800, "different", 0, "edit"),
        ("marker-only", 10800, "different", 0, "edit"),
        ("community-only", 10800, "different", 0, "edit"),
        ("release-line-only", 10800, "different", 0, "edit"),
        ("marker-only", 7200, "", 0, ""),
        *[
            (f"bad-release:{field}:{value}", 10800, "different", 1, "")
            for field in ("html_url", "node_id", "published_at")
            for value in (
                "missing",
                "null",
                "empty",
                "number",
                "object",
                "array",
                "boolean",
            )
        ],
        ("bad-release:published_at:invalid", 10800, "different", 1, ""),
        ("bare", 10800, "same", 0, ""),
        ("enriched", 10800, "", 0, ""),
        ("enriched", 10800, "different", 0, "close"),
    ],
)
def test_release_watchdog_script(tmp_path, scenario, age, existing, status, action):
    """Execute shell with paginated API replies and capture every issue write."""
    from datetime import UTC, datetime

    workflow = yaml.safe_load(
        (WORKFLOWS_DIR / "release-announcement-watchdog.yml").read_text()
    )
    script = workflow["jobs"]["watchdog"]["steps"][0]["run"]
    release_url = "https://github.com/Open-LEG-ch/openleg/releases/tag/v0.1.24"
    thread_url = "https://github.com/Open-LEG-ch/openleg/discussions/743"
    body = (
        f"OpenLEG v0.1.24 ist veröffentlicht: {release_url}\n\n"
        "Fragen, Ideen und die aktuelle Arbeit der Community: "
        "https://openleg.ch/community\n\n<!-- openleg-release:RE_node -->"
    )
    if scenario == "enriched":
        body += "\nRelease highlights."
    if scenario == "marker-only":
        body = " \n\t<!-- openleg-release:RE_node --> \n"
    if scenario == "community-only":
        body = "Fragen, Ideen und die aktuelle Arbeit der Community: https://openleg.ch/community\n<!-- openleg-release:RE_node -->"
    if scenario == "release-line-only":
        body = f"OpenLEG v0.1.24 ist veröffentlicht: {release_url}\n<!-- openleg-release:RE_node -->"
    fixture = {
        "release": {
            "draft": scenario == "draft",
            "html_url": release_url,
            "node_id": "RE_node",
            "name": "Renamed release" if scenario == "renamed" else "v0.1.24",
            "published_at": datetime.fromtimestamp(2000000000 - age, tz=UTC).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            ),
        },
        "thread": {
            "title": "Neue Version: v0.1.24",
            "body": body.replace("\n\n", " \n\t"),
            "url": thread_url,
        },
    }
    if scenario == "retitled":
        fixture["thread"]["title"] = "Neue Version: v0.1.24 - Hinweise"
    if scenario.startswith("bad-release:"):
        _, field, value = scenario.split(":")
        if value == "missing":
            fixture["release"].pop(field)
        else:
            fixture["release"][field] = {
                "null": None,
                "empty": "",
                "number": 42,
                "object": {},
                "array": [],
                "boolean": True,
                "invalid": "not a timestamp",
            }[value]
    (tmp_path / "fixture.json").write_text(json.dumps(fixture))
    stub = r"""#!/usr/bin/env python3
import json, os, pathlib, sys
scenario = os.environ['SCENARIO']
exe = pathlib.Path(sys.argv[0]).name
if exe == 'date':
    print(2000000000)
    sys.exit(0)
if exe == 'curl':
    if scenario == 'unreachable':
        sys.exit(28)
    if scenario == 'malformed':
        print('not json')
    else:
        print(json.dumps({} if scenario == 'missing' else {
            'release': None if scenario == 'null' else {'tag': 'v0.1.24'}
        }))
    sys.exit(0)
args = sys.argv[1:]
log = pathlib.Path(os.environ['WRITES'])
if args[0] == 'issue':
    with log.open('a') as handle:
        handle.write(json.dumps(args) + '\n')
    if '--body-file' in args:
        body = pathlib.Path(args[args.index('--body-file') + 1]).read_text()
        pathlib.Path(os.environ['LAST_BODY']).write_text(body)
    sys.exit(0)
assert args[0] == 'api'
args = args[1:]
fixture = json.loads(pathlib.Path(os.environ['FIXTURE']).read_text())
endpoint = next((arg for arg in args if arg.startswith('repos/')), '')
if '/issues?' in endpoint:
    assert 'state=open' in endpoint
    existing = os.environ['EXISTING']
    issues = [{'number': 1, 'title': 'unrelated', 'body': 'Other issue'},
              {'number': 99, 'title': 'human issue', 'body': '<!-- openleg-release-watchdog -->',
               'user': {'login': 'contributor'}}]
    if existing:
        issues.append({'number': 42, 'user': {'login': 'github-actions[bot]'},
                       'title': os.environ.get('SAME_TITLE', 'old'),
                       'body': os.environ.get('SAME_BODY', '<!-- openleg-release-watchdog -->')})
    print(json.dumps([issues]))
elif endpoint:
    if scenario in ('404', 'api-error'):
        print('gh: Not Found (HTTP 404)' if scenario == '404'
              else 'gh: Forbidden (HTTP 403)', file=sys.stderr)
        sys.exit(1)
    print(json.dumps(fixture['release']))
elif any('discussionCategories(' in arg for arg in args):
    print('category_live')
else:
    assert 'categoryId=category_live' in args
    second = 'after=next_page' in args
    print(json.dumps({'data': {'repository': {'discussions': {
        'nodes': [fixture['thread']] if second and scenario != 'no-thread' else [],
        'pageInfo': {'hasNextPage': not second, 'endCursor': 'next_page'}
    }}}}))
"""
    for executable in ("curl", "gh", "date"):
        path = tmp_path / executable
        path.write_text(stub)
        path.chmod(0o755)
    summary = tmp_path / "summary"
    writes = tmp_path / "writes"
    last_body = tmp_path / "body"
    env = {
        **os.environ,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "SCENARIO": scenario,
        "EXISTING": existing,
        "FIXTURE": str(tmp_path / "fixture.json"),
        "WRITES": str(writes),
        "LAST_BODY": str(last_body),
        "GITHUB_REPOSITORY": "Open-LEG-ch/openleg",
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    if existing == "same":
        seed = subprocess.run(
            ["bash", "-c", script],
            check=False,
            env={**env, "EXISTING": ""},
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert seed.returncode == 0, seed.stderr
        call = json.loads(writes.read_text().splitlines()[0])
        env["SAME_TITLE"] = call[call.index("--title") + 1]
        env["SAME_BODY"] = last_body.read_text()
        writes.unlink()
        summary.write_text("")
    result = subprocess.run(
        ["bash", "-c", script],
        check=False,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == status, result.stderr
    calls = (
        [json.loads(line) for line in writes.read_text().splitlines()]
        if writes.exists()
        else []
    )
    assert [call[1] for call in calls] == ([action] if action else [])
    if action in ("create", "edit"):
        assert "::warning::" in result.stdout
        assert "<!-- openleg-release-watchdog -->" in last_body.read_text()
        assert "v0.1.24" in last_body.read_text()
    if action in ("edit", "close"):
        assert calls[0][2] == "42"
    if action == "close":
        assert "--comment" in calls[0]
    report = summary.read_text()
    assert all(field in report for field in ("Tag:", "Release:", "Thread:", "Verdict:"))
    expected_verdict = {
        "unreachable": "warning: production health unreachable",
        "missing": "warning: production release identity missing or null",
        "null": "warning: production release identity missing or null",
        "malformed": "failed: API or response error (5)",
        "404": "warning: no published Release",
        "draft": "warning: no published Release",
        "api-error": "failed: API or response error (1)",
        "no-thread": (
            "passed: announcement publication grace period"
            if age <= 1800
            else "warning: no announcement thread"
        ),
        "bare": (
            "passed: announcement enrichment grace period"
            if age <= 7200
            else "warning: announcement not enriched"
        ),
        "renamed": "warning: announcement not enriched",
        "retitled": "warning: announcement not enriched",
        **{
            name: (
                "passed: announcement enrichment grace period"
                if age <= 7200
                else "warning: announcement not enriched"
            )
            for name in ("marker-only", "community-only", "release-line-only")
        },
        "enriched": "passed: announcement enriched",
    }.get(scenario, "failed: API or response error (1)")
    assert [line for line in report.splitlines() if line.startswith("Verdict:")] == [
        f"Verdict: {expected_verdict}"
    ]
    if scenario in ("bare", "enriched"):
        assert release_url in report
        assert thread_url in report


def test_pip_installs_verify_hashes():
    scripts = PROJECT_ROOT / "scripts"
    paths = [
        *PROJECT_ROOT.glob("Dockerfile*"),
        *WORKFLOWS_DIR.glob("*.y*ml"),
        *(
            path
            for path in scripts.rglob("*")
            if path.is_file() and path.suffix in ("", ".sh")
        ),
    ]
    offenders = []
    for path in paths:
        text = path.read_text(encoding="utf-8").replace("\\\n", " ")
        for line in text.splitlines():
            if line.lstrip().startswith("#"):
                continue
            for command in re.split(r"&&|[;|]", line.partition(" #")[0]):
                install = re.search(r"\bpip(?:3(?:\.\d+)?)?\s+install\b(.*)", command)
                if install and "--require-hashes" not in install[1].split():
                    offenders.append(
                        f"{path.relative_to(PROJECT_ROOT)}: {line.strip()}"
                    )
    assert not offenders, offenders


def test_contributor_setup_installs_with_hashes(tmp_path):
    (tmp_path / ".venv").mkdir()
    with (
        patch("scripts.contributor_workbench.detect_python", return_value=(3, 11)),
        patch("scripts.contributor_workbench.subprocess.run") as run,
    ):
        run.return_value.returncode = 0
        assert setup_environment(tmp_path, dry_run=False) == 0

    run.assert_called_once_with(
        [
            ".venv/bin/python",
            "-m",
            "pip",
            "install",
            "--require-hashes",
            "-r",
            "requirements-dev.txt",
        ],
        cwd=tmp_path,
        check=False,
    )


@pytest.mark.parametrize(
    ("input_version", "committed_hash", "status", "diagnostic"),
    [
        ("1.0", "a", 0, ""),
        ("2.0", "a", 1, "compiled requirements differ"),
        ("1.0", "c", 1, "no longer available"),
        ("1.0", "", 1, "missing a committed hash"),
    ],
)
def test_requirements_check_compares_pins_and_committed_hashes(
    tmp_path, input_version, committed_hash, status, diagnostic
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "compile_requirements.sh"
    shutil.copyfile(PROJECT_ROOT / "scripts" / script.name, script)
    (tmp_path / ".pip-tools.toml").touch()
    suffix = "" if sys.version_info.minor == 11 else f"-py3{sys.version_info.minor}"
    lock = tmp_path / f"requirements-dev{suffix}.txt"
    lock.with_suffix(".in").write_text(f"demo=={input_version}\n")
    committed = "demo==1.0"
    if committed_hash:
        committed += f" \\\n    --hash=sha256:{committed_hash * 64}"
    lock.write_text(committed + "\n")
    if suffix:
        (tmp_path / "requirements-dev.txt").write_text(f"demo=={input_version}\n")
        (tmp_path / "requirements-dev.in").touch()

    # Stand in for the compiler's freshly resolved output, including a second
    # wheel hash. The real compiler is exercised by the lint job.
    compiler = tmp_path / "piptools.py"
    compiler.write_text(
        """
import sys
from pathlib import Path

args = sys.argv[1:]
assert "compile" in args and "--no-reuse-hashes" in args
seed = Path(args[args.index("--output-file") + 1])
assert seed.read_text().strip() == "demo==1.0"
pin = Path(args[-1]).read_text().strip()
hashes = ["--hash=sha256:" + digit * 64 for digit in "ab"]
separator = " " + chr(92) + "\\n    "
Path(args[args.index("--output-file") + 1]).write_text(
    separator.join([pin, *hashes]) + "\\n"
)
"""
    )

    result = subprocess.run(
        ["bash", script, "--check"],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{Path(sys.executable).parent}:{os.environ['PATH']}",
            "PYTHONPATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == status, result.stdout + result.stderr
    assert diagnostic in result.stderr
    assert lock.read_text() == committed + "\n"


@pytest.fixture
def local_lock_compiler(tmp_path):
    lock_python = os.environ.get("LOCK_TOOLS_PYTHON")
    if lock_python is None:
        pytest.skip("Set LOCK_TOOLS_PYTHON to a requirements-pip-tools.txt environment")
    minor = subprocess.check_output(
        [lock_python, "-c", "import sys; print(sys.version_info.minor)"],
        text=True,
        timeout=10,
    ).strip()

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "compile_requirements.sh"
    shutil.copyfile(PROJECT_ROOT / "scripts" / script.name, script)
    shutil.copyfile(PROJECT_ROOT / ".pip-tools.toml", tmp_path / ".pip-tools.toml")
    primary = tmp_path / "requirements-dev.txt"
    lock = primary if minor == "11" else tmp_path / f"requirements-dev-py3{minor}.txt"
    primary.with_suffix(".in").touch()
    primary.touch()
    index = tmp_path / "index"
    index.mkdir()

    def compile_locks(*args):
        return subprocess.run(
            ["bash", script, *args],
            cwd=tmp_path,
            env={
                **os.environ,
                "PATH": f"{Path(lock_python).parent}:{os.environ['PATH']}",
                "PIP_NO_INDEX": "1",
                "PIP_NO_CACHE_DIR": "1",
                "PIP_FIND_LINKS": str(index),
            },
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    return primary, lock, index, compile_locks


def _write_test_wheel(index, name, version):
    dist = f"{name}-{version}"
    wheel_path = index / f"{dist}-py3-none-any.whl"
    with ZipFile(wheel_path, "w") as wheel:
        wheel.writestr(
            f"{dist}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        wheel.writestr(
            f"{dist}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    return hashlib.sha256(wheel_path.read_bytes()).hexdigest()


@pytest.mark.parametrize("replacement_available", [True, False])
def test_regenerate_requirements_with_replaced_wheel(
    local_lock_compiler, replacement_available
):
    _, lock, index, compile_locks = local_lock_compiler
    lock.with_suffix(".in").write_text("demo==1.0\n")
    old_hash = "a" * 64
    committed = f"demo==1.0 --hash=sha256:{old_hash}\n"
    lock.write_text(committed)
    if replacement_available:
        replacement_hash = _write_test_wheel(index, "demo", "1.0")

    result = compile_locks()
    if replacement_available:
        assert result.returncode == 0, result.stderr
        assert "demo==1.0" in lock.read_text()
        assert f"--hash=sha256:{replacement_hash}" in lock.read_text()
        assert old_hash not in lock.read_text()
    else:
        assert result.returncode != 0
        assert "No matching distribution found for demo==1.0" in result.stderr
        assert lock.read_text() == committed


def test_derived_requirements_follow_primary_lock_only_bump(local_lock_compiler):
    primary, lock, index, compile_locks = local_lock_compiler
    if lock == primary:
        pytest.skip("Requires Python 3.12 or 3.13 lock tools")

    shared_input = primary.with_suffix(".in")
    shared_input.write_text("demo\nextra; python_version >= '3.12'\n")
    lock.with_suffix(".in").write_text(f"-r {shared_input.name}\n")
    _write_test_wheel(index, "extra", "1.0")
    old_hash = _write_test_wheel(index, "demo", "1.0")
    primary_only = 'primary-only==1.0 ; python_version == "3.11"\n'
    primary.write_text(f"demo==1.0 --hash=sha256:{old_hash}\n{primary_only}")
    result = compile_locks()
    assert result.returncode == 0, result.stderr
    result = compile_locks("--check")
    assert result.returncode == 0, result.stderr
    old_lock = lock.read_text()
    assert "demo==1.0" in old_lock and "extra==1.0" in old_lock

    new_hash = _write_test_wheel(index, "demo", "2.0")
    primary.write_text(f"demo==2.0 --hash=sha256:{new_hash}\n{primary_only}")
    result = compile_locks("--check")
    assert result.returncode == 1, result.stderr
    assert "committed only: demo==1.0" in result.stderr
    assert "compiled only: demo==2.0" in result.stderr
    assert lock.read_text() == old_lock

    result = compile_locks()
    assert result.returncode == 0, result.stderr
    assert "demo==2.0" in lock.read_text() and "extra==1.0" in lock.read_text()
    result = compile_locks("--check")
    assert result.returncode == 0, result.stderr


def test_ctl_package_metadata_uses_the_lock_input():
    with (PROJECT_ROOT / "pyproject.toml").open("rb") as file:
        config = tomllib.load(file)
    assert "dependencies" not in config["project"]
    assert "dependencies" in config["project"]["dynamic"]
    assert config["tool"]["setuptools"]["dynamic"]["dependencies"]["file"] == [
        "requirements-ctl.in"
    ]
