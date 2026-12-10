# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep URL credentials and typed addresses out of Gunicorn access and error records."""

from gunicorn.glogging import Logger

from private_http import protect_request_logs, redact_url_credentials

# Routes whose query string carries an address a person typed.
ADDRESS_QUERY_ROUTES = frozenset(
    {
        "/api/suggest_addresses",
        "/api/v1/address/profile",
        "/api/v1/address/suggest",
    }
)
ADDRESS_QUERY_PARAMETERS = frozenset({"address", "q"})


class PrivateAccessLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        protect_request_logs("gunicorn.error")

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        path = (environ.get("PATH_INFO") or "").rstrip("/")
        private_parameters = (
            ADDRESS_QUERY_PARAMETERS if path in ADDRESS_QUERY_ROUTES else frozenset()
        )
        # Include URI, Referer and environment/header atoms, even when a future
        # access format starts using fields beyond Gunicorn's defaults.
        for key, value in atoms.items():
            if isinstance(value, str):
                atoms[key] = redact_url_credentials(value, private_parameters)
        return atoms


logger_class = PrivateAccessLogger
