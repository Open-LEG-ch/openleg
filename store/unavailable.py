# SPDX-License-Identifier: AGPL-3.0-or-later
"""Signal a failed read that a caller must not mistake for missing data."""


class PublicDataUnavailable(RuntimeError):
    """A public data read could not be completed."""
