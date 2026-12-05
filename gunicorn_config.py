# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep URL credentials out of Gunicorn access and error records."""

from gunicorn.glogging import Logger

from private_http import protect_request_logs, redact_url_credentials


class PrivateAccessLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        protect_request_logs("gunicorn.error")

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        # Include URI, Referer and environment/header atoms, even when a future
        # access format starts using fields beyond Gunicorn's defaults.
        for key, value in atoms.items():
            if isinstance(value, str):
                atoms[key] = redact_url_credentials(value)
        return atoms


logger_class = PrivateAccessLogger
