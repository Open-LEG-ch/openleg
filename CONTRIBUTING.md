# Contributing to OpenLEG

Thank you for your interest in contributing to OpenLEG! This project is free, open-source public infrastructure for Swiss Lokale Elektrizitätsgemeinschaften (LEGs).

## Our Mission

Maximize the number of functioning LEGs in Switzerland. Maximize their autarky. Minimize their costs. Never sell citizen data.

## Code of Conduct

- Be respectful and constructive
- Swiss energy policy discussions are welcome
- Data sovereignty is non-negotiable
- Municipality-first, not EVU-first

## How to Contribute

### Reporting Bugs

Use the [bug report template](.github/ISSUE_TEMPLATE/bug_report.yml) and include:
- What happened vs what you expected
- Steps to reproduce
- Browser/OS if relevant

### Proposing Features

Use the [feature request template](.github/ISSUE_TEMPLATE/feature_request.yml) and:
- Explain the problem it solves
- Indicate feature discipline alignment
- Provide context (mockups, references, etc.)

### Research Contributions

Use the [research template](.github/ISSUE_TEMPLATE/research.yml) for:
- Public dataset corrections
- Regulatory source updates
- Technical evidence
- Documentation corrections

### Pull Requests

Small reproducible fixes can go straight to a focused PR with a regression
test. Discuss changes to allocation, reconciliation or rounding, VNB formats,
billing lifecycle, and schema or API contracts in an issue before implementation.

Follow the [issue and PR scope rules](docs/engineering-contract.md#issue-and-pr-scope):
keep each PR to one verifiable outcome, link its issue when there is one, and
track remaining work explicitly.

1. Fork the repository
2. Create a branch: `git checkout -b fix/issue-description`
3. Make your changes
4. Run the local gate: `scripts/tdd_cycle.sh gate`; include PostgreSQL validation when the change touches database behavior.
5. Commit with descriptive message
6. Push and create a Pull Request

AI-assisted or not, you own every hunk. Before opening the PR:

- Trace every caller and reuse the existing module or database seam before adding code or dependencies.
- Start with a failing behavior test. Never weaken, delete, or repurpose an existing case; add a case for new behavior.
- Test behavior through public interfaces or Flask's route map, not source text or comments.
- Tests that import or reload `app.py` must pin every environment variable the path reads, including variables expected to be empty.
- Do not catch setup or import failures and turn them into skips; broken fixtures must fail.
- A feature needs a production caller. Test-only reachability is not integration.
- For dependency replacements, compare randomized outputs against the replaced library before removing it.
- Do not report success unless the tested production path performed the work.

#### Review before merge

`main` does not require an approving review. OpenLEG has one maintainer with
write access, and GitHub does not let authors approve their own pull requests,
so a required approval would block every change the maintainer writes. These
controls apply to every change instead, including the maintainer's own:

- Branch protection requires the `ci/lint`, `ci/test` and `ci/security` checks
  on a branch that is up to date with `main`, linear history, and resolved
  review conversations. Administrators are not exempt. The same three checks
  also run on merge queue groups.
- Maintainer changes get an independent AI review of the whole diff, and
  CodeRabbit comments when its rate limit allows. Every finding is fixed or
  answered with a reason before its conversation is resolved.
- Security and privacy tests are checked by mutation, as described in the
  [engineering contract](docs/engineering-contract.md).

The maintainer reviews every outside contribution before it merges. This rule
will be revisited when a second person gets write access.

#### Commit Messages

- Use present tense: "Add feature" not "Added feature"
- Be concise but descriptive
- Reference issues with `Refs #123`. Use a closing keyword such as
  `Closes #123` only when the change completes the issue's acceptance criteria

#### Code Style

- Python 3.11 syntax. Contributor setup supports CPython 3.11, 3.12 and 3.13.
- Follow PEP 8 (enforced by ruff)
- Add type hints where helpful
- All `.py` files must have `# SPDX-License-Identifier: AGPL-3.0-or-later` header
- Swiss German text: use proper umlauts (ä, ö, ü), ss instead of ß

### Development Setup

Start with the [contributor onboarding guide](docs/contributor-onboarding.md) if this is your first change to OpenLEG.

```bash
# Clone repository
git clone https://github.com/Open-LEG-ch/openleg.git
cd openleg

# Create a virtual environment and install the matching lock
scripts/contribute setup
source .venv/bin/activate

# Run local tests, lint, formatting, and strict typing checks
scripts/tdd_cycle.sh gate
```

`bash scripts/strict_mypy.sh` runs the same pinned strict check as `ci/lint`.
Its explicit scope lives in `mypy-strict.ini`: money display, billing approval,
and their shared record types. Add modules there as their interfaces settle.
Imported modules are analysed without reporting their existing errors; this
does not claim strict coverage of storage or the whole application. Missing-stub
exceptions, if needed, must name individual modules and explain why. The older
non-strict CI check still covers its original four files.

The local gate can pass while PostgreSQL tests are skipped if `DATABASE_URL`
is unset. Follow the [disposable PostgreSQL 16 setup](docs/contributor-onboarding.md#postgresql-validation)
to execute them. SQL query doubles do not validate PostgreSQL parsing or behavior.
Never use a production database for tests.

### Updating Python dependencies

Add or update the pin in the matching `requirements*.in` file. Keep the
reason for any non-obvious pin beside it. The development input includes the
app, MCP and telemetry inputs. Setuptools reads the CLI package dependencies
from `requirements-ctl.in`, which Dependabot uses to regenerate the CLI lock.

Regenerate the locks on Linux x86_64. CPython 3.11 compiles the shared
locks and its development lock, `requirements-dev.txt`. CPython 3.12 and
3.13 each compile their own development lock from the same inputs. Use
separate virtual environments for the compiler.

```bash
(
  set -e
  lock_tools="$(mktemp -d)"
  trap 'rm -rf -- "$lock_tools"' EXIT
  for version in 3.11 3.12 3.13; do
    if ! command -v "python$version" >/dev/null; then
      printf 'Python %s is required to regenerate dependency locks.\n' "$version" >&2
      exit 1
    fi
    "python$version" -m venv "$lock_tools/$version"
    "$lock_tools/$version/bin/python" -m pip install --require-hashes -r requirements-pip-tools.txt
    PATH="$lock_tools/$version/bin:$PATH" bash scripts/compile_requirements.sh
  done
)
```

`.pip-tools.toml` configures pip-tools to emit hashes and use wheels only.
The compiler starts from the committed versions and fetches fresh hashes.
It replaces the locks after compilation succeeds. Review changes to pins
and hashes before committing the inputs and outputs together.

Required CI checks the Python 3.11 locks with `--check`. The check compares
resolved packages, versions and install options, and verifies that every
committed hash is still available. The index can have additional hashes for
the same pins.

Dependabot compiles with Python 3.11 and skips the 3.12 and 3.13 pairs. The
daily **Derived Python locks** workflow checks those pairs on their matching
interpreters. Packages shared with the 3.11 development lock use its versions,
so a lock-only bump can also make a derived lock stale. Regenerate both locks
with the loop above. You can also run the workflow manually after updating a lock.

### Testing

- Use small red, green, refactor slices
- Keep the test that exposed each non-trivial bug
- Run `scripts/tdd_cycle.sh gate` before every PR
- For database changes, run the relevant PostgreSQL tests and check that their
  results say `PASSED`, not `SKIPPED`. See the onboarding guide for the database
  privileges, cleanup and additional CI checks.

#### Parser fuzzing

`tests/test_e66_fuzz.py` runs `tests/fuzz_e66.py` with
[Atheris](https://github.com/google/atheris) for a bounded number of inputs
against the E66 parsers and the meter-data upload parsers. Atheris is not in
`requirements-dev.txt`: version 3.0.0 has wheels only for CPython 3.11 to 3.13
on Linux x86_64 (glibc). Its hashed lock is `requirements-fuzz.txt`. Without it,
the tests that need Atheris are skipped locally. CI installs it and sets
`OPENLEG_REQUIRE_ATHERIS=1`, so there they fail instead.

To run a longer campaign on a supported platform:

```bash
python -m pip install --require-hashes -r requirements-fuzz.txt
mkdir -p /tmp/e66-crashes
PYTHONPATH=. python tests/fuzz_e66.py -max_total_time=600 \
  -artifact_prefix=/tmp/e66-crashes/
```

Given only options, the harness seeds a temporary corpus from the valid
fixtures and `tests/fixtures/e66_fuzz/`. To replay a failure, pass the saved
input file: `PYTHONPATH=. python tests/fuzz_e66.py /tmp/e66-crashes/crash-<hash>`.
Runs with the same `-seed` can produce different corpora, so keep the input.
Add it to `tests/fixtures/e66_fuzz/` with a regression test in
`tests/test_e66_fuzz.py`.

### Security vulnerabilities

Follow [SECURITY.md](SECURITY.md) to report vulnerabilities privately. Do not
include credentials or customer data in a public issue or pull request.

### Documentation

- Update README.md for user-facing changes
- Update architecture or system docs for structural changes
- Document new API endpoints
- Swiss German for user-facing text
- Follow the public rules in `docs/engineering-contract.md`
- Follow `docs/frontend-build.md` when changing templates, styles, or CSS utilities

## License

By contributing, you agree that your contributions will be licensed under AGPL-3.0-or-later.

## Questions?

- Ask usage and setup questions in [Q&A](https://github.com/Open-LEG-ch/openleg/discussions/categories/q-a).
- Share feature ideas in [Discussions](https://github.com/Open-LEG-ch/openleg/discussions). Open an issue when the work is concrete enough to track.
- Check existing issues, pull requests and discussions before starting a new thread.

Thank you for helping build free infrastructure for Switzerland's energy future! 🇨🇭⚡
