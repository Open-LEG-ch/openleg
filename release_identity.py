# SPDX-License-Identifier: AGPL-3.0-or-later
"""The verified release tuple supplied by operations, never inferred from Git."""

import re
from dataclasses import asdict, dataclass

from flask import current_app

# The MCP sidecar image has no Flask code and keeps a copy of this pattern
# (mcp_sidecar.server.RELEASE_TAG_PATTERN); a test keeps the two equal.
TAG_PATTERN = r"v[0-9]+\.[0-9]+\.[0-9]+"


@dataclass(frozen=True)
class ReleaseIdentity:
    tag: str
    source_sha: str
    image_digest: str

    @property
    def source_url(self):
        return f"https://github.com/Open-LEG-ch/openleg/tree/{self.source_sha}"

    @property
    def release_url(self):
        return f"https://github.com/Open-LEG-ch/openleg/releases/tag/{self.tag}"

    def as_dict(self):
        return asdict(self)


def from_config(config):
    values = [
        config.get(key, "")
        for key in (
            "OPENLEG_RELEASE_TAG",
            "OPENLEG_RELEASE_SHA",
            "OPENLEG_RELEASE_IMAGE_DIGEST",
        )
    ]
    if not any(values):
        return None
    patterns = (TAG_PATTERN, r"[0-9a-f]{40}", r"sha256:[0-9a-f]{64}")
    if not all(
        isinstance(value, str) and re.fullmatch(pattern, value)
        for pattern, value in zip(patterns, values)
    ):
        raise ValueError(
            "release identity requires a valid tag, full SHA and image digest"
        )
    return ReleaseIdentity(*values)


def template_context():
    return {"release_identity": current_app.config.get("RELEASE_IDENTITY")}
