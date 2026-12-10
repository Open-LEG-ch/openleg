# openleg-ctl

`openleg-ctl` reads the operator API and previews every write that supports a
dry run. It cannot submit business writes. `scripts/openleg` remains the self-host lifecycle tool.

## Installation

Use Python 3.11 or later. On the [GitHub Releases page](https://github.com/Open-LEG-ch/openleg/releases),
copy the wheel's download URL. For example, to install version 0.2.0:

```sh
python -m pip install https://github.com/Open-LEG-ch/openleg/releases/download/v0.2.0/openleg_ctl-0.2.0-py3-none-any.whl
```

To check the downloads before installing, save the wheel, source distribution
and `SHA256SUMS` from the same Release to one directory. The checksum file
covers both distributions.

```sh
sha256sum --check SHA256SUMS && python -m pip install ./openleg_ctl-0.2.0-py3-none-any.whl
```

For a Release with a Sigstore bundle, verify the build provenance with the
GitHub CLI. Replace `X.Y.Z` with the release version. The signer workflow and
source ref make the check reject provenance from any other workflow or tag. The
subshell stops at the first failed check and returns a non-zero status.

```sh
version=X.Y.Z
(
  for file in "openleg_ctl-${version}-py3-none-any.whl" "openleg_ctl-${version}.tar.gz"; do
    gh attestation verify "$file" --repo Open-LEG-ch/openleg \
      --signer-workflow Open-LEG-ch/openleg/.github/workflows/release-ctl.yml \
      --source-ref "refs/tags/v${version}" || exit 1
  done
)
```

For offline verification, save `openleg_ctl-X.Y.Z.sigstore.json` from the same
Release. While online, fetch the verification trust roots with
`gh attestation trusted-root > trusted_root.jsonl`. Then use the bundle and
trusted roots for either distribution.

```sh
version=X.Y.Z
gh attestation verify "openleg_ctl-${version}-py3-none-any.whl" \
  --repo Open-LEG-ch/openleg \
  --signer-workflow Open-LEG-ch/openleg/.github/workflows/release-ctl.yml \
  --source-ref "refs/tags/v${version}" \
  --bundle "openleg_ctl-${version}.sigstore.json" \
  --custom-trusted-root trusted_root.jsonl
```

From a source checkout, run:

```sh
python -m pip install .
```

Before tagging a release, set `[project].version` in `pyproject.toml` to the
tag's version without the leading `v`. Wait for the asset upload to finish
before publishing the draft Release.

For a manual retry, use the release tag as both the workflow ref and the tag
input so the attestation identifies the source used for the build. Tags that
predate the hashed release locks run the earlier workflow saved in the tag.

```sh
version=X.Y.Z
gh workflow run release-ctl.yml --ref "v${version}" -f "tag=v${version}"
```

## Usage

The CLI uses the standard library HTTP client, PyYAML and jsonschema. It does not
install or import the MCP SDK. The wheel includes the authoritative operator
contract from `docs/openapi/operator-v1.yaml`. A command's `--help` shows each
flag's description from that contract, the same text MCP hosts receive, with one
exception: the MCP case-response tool requires an idempotency key even for a dry
run, which the CLI and HTTP API do not, and its description says so.

Set `OPENLEG_URL` to the server origin (for example `https://openleg.example`).
Supply `OPENLEG_TOKEN` through your secret manager or shell environment. There
is no token flag or keyring integration; keyring is not a project dependency.
Use HTTPS outside local development. Redirects and ambient HTTP proxies are
not followed. Each request has a 15-second socket timeout; there are no retries.

```sh
openleg-ctl --help
openleg-ctl listPeriods --community-id leg-1 --limit 10 --json
openleg-ctl listPeriods --community-id leg-1 --cursor 42 --json
openleg-ctl submitFormation-preview --community-id leg-1
openleg-ctl submitMembershipMutation-preview --community-id leg-1 \
  --mutation-id change-1 --participant-id building-7 --mutation-type change \
  --effective-date 2026-12-01 --source-agreement-id agreement-1 \
  --after '{"role":"member"}' --json
openleg-ctl respondInvoiceCase-preview --community-id leg-1 --case-id 42 \
  --message "Checked." --status acknowledged
openleg-ctl confirmPaymentMatch-preview --community-id leg-1 --entry-id 7 \
  --invoice-id 42 --idempotency-key payment-7
```

Read command names are the contract's exact `operationId`, including its
capitalisation. `listCalculatedDeliverys`, the old misspelled name of
`listCalculatedDeliveries`, still works for one release after the rename but
is no longer listed. Operations supporting `dry_run` get only an
`operationId-preview` command. These commands always send `dry_run=true`;
there is no override. Use each command's `--help` for its capability and inputs.
Input flags are lowercase and replace underscores with hyphens. Header inputs
such as `Idempotency-Key` become flags like `--idempotency-key` and are sent
as request headers. Object and array inputs use JSON.

Every command accepts `--url` to override `OPENLEG_URL` and `--json` for compact
machine-readable output. Without `--json`, output is indented JSON for reading
in a terminal. Collections return one page and its `next_cursor`; pass that
cursor unchanged on the next invocation. `listFormations` and `listMemberships`
have no pagination: they return only the latest 20 submissions and the latest
100 mutations. Older records cannot be fetched through these commands.

Success exits 0. API, configuration and network failures exit 1 and print a
JSON object on stderr containing `code`. Argument errors exit 2 and print
`invalid_arguments` without repeating supplied values. API codes come from
the contract; unrecognised responses use `operator_error`. `network_error`
means no usable HTTP response arrived. A 429 includes `retry_after` in seconds.
Tokens are redacted from output, and upstream error messages are discarded.

Previews need the corresponding mutate capability. They validate current
state without storing packages, cases, events, deliveries or idempotency
records. Credential usage accounting still applies. A preview reserves nothing.
