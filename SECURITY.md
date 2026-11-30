# Security policy

## Supported versions

OpenLEG supports the [latest published release](https://github.com/Open-LEG-ch/openleg/releases/latest)
and the `main` branch for security fixes. Include the release tag or commit
SHA when you report a vulnerability.

## Scope

This policy covers the OpenLEG software in this repository. Self-hosted
deployments are operated by their owners. Report issues specific to a
self-hosted instance to its operator, and report flaws in the OpenLEG software
through the channels below. See the [repository boundary](docs/repo-boundary.md).

## Reporting a vulnerability

Use **Report a vulnerability** in the repository's
[Security tab](https://github.com/Open-LEG-ch/openleg/security) when private
vulnerability reporting is enabled. If the option is unavailable, email
[hallo@openleg.ch](mailto:hallo@openleg.ch).

Describe what you found, how to reproduce it, and what impact it could have.
Redact credentials and personal data. Keep vulnerability details out of
public issues and pull requests.

## What to expect

We aim to acknowledge your report through the channel you used. We may ask for
more information to assess the issue. Please keep the details private while
we investigate and coordinate when to disclose the issue publicly.

## Application controls

The shared Flask rate limiter uses the resolved client address. See
[client address forwarding](docs/client-address-forwarding.md) for how the
application resolves that address behind a proxy.
