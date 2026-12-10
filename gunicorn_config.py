# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep URL credentials and typed addresses out of Gunicorn access and error records."""

from urllib.parse import unquote

from gunicorn.glogging import Logger

from private_http import (
    ADDRESS_QUERY_PARAMETERS,
    is_address_query_route,
    protect_request_logs,
    redact_url_credentials,
)


class PrivateAccessLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        protect_request_logs("gunicorn.error")

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        # Gunicorn's own error responses build an environ without PATH_INFO.
        path = environ.get("PATH_INFO") or unquote(
            (environ.get("RAW_URI") or "").partition("?")[0]
        )
        private_parameters = (
            ADDRESS_QUERY_PARAMETERS if is_address_query_route(path) else frozenset()
        )
        # Include URI, Referer and environment/header atoms, even when a future
        # access format starts using fields beyond Gunicorn's defaults.
        for key, value in atoms.items():
            if isinstance(value, str):
                atoms[key] = redact_url_credentials(value, private_parameters)
        return atoms


logger_class = PrivateAccessLogger
