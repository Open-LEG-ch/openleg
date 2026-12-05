# SPDX-License-Identifier: AGPL-3.0-or-later
"""Explicit anonymous read surface from the committed public contract."""

import json
from pathlib import Path

from mcp import types

# Contract operation ID -> tool name. The IDs follow URL paths; the tool
# names describe the task for models.
PUBLIC_TOOL_NAMES = {
    "get_municipalities": "list_municipalities",
    "get_search": "search_municipalities",
    "get_municipalities_bfs": "get_municipality",
    "get_municipalities_bfs_tariffs": "get_municipality_tariffs",
    "get_municipalities_bfs_solar": "get_municipality_solar",
    "get_tariffs": "list_tariffs",
    "get_rankings": "rank_municipalities",
    "get_site_rankings": "get_solar_ranking",
    "get_site_rankings_movers": "get_solar_ranking_changes",
}


def public_operations():
    spec = json.loads(
        (Path(__file__).parents[1] / "docs/openapi/public-v1.json").read_text()
    )
    operations = {}
    for path, methods in spec["paths"].items():
        for method, op in methods.items():
            name = PUBLIC_TOOL_NAMES.get(op.get("operationId"))
            if name is None:
                continue
            if method != "get":
                raise RuntimeError("Public MCP operations must be GET")
            parameters = op.get("parameters", [])
            schema = {
                "type": "object",
                # Parameter descriptions come from the contract, as for operator
                # tools.
                "properties": {
                    p["name"]: {**p["schema"], "description": p["description"]}
                    if p.get("description")
                    else p["schema"]
                    for p in parameters
                },
                "required": [p["name"] for p in parameters if p.get("required")],
                "additionalProperties": False,
            }
            operations[name] = (
                "/api/v1" + path,
                {p["name"] for p in parameters if p["in"] == "path"},
                types.Tool(
                    name=name,
                    title=op["summary"],
                    description=op.get("description") or op["summary"],
                    input_schema=schema,
                    annotations=types.ToolAnnotations(
                        readOnlyHint=True, destructiveHint=False, idempotentHint=True
                    ),
                ),
            )
    if set(operations) != set(PUBLIC_TOOL_NAMES.values()):
        raise RuntimeError("Missing public MCP contract operation")
    return operations
