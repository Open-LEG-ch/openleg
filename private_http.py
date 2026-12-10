# SPDX-License-Identifier: AGPL-3.0-or-later
"""Private-response HTTP policy and inventory of credential-bearing paths.

One module decides which responses are private and stamps both headers
(`Cache-Control: no-store`, `Referrer-Policy: no-referrer`). The application
calls `apply_private_response_headers` once per response after the security
middleware, so route handlers never mark responses one by one.
"""

import logging
import re
import traceback
from bisect import bisect_left
from urllib.parse import unquote

from flask import Flask, request, session

PRIVATE_RESPONSE_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
}

# Each prefix precedes a bearer credential in a path segment.
TOKEN_PATH_PREFIXES = (
    "/confirm/",
    "/dashboard/access/",
    "/gemeinde/access/",
    "/interest/confirm/",
    "/registry/verify/",
    "/unsubscribe/",
    "/utility/access/",
    "/verein/bestaetigen/",
    "/verein/mitglied/zugang/",
)
SENSITIVE_QUERY_PARAMETERS = frozenset(
    {
        "access_token",
        "client_secret",
        "code",
        "code_verifier",
        "id_token",
        "password",
        "refresh_token",
        "secret",
        "state",
        "token",
        "verification_token",
    }
)

# Routes whose query string carries an address a person typed.
ADDRESS_QUERY_ROUTES = frozenset(
    {
        "/api/suggest_addresses",
        "/api/v1/address/profile",
        "/api/v1/address/suggest",
    }
)
ADDRESS_QUERY_PARAMETERS = frozenset({"address", "q"})

# Werkzeug can redirect paths with repeated slashes to a credential route.
_TOKEN_PATH = re.compile(
    r"(?<!/)(?:"
    + "|".join(re.escape(prefix).replace("/", "/+") for prefix in TOKEN_PATH_PREFIXES)
    + ")"
)
_QUERY_CREDENTIAL = re.compile(
    r"(?<![^?&\s\"'])(?:" + "|".join(sorted(SENSITIVE_QUERY_PARAMETERS)) + r")="
)

# Werkzeug can decode escaped quotes inside the target before logging it.
# Only quotes at the end of a log field delimit the value.
_CLOSING_QUOTE = r"""["']\)*(?:\s|$)"""
_PATH_VALUE = re.compile(rf"(?:(?!{_CLOSING_QUOTE})[^/?#\s\x1b])*", re.ASCII)
_QUERY_VALUE = re.compile(rf"(?:(?!{_CLOSING_QUOTE})[^&#\s\x1b])*", re.ASCII)
_PERCENT_ESCAPE = re.compile(r"%([0-9a-fA-F]{2})")
_ADDRESS_ROUTE_MENTION = re.compile(
    "(?:"
    + "|".join(
        re.escape(route).replace("/", "/+") for route in sorted(ADDRESS_QUERY_ROUTES)
    )
    + r")/*(?=[?#\s\"']|$)"
)
# These two static POST routes share a token prefix but carry no credential.
_STATIC_TOKEN_ROUTES = frozenset(
    {"/dashboard/access/request", "/gemeinde/access/request"}
)


# Token-bearing and member-only surfaces are private with or without a session.
_PRIVATE_PATH_PREFIXES = TOKEN_PATH_PREFIXES + (
    "/utility/login",
    "/utility/logout",
    "/api/meter-data/upload",
    "/meter-upload",
    "/api/formation/optimize",
    "/api/referral/stats/",
    "/verein/beitreten",
    "/verein/vorstand",
    "/verein/mitglied",
    "/admin/",
    "/api/operator/",
    "/api/telemetry/",
    "/api/equipment/",
    "/api/admin/advisories/",
    "/dashboard/invoices",
    "/dashboard/contacts",
    "/dashboard/equipment",
    "/dashboard/telemetry",
    "/leg/document/",
    "/leg/community/",
)

# Resident and LEG operator surfaces turn private once a dashboard session exists.
_DASHBOARD_SESSION_PATHS = frozenset(
    {
        "/dashboard",
        "/dashboard/export",
        "/dashboard/profile",
        "/leg/dashboard",
    }
)
_DASHBOARD_SESSION_PREFIXES = ("/leg/community/",)

_MUNICIPALITY_SESSION_PATHS = frozenset({"/gemeinde/dashboard"})


def _decode_log_view(value, offsets):
    """Decode one layer for matching ASCII URL syntax, retaining source offsets."""
    pieces = []
    decoded_offsets = [0]
    cursor = 0
    for escape in _PERCENT_ESCAPE.finditer(value):
        pieces.extend((value[cursor : escape.start()], chr(int(escape[1], 16))))
        decoded_offsets.extend(offsets[cursor + 1 : escape.start() + 1])
        decoded_offsets.append(offsets[escape.end()])
        cursor = escape.end()
    if not cursor:
        return value, offsets
    pieces.append(value[cursor:])
    decoded_offsets.extend(offsets[cursor + 1 :])
    return "".join(pieces), decoded_offsets


def _credential_end(views, start, delimiter, value_pattern):
    # Use the first layer containing the delimiter. Decoding the value further
    # could interpret an escaped slash or ampersand as the end of a credential.
    for decoded, offsets in views:
        position = bisect_left(offsets, start)
        if offsets[position] == start and decoded[position - 1] == delimiter:
            return offsets[value_pattern.match(decoded, position).end()]


def _query_parameter_pattern(names):
    return re.compile(
        r"(?<![^?&\s\"'])(?:" + "|".join(map(re.escape, sorted(names))) + r")="
    )


def redact_url_credentials(value: str, private_parameters=frozenset()) -> str:
    """Replace credential values while preserving the surrounding log text.

    `private_parameters` names further query parameters to hide, such as the
    address a caller typed into a lookup route.
    """
    decoded, offsets = value, range(len(value) + 1)
    views = []
    spans = set()
    patterns = [(_TOKEN_PATH, _PATH_VALUE), (_QUERY_CREDENTIAL, _QUERY_VALUE)]
    if private_parameters:
        patterns.append((_query_parameter_pattern(private_parameters), _QUERY_VALUE))
    for _ in range(8):
        views.append((decoded, offsets))
        for prefix, value_pattern in patterns:
            for match in prefix.finditer(decoded):
                start = offsets[match.end()]
                end = _credential_end(views, start, match[0][-1], value_pattern)
                if (
                    prefix is _TOKEN_PATH
                    and re.sub("/+", "/", match[0]) + value[start:end]
                    in _STATIC_TOKEN_ROUTES
                ):
                    continue
                spans.add((start, end))
        next_view, offsets = _decode_log_view(decoded, offsets)
        if next_view == decoded:
            break
        decoded = next_view
    else:
        # Hide unusually deep encodings rather than log a possible credential.
        return "[redacted]"

    pieces = []
    cursor = 0
    for start, end in sorted(spans):
        if start >= cursor:
            pieces.extend((value[cursor:start], "[redacted]"))
        cursor = max(cursor, end)
    pieces.append(value[cursor:])
    return "".join(pieces)


def is_address_query_route(path: str) -> bool:
    """Match a request path as Flask routes it, after its slash redirects."""
    return re.sub("/+", "/", path).rstrip("/") in ADDRESS_QUERY_ROUTES


def _mentions_address_route(text: str) -> bool:
    return any(_ADDRESS_ROUTE_MENTION.search(view) for view in (text, unquote(text)))


# A decoded address can contain spaces and look like anything, including a
# request protocol, so its value runs to the end of the line.
_DECODED_ADDRESS_QUERY = re.compile(
    r"(?<![^?&\s\"'])((?:"
    + "|".join(map(re.escape, sorted(ADDRESS_QUERY_PARAMETERS)))
    + r")=)[^\n]*",
)
_MAX_EXCEPTION_DEPTH = 10


def _exception_type_name(exc) -> str:
    cls = type(exc)
    if cls.__module__ in ("builtins", "__main__"):
        return cls.__qualname__
    return f"{cls.__module__}.{cls.__qualname__}"


def _traceback_lines(exc, seen, depth) -> list[str]:
    """Stack frames and exception type names only; no exception text at all."""
    seen.add(id(exc))
    lines = []
    if depth < _MAX_EXCEPTION_DEPTH:
        cause, context = exc.__cause__, exc.__context__
        if cause is not None and id(cause) not in seen:
            lines += _traceback_lines(cause, seen, depth + 1)
            lines += [
                "",
                "The above exception was the direct cause of the following exception:",
                "",
            ]
        elif (
            context is not None
            and not exc.__suppress_context__
            and id(context) not in seen
        ):
            lines += _traceback_lines(context, seen, depth + 1)
            lines += [
                "",
                "During handling of the above exception, another exception occurred:",
                "",
            ]
    if exc.__traceback__ is not None:
        lines.append("Traceback (most recent call last):")
        frames = "".join(traceback.extract_tb(exc.__traceback__).format())
        lines += frames.rstrip("\n").split("\n")
    lines.append(_exception_type_name(exc))
    if isinstance(exc, BaseExceptionGroup) and depth < _MAX_EXCEPTION_DEPTH:
        for number, child in enumerate(exc.exceptions, 1):
            lines.append(f"+---------------- {number} ----------------")
            if id(child) in seen:
                lines.append("| " + _exception_type_name(child))
                continue
            lines += ["| " + line for line in _traceback_lines(child, seen, depth + 1)]
    return lines


def _traceback_without_messages(exc_info) -> str:
    exc = exc_info[1]
    if exc is None:
        return "NoneType"
    return "\n".join(_traceback_lines(exc, set(), 0))


class _RequestURLFilter(logging.Filter):
    _formatter = logging.Formatter()

    def filter(self, record):
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self._formatter.formatException(record.exc_info)
        # An error record names the request URL but not its parsed route, so
        # hide address parameters wherever the record mentions an address route.
        private_parameters = (
            ADDRESS_QUERY_PARAMETERS
            if _mentions_address_route(message)
            or _mentions_address_route(record.exc_text or "")
            else frozenset()
        )
        redacted = redact_url_credentials(message, private_parameters)
        if private_parameters:
            redacted = _DECODED_ADDRESS_QUERY.sub(r"\1[redacted]", redacted)
        if redacted != message:
            record.msg, record.args = redacted, ()
        if record.exc_text:
            if private_parameters:
                # Exception text can hold a decoded address in any shape, so
                # rebuild the traceback from frames and type names only.
                record.exc_text = (
                    _traceback_without_messages(record.exc_info)
                    if record.exc_info
                    else "[traceback redacted]"
                )
            record.exc_text = "\n".join(
                redact_url_credentials(line, private_parameters)
                for line in record.exc_text.split("\n")
            )
            # Handlers can use the sanitized traceback without formatting the
            # original exception again.
            record.exc_info = None
        return True


_request_url_filter = _RequestURLFilter()


def protect_request_logs(logger_name: str) -> None:
    logging.getLogger(logger_name).addFilter(_request_url_filter)


class PrivateURLFlask(Flask):
    def log_exception(self, exc_info):
        self.logger.addFilter(_request_url_filter)
        super().log_exception(exc_info)


def is_private_response(
    path, *, dashboard_session: bool, municipality_session: bool
) -> bool:
    """Classify one request path; the session flags mark authenticated viewers."""
    if path.startswith(_PRIVATE_PATH_PREFIXES) or (
        path.startswith("/leg/community/") and "/archive" in path
    ):
        return True
    if dashboard_session and (
        path in _DASHBOARD_SESSION_PATHS or path.startswith(_DASHBOARD_SESSION_PREFIXES)
    ):
        return True
    return municipality_session and path in _MUNICIPALITY_SESSION_PATHS


def request_is_private():
    """One classification shared by headers and template resource decisions."""
    building_id = session.get("dashboard_building_id")
    return (
        bool(SENSITIVE_QUERY_PARAMETERS.intersection(request.args))
        or bool(
            session.get("utility_client_id") and request.path.startswith("/utility/")
        )
        or is_private_response(
            request.path,
            dashboard_session=isinstance(building_id, str)
            and bool(building_id.strip()),
            municipality_session=bool(session.get("municipality_id")),
        )
    )


def template_context():
    return {"private_page": request_is_private()}


def apply_private_response_headers(response):
    """Stamp both private headers when the current request classified private."""
    if request_is_private():
        for header, value in PRIVATE_RESPONSE_HEADERS.items():
            response.headers[header] = value
        # Allow nonce-bearing product scripts and same-origin resources only.
        nonce = getattr(request, "csp_nonce", None)
        script_nonce = f" 'nonce-{nonce}'" if nonce else ""
        response.headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src 'self'{script_nonce}; "
            "style-src 'self'; img-src 'self' data:; "
            "font-src 'self' data:; connect-src 'self'; form-action 'self'; "
            "frame-src 'none'; object-src 'none'; base-uri 'self'; "
            "frame-ancestors 'none'"
        )
    return response
