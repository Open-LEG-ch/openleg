# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON error envelopes for the versioned public and operator APIs.

Public errors are ``{"error", "code", "retryable"}`` plus any compatible
fields a route already returns. Operator errors keep the operator envelope
built by ``operator_api._error``. Browser routes, including the public API
docs page, keep the HTML error page.
"""

from flask import Response, jsonify, request
from werkzeug.datastructures import Headers

from operator_errors import ErrorCode

PUBLIC_ROOT = "/api/v1"
OPERATOR_ROOT = "/api/operator/v1"
_HTML_PATHS = {"/api/v1/docs"}

# Messages never repeat exception descriptions, which can hold private data.
_MESSAGES = {
    404: "Not found",
    405: "Method not allowed",
    413: "Request too large",
    429: "Rate limit exceeded",
    500: "Internal server error",
    503: "Service temporarily unavailable",
}
_CODES = {
    401: ErrorCode.AUTHENTICATION_REQUIRED,
    403: ErrorCode.CAPABILITY_DENIED,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    409: ErrorCode.CONFLICT,
    429: ErrorCode.RATE_LIMITED,
    500: ErrorCode.INTERNAL_ERROR,
    503: ErrorCode.UNAVAILABLE,
}


def _api_kind(path):
    if path in _HTML_PATHS:
        return None
    if path == PUBLIC_ROOT or path.startswith(PUBLIC_ROOT + "/"):
        return "public"
    if path == OPERATOR_ROOT or path.startswith(OPERATOR_ROOT + "/"):
        return "operator"
    return None


def is_versioned_api(path):
    return _api_kind(path) is not None


def error_code(status):
    if status in _CODES:
        return _CODES[status]
    return ErrorCode.INVALID_REQUEST if status < 500 else ErrorCode.UNAVAILABLE


def retryable(status):
    return status in (429, 503)


def error_response(status, *, name="Request failed", headers=None):
    """Build the envelope for the current request's API."""
    message = _MESSAGES.get(status, name)
    if _api_kind(request.path) == "operator":
        from operator_api import _error as operator_error

        response = operator_error(message, status, error_code(status))
    else:
        response = jsonify(
            {
                "error": message,
                "code": error_code(status).value,
                "retryable": retryable(status),
            }
        )
        response.status_code = status
    # Headers keeps repeated values, such as one challenge per auth scheme.
    supplied = Headers(headers or {})
    for header in dict.fromkeys(supplied.keys()):
        if header.lower() not in {"content-type", "content-length"}:
            response.headers.setlist(header, supplied.getlist(header))
    return response


def http_error_response(error):
    """Return the JSON envelope for a framework HTTP error on an API path."""
    return error_response(
        error.code or 500, name=error.name, headers=error.get_response().headers
    )


def complete_public_error(response: Response):
    """Add code and retryable to a JSON error a public route returned."""
    status = response.status_code
    if status < 400 or _api_kind(request.path) != "public" or not response.is_json:
        return response
    body = response.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return response
    if "code" in body:
        return response
    body["code"] = error_code(status).value
    body["retryable"] = retryable(status)
    response.set_data(jsonify(body).get_data())
    return response
