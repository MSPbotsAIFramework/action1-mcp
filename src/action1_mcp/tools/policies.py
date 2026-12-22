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
"""Automations (formerly called policies): scheduled patch deployments and scripts."""

import re
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from ..api_client import Action1Client
from ._common import (
    READ_ONLY,
    ClientFactory,
    Limit,
    Offset,
    SingleOrganizationId,
    TextFilter,
    list_result,
    page_params,
    path_id,
    resolve_org,
    run_tool,
)


def register(mcp: FastMCP, client_factory: ClientFactory) -> None:
    @mcp.tool(annotations=READ_ONLY)
    async def action1_list_policies(
        organization_id: SingleOrganizationId = None,
        limit: Limit = None,
        offset: Offset = None,
        filter: TextFilter = None,
    ) -> str:
        """List scheduled automations (policies) in one organization: actions, targets, last/next run.

        Needs a specific organization_id ('all' is not supported here).
        """

        async def action(client: Action1Client) -> dict:
            org = resolve_org(client, organization_id, allow_all=False)
            params = page_params(limit, offset) | {"filter": filter}
            return list_result(
                await client.get(f"/automations/schedules/{path_id(org)}", params),
                offset=offset,
            )

        return await run_tool("action1_list_policies", client_factory, action)

    @mcp.tool(
        annotations=READ_ONLY.model_copy(update={"destructiveHint": False}),
        meta={"category": "policies", "tags": ["automations", "schedule"]},
    )
    async def action1_get_policy(
        automation_id: Annotated[
            str,
            Field(
                description="Schedule ID from action1_list_policies.",
                pattern=r"^[A-Za-z0-9_-]{1,128}$",
            ),
        ],
        organization_id: SingleOrganizationId = None,
        offset: Offset = None,
    ) -> str:
        """Read one policy's name, schedule text and last/next run (when set).

        The policy must be on the page of action1_list_policies given by offset.
        """

        async def action(client: Action1Client) -> dict:
            org = resolve_org(client, organization_id, allow_all=False)
            if org.lower() == "all" or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", org):
                raise ValueError("A single organization ID is required.")
            base = f"/automations/schedules/{org}"
            page = await client.get(base, page_params(None, offset))
            items = page.get("items") if isinstance(page, dict) else None
            if not isinstance(items, list):
                items = []
            matches = [
                row
                for row in items
                if isinstance(row, dict) and row.get("id") == automation_id
            ]
            if len(matches) != 1:
                raise ValueError("Schedule unavailable.")
            detail = await client.get(f"{base}/{automation_id}")
            if not isinstance(detail, dict) or detail.get("id") != automation_id:
                raise ValueError("Schedule unavailable.")
            return {
                "id": automation_id,
                **{
                    key: matches[0][key]
                    for key in ("name", "settings", "settings_timezone")
                    if isinstance(matches[0].get(key), str)
                },
                **{
                    key: detail[key]
                    for key in ("last_run", "next_run")
                    if isinstance(detail.get(key), str)
                    and detail[key] == matches[0].get(key)
                },
            }

        return await run_tool("action1_get_policy", client_factory, action)
