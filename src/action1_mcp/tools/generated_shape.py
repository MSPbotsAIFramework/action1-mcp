"""Guard and answer shaping for the generated Action1 tools.

The guard keeps filters, sorting and field lists from reaching values that are never returned (custom attributes of
endpoints). The shape turns a page of results into text that says how to fetch the next page.
"""
import json
import re
from typing import Any

from . import generated as G
from ._common import _next_offset

_ENDPOINT_LISTS = ("action1_endpoints_managed", "action1_endpoints_groups_group_id_contents_get")
# lists of endpoint records or report rows: Action1's filter looks in every field, custom attributes included
_NO_FILTER = _ENDPOINT_LISTS + (
    "action1_updates_org_id_package_id_versions_version_id_en_bb143f",
    "action1_vulnerabilities_org_id_cve_id_endpoints_get",
    "action1_reportdata_org_id_report_id_data_get",
    "action1_reportdata_org_id_report_id_data_report_row_id_d_5e7497",
)
_NO_SORT = ("action1_reportdata_org_id_report_id_data_get", "action1_reportdata_org_id_report_id_data_report_row_id_d_5e7497")
_SORT_OK = frozenset(("name", "device_name", "address", "platform", "os", "user", "last_seen", "online_status", "status", "update_status",
                      "agent_version", "organization_id", "manufacturer", "serial", "comment", "reboot_required", "vulnerability_status",
                      "missing_updates"))
_FIELDS_OK = frozenset(("missing_updates", "vulnerabilities"))
_CUSTOM = re.compile(r"custom", re.IGNORECASE)


def _bad(msg: str) -> str:
    return G.error_envelope("invalid_argument", msg)


async def guard(op: dict, args: dict, client: Any) -> str | None:
    name = op["name"]
    if args.get("filter") not in (None, "") and name in _NO_FILTER:
        return _bad("filter is not available on this tool: it searches every field, including values this server does not return. "
                    "Use the specific parameters (status, os, ...) or read the pages.")
    sort = args.get("sortby")
    if sort not in (None, ""):
        if name in _NO_SORT:
            return _bad("sortby is not available on this tool: report columns can hold values this server does not return.")
        keys = [k.strip().lstrip("-").lower() for k in str(sort).split(",")]
        if name in _ENDPOINT_LISTS and not all(k in _SORT_OK for k in keys):
            return _bad("sortby accepts only plain endpoint fields such as name, address, OS, user, last_seen, status.")
        if any(_CUSTOM.search(k) for k in keys):
            return _bad("sortby on custom attributes is not available.")
    fields = args.get("fields")
    if fields not in (None, "") and name in _ENDPOINT_LISTS:
        if not all(f.strip().lower() in _FIELDS_OK for f in str(fields).split(",")):
            return _bad("fields accepts only missing_updates and vulnerabilities on this tool (not '*').")
    return None


def _start(kw: dict) -> int:
    try:
        return max(0, int(kw.get("p_from") or 0))
    except (TypeError, ValueError):
        return 0


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if not isinstance(data, dict):
        return None
    if set(data) == {"raw_response"} and isinstance(data["raw_response"], str):  # an export (csv, html) or a download link
        text = data["raw_response"]
        if len(text) > G.MAX_CHARS:
            more = " Fetch the next part with p_from/limit." if any(p["py"] == "p_from" for p in op["params"]) else ""
            return json.dumps({"truncated": True, "content": text[:G.MAX_CHARS], "paging": "The export was cut to fit." + more}, ensure_ascii=False)
        return json.dumps({"content": text}, ensure_ascii=False)
    out = json.loads(G.render(data, True))
    if op["method"] != "GET":
        return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    items = data.get("items")
    paged = any(p["py"] == "p_from" for p in op["params"]) and isinstance(items, list)
    notes = []
    if paged:
        start = _start(kw)
        total = data.get("total_items")
        nxt = _next_offset(data)
        shown = len(items)
        capped = shown > G.MAX_ITEMS
        cut = (out.get("truncated") is True and "partial" in out) or capped
        if capped:
            shown = G.MAX_ITEMS
            nxt = start + shown
        elif nxt is None and isinstance(total, int) and start + shown < total:
            nxt = start + shown
        if out.get("truncated") is True and "partial" in out:
            notes.append(f"This page was cut to fit. Repeat the call with p_from={start} and a smaller limit (for example 25).")
        elif cut:
            notes.append("This page was cut to fit.")
        if nxt is not None:
            notes.append(f"More rows exist. For the next page repeat the call with p_from={nxt}.")
    elif out.get("truncated") is True:
        notes.append("This answer was cut to fit. Narrow it with the filters.")
    if notes:
        out["paging"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
