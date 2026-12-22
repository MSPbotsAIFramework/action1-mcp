# Copyright 2026 MSPbots.ai
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Managed endpoints (devices running the Action1 agent)."""

from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..api_client import Action1Client, Action1Error
from ._common import (
    READ_ONLY,
    ClientFactory,
    Limit,
    Offset,
    OrganizationId,
    TextFilter,
    list_result,
    page_params,
    path_id,
    resolve_org,
    run_tool,
)

# Fields kept in the list view; action1_get_endpoint returns everything.
_SUMMARY_FIELDS = (
    "id",
    "name",
    "device_name",
    "address",
    "platform",
    "OS",
    "user",
    "last_seen",
    "online_status",
    "status",
    "update_status",
    "missing_updates",
    "reboot_required",
    "agent_version",
    "organization_id",
    "manufacturer",
    "serial",
    "comment",
)


def summarize(endpoint: Any, with_counts: bool = True) -> Any:
    """Compact list view.

    Action1 only computes ``update_status`` / ``missing_updates`` when the request asks for them
    (``fields=missing_updates``); otherwise it reports ``update_status: UNDEFINED``, which reads like
    a clean device. So an UNDEFINED status is never shown, and when the counts are present the status
    is derived from them with Action1's own definition (critical -> ERROR, other -> WARNING).
    ``vulnerability_status`` is dropped for the same reason: this tool never requests it.
    """
    if not isinstance(endpoint, dict):
        return endpoint
    out = {k: endpoint[k] for k in _SUMMARY_FIELDS if endpoint.get(k) not in (None, "")}
    counts = out.get("missing_updates")
    if not with_counts:
        out.pop("missing_updates", None)
        out.pop("update_status", None)
    elif isinstance(counts, dict):
        if out.get("update_status") in (None, "UNDEFINED"):
            if counts.get("critical"):
                out["update_status"] = "ERROR"
            elif counts.get("other"):
                out["update_status"] = "WARNING"
            else:
                out["update_status"] = "SUCCESS"
    elif out.get("update_status") == "UNDEFINED":
        out.pop("update_status")
    return out


def _without_empty_custom(doc: Any) -> Any:
    """Drop unset Custom Attribute slots and UNDEFINED statuses from one endpoint record."""
    if not isinstance(doc, dict):
        return doc
    doc = {k: v for k, v in doc.items() if k != "self"}
    for key in ("update_status", "vulnerability_status"):
        if doc.get(key) == "UNDEFINED":  # Action1 did not compute it; not a real value
            doc.pop(key)
    custom = doc.get("custom")
    if isinstance(custom, list):
        kept = [c for c in custom if not (isinstance(c, dict) and c.get("value") in (None, ""))]
        if kept:
            doc["custom"] = kept
        else:
            doc.pop("custom")
    return doc


def register(mcp: FastMCP, client_factory: ClientFactory) -> None:
    @mcp.tool(annotations=READ_ONLY)
    async def action1_list_endpoints(
        organization_id: OrganizationId = None,
        limit: Limit = None,
        offset: Offset = None,
        filter: TextFilter = None,
        status: Annotated[
            Literal["Connected", "Disconnected", "Pending Uninstall"] | None,
            Field(description="Agent connection status."),
        ] = None,
        online_status: Annotated[
            Literal["SUCCESS", "WARNING", "ERROR"] | None,
            Field(description="Last seen: SUCCESS <7 days, WARNING 8-30 days, ERROR >30 days."),
        ] = None,
        update_status: Annotated[
            Literal["SUCCESS", "WARNING", "ERROR"] | None,
            Field(description="SUCCESS no missing updates, WARNING non-critical missing, ERROR critical missing."),
        ] = None,
        reboot_required: Annotated[Literal["Yes", "No"] | None, Field(description="Pending reboot.")] = None,
        include_update_counts: Annotated[
            bool,
            Field(description="Include missing_updates {critical, other} and update_status (default true). "
                  "False is faster for large lists."),
        ] = True,
    ) -> str:
        """List managed endpoints: name, OS, user, last seen, update status and missing update counts.

        organization_id 'all' covers every organization. Use action1_get_endpoint for one device's full record.
        """

        async def action(client: Action1Client) -> dict:
            org = resolve_org(client, organization_id, allow_all=True)
            params = page_params(limit, offset) | {
                "filter": filter,
                "status": status,
                "online_status": online_status,
                "update_status": update_status,
                "reboot_required": reboot_required,
                # Action1 computes the update counts only on request (slower on big lists).
                "fields": "missing_updates" if include_update_counts else None,
            }
            path = f"/endpoints/managed/{path_id(org)}"
            note = None
            counts = include_update_counts
            try:
                # Counting is slow on big lists: one attempt only, then fall back to the plain list.
                doc = await client.get(path, params, retry_timeouts=not counts)
            except Action1Error as e:
                if not (counts and e.timed_out):
                    raise
                counts = False
                note = (
                    "Update counts (missing_updates, update_status) were not retrieved because Action1 timed "
                    "out computing them; they are omitted, not zero. Retry with a smaller limit or a filter, "
                    "or pass include_update_counts=false to skip them."
                )
                doc = await client.get(path, {**params, "fields": None})
            result = list_result(doc, lambda e: summarize(e, counts), offset)
            if note:
                result["update_counts_unavailable"] = note
            return result

        return await run_tool("action1_list_endpoints", client_factory, action)

    @mcp.tool(annotations=READ_ONLY)
    async def action1_get_endpoint(
        endpoint_id: Annotated[str, Field(description="Endpoint id from action1_list_endpoints.")],
        organization_id: OrganizationId = None,
    ) -> str:
        """Get one endpoint's full record: hardware, OS, agent, network and missing update counts."""

        async def action(client: Action1Client) -> Any:
            org = resolve_org(client, organization_id, allow_all=True)
            doc = await client.get(f"/endpoints/managed/{path_id(org)}/{path_id(endpoint_id)}")
            return _without_empty_custom(doc)

        return await run_tool("action1_get_endpoint", client_factory, action)
