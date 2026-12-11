# SPDX-License-Identifier: AGPL-3.0-or-later
"""Keep URL credentials and typed addresses out of Gunicorn access and error records."""

from urllib.parse import unquote

from gunicorn.glogging import Logger
from gunicorn.util import split_request_uri

from private_http import (
    ADDRESS_QUERY_PARAMETERS,
    is_address_query_route,
    mentions_address_route,
    protect_request_logs,
    redact_address_text,
    redact_url_credentials,
)


def _access_path(req, environ):
    # Gunicorn's own error responses build an environ without PATH_INFO. Its
    # parsed request path also covers absolute-form targets (http://host/path),
    # and its URI parser keeps a leading // in the path instead of a host.
    if environ.get("PATH_INFO"):
        return environ["PATH_INFO"]
    path = (
        getattr(req, "path", None)
        or split_request_uri(environ.get("RAW_URI") or "").path
    )
    return unquote(path)


class PrivateAccessLogger(Logger):
    def setup(self, cfg):
        super().setup(cfg)
        protect_request_logs("gunicorn.error")

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        address_request = is_address_query_route(_access_path(req, environ))
        # Include URI, Referer and environment/header atoms, even when a future
        # access format starts using fields beyond Gunicorn's defaults. A Referer
        # can name an address route while the request itself does not.
        for key, value in atoms.items():
            if not isinstance(value, str):
                continue
            if not (address_request or mentions_address_route(value)):
                atoms[key] = redact_url_credentials(value)
            elif key == "r":
                # Gunicorn splits the request line on spaces, so its target
                # holds no decoded space and its protocol can stay.
                atoms[key] = redact_url_credentials(value, ADDRESS_QUERY_PARAMETERS)
            else:
                # A header such as Referer can carry a decoded address with
                # spaces, so hide everything from the address value onwards.
                atoms[key] = redact_address_text(value)
        return atoms


logger_class = PrivateAccessLogger
