# SPDX-License-Identifier: AGPL-3.0-or-later
"""Config validation tests for deployment artifacts."""

import os
import re
from pathlib import Path

import pytest
import yaml
from packaging.version import Version

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestCaddyfile:
    """Validate Caddyfile has correct domain blocks."""

    @pytest.fixture(autouse=True)
    def load_caddyfile(self):
        path = os.path.join(PROJECT_ROOT, "Caddyfile")
        with open(path) as f:
            self.content = f.read()

    def test_no_wildcard(self):
        assert "*.openleg.ch" not in self.content

    def test_no_private_gateway_subdomain(self):
        assert "claw.openleg.ch" not in self.content

    def test_has_api_subdomain(self):
        assert "api.openleg.ch" in self.content

    def test_no_insights_subdomain(self):
        assert "insights.openleg.ch" not in self.content

    def test_has_bare_domain(self):
        assert "openleg.ch" in self.content

    def test_www_redirect(self):
        assert "www.openleg.ch" in self.content
        assert "redir" in self.content


class TestDockerCompose:
    """Validate docker-compose.yml structure."""

    @pytest.fixture(autouse=True)
    def load_compose(self):
        path = os.path.join(PROJECT_ROOT, "docker-compose.yml")
        with open(path) as f:
            self.config = yaml.safe_load(f)

    def test_services(self):
        assert set(self.config["services"]) == {
            "flask",
            "migrate",
            "postgres",
            "redis",
            "caddy",
        }

    def test_app_waits_for_owner_migration_without_owner_credentials(self):
        services = self.config["services"]
        flask = services["flask"]
        migrate = services["migrate"]
        assert (
            flask["depends_on"]["migrate"]["condition"]
            == "service_completed_successfully"
        )
        assert migrate["depends_on"]["postgres"]["condition"] == "service_healthy"
        assert "MIGRATION_DATABASE_URL=" in flask["environment"]
        assert "OPENLEG_DB_OWNER_PASSWORD=" in flask["environment"]
        assert "POSTGRES_PASSWORD=" in flask["environment"]
        assert any(
            e.startswith("DATABASE_URL=postgresql://openleg_app:")
            for e in flask["environment"]
        )
        assert any(
            e.startswith("MIGRATION_DATABASE_URL=postgresql://openleg_owner:")
            for e in migrate["environment"]
        )

    def test_flask_healthcheck(self):
        flask = self.config["services"]["flask"]
        assert "healthcheck" in flask

    def test_postgres_healthcheck(self):
        pg = self.config["services"]["postgres"]
        assert "healthcheck" in pg

    def test_caddy_depends_on_flask(self):
        caddy = self.config["services"]["caddy"]
        deps = caddy.get("depends_on", {})
        assert "flask" in deps

    def test_database_url_set(self):
        flask = self.config["services"]["flask"]
        env = flask.get("environment", [])
        db_urls = [e for e in env if "DATABASE_URL" in str(e)]
        assert len(db_urls) > 0


class TestEnvExample:
    """Validate documented env contract."""

    @pytest.fixture(autouse=True)
    def load_env_example(self):
        path = os.path.join(PROJECT_ROOT, ".env.example")
        with open(path) as f:
            self.content = f.read()

    def test_postgres_identity_is_explicit(self):
        assert "POSTGRES_USER=" in self.content
        assert "POSTGRES_DB=" in self.content


class TestDeployScript:
    """Validate deploy.example.sh public deploy template."""

    @pytest.fixture(autouse=True)
    def load_deploy(self):
        path = os.path.join(PROJECT_ROOT, "deploy.example.sh")
        with open(path) as f:
            self.content = f.read()

    def test_has_required_env_contract(self):
        assert "DEPLOY_HOST" in self.content
        assert "REMOTE_DIR" in self.content

    def test_uses_rsync(self):
        assert "rsync" in self.content
        assert "-az" in self.content

    def test_delete_is_opt_in_and_protects_data(self):
        # --delete must not be unconditional; it is gated behind RSYNC_DELETE.
        assert "rsync -az --delete" not in self.content
        assert "RSYNC_DELETE" in self.content
        # Production-only data must always be excluded from the mirror.
        for protected in ("backups/", "*.sql", "*.sql.gz"):
            assert protected in self.content

    def test_runs_compose_build(self):
        assert "docker compose" in self.content
        assert "--build" in self.content


class TestDockerfile:
    """Validate Dockerfile build config."""

    @pytest.fixture(autouse=True)
    def load_dockerfile(self):
        path = os.path.join(PROJECT_ROOT, "Dockerfile")
        with open(path) as f:
            self.content = f.read()

    def test_uses_gunicorn(self):
        assert "gunicorn" in self.content

    def test_exposes_5000(self):
        assert "EXPOSE 5000" in self.content

    def test_python_311(self):
        assert "python:3.11" in self.content

    def test_gthread_workers(self):
        assert "gthread" in self.content

    def test_the_server_runs_as_a_non_root_user(self):
        """Trivy DS-0002: the final stage must drop root before gunicorn starts."""
        instructions = [
            line.split(None, 1)
            for line in self.content.splitlines()
            if line and not line[0].isspace() and not line.startswith("#")
        ]
        users = [i for i, parts in enumerate(instructions) if parts[0] == "USER"]
        cmd = next(i for i, parts in enumerate(instructions) if parts[0] == "CMD")

        assert users, "Dockerfile never sets USER"
        last_user = users[-1]
        assert last_user < cmd
        assert instructions[last_user][1].strip() not in {"root", "0", "0:0"}
        assert not any(parts[0] == "RUN" for parts in instructions[last_user:cmd])

    def test_the_service_user_has_a_writable_home(self):
        """Gunicorn's control server writes under $HOME; without one it logs
        Permission denied at every start."""
        logical = self.content.replace("\\\n", " ")
        useradd = next(line for line in logical.splitlines() if "useradd" in line)

        assert "--create-home" in useradd
        assert "--no-create-home" not in useradd

    @pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.mcp"])
    def test_explicitly_upgrades_cve_vulnerable_build_deps(self, dockerfile):
        """Issue #307: Trivy blocked vendored jaraco.context and wheel.

        Setuptools 84 removes the vulnerable jaraco.context copy and vendors a
        fixed wheel version.
        """
        with open(os.path.join(PROJECT_ROOT, dockerfile)) as handle:
            instructions = handle.read().replace("\\\n", " ")
        lock = "requirements-bootstrap.txt"
        assert re.search(rf"^COPY .*\b{re.escape(lock)}\b", instructions, re.MULTILINE)
        assert re.search(
            rf"\bpip install\b[^\n;&|]*--require-hashes\s+-r {re.escape(lock)}\b",
            instructions,
        )

        with open(os.path.join(PROJECT_ROOT, lock)) as handle:
            requirements = handle.read().replace("\\\n", " ")
        pin = re.search(
            r"^setuptools==(\S+)[ \t]+--hash=sha256:[0-9a-f]{64}\b",
            requirements,
            re.MULTILINE,
        )
        assert pin and Version(pin[1]) >= Version("84.0.0")

    @pytest.mark.parametrize("dockerfile", ["Dockerfile", "Dockerfile.mcp"])
    def test_runtime_image_drops_pip_after_installing(self, dockerfile):
        """pip 26.3 vendors setuptools 70.3.0 (CVE-2025-47273) and lists it in
        its SBOM, so Trivy blocks the image. Nothing runs pip at runtime."""
        with open(os.path.join(PROJECT_ROOT, dockerfile)) as handle:
            instructions = handle.read().replace("\\\n", " ")
        install = next(
            line
            for line in instructions.splitlines()
            if line.startswith("RUN ") and "requirements-bootstrap.txt" in line
        )
        steps = [step.strip() for step in install.removeprefix("RUN ").split("&&")]
        assert steps[-1] == "python -m pip uninstall --yes pip"
        assert all("pip install" in step for step in steps[:-1])


@pytest.mark.parametrize("overlay", [None, "docker-compose.quickstart.yml"])
def test_compose_requires_split_passwords_before_initializing_postgres(overlay):
    root = Path(PROJECT_ROOT)
    configs = ["docker-compose.yml"]
    if overlay:
        configs.append(overlay)
    environment = {}
    for file in configs:
        services = yaml.safe_load((root / file).read_text())["services"]
        for service, config in services.items():
            env = config.get("environment", {})
            if isinstance(env, list):
                env = dict(item.split("=", 1) for item in env)
            environment.setdefault(service, {}).update(env)

    for service, key, variable in (
        ("postgres", "POSTGRES_PASSWORD", "POSTGRES_PASSWORD"),
        ("postgres", "OPENLEG_DB_OWNER_PASSWORD", "OPENLEG_DB_OWNER_PASSWORD"),
        ("postgres", "OPENLEG_APP_DB_PASSWORD", "OPENLEG_APP_DB_PASSWORD"),
        ("migrate", "MIGRATION_DATABASE_URL", "OPENLEG_DB_OWNER_PASSWORD"),
        ("flask", "DATABASE_URL", "OPENLEG_APP_DB_PASSWORD"),
    ):
        assert re.search(r"\$\{" + variable + r":\?[^}]+\}", environment[service][key])
