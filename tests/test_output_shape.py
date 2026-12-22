"""T-570: compact missing-update records, gap-free paging when a page is cut, endpoint update counts."""

import json

import httpx
from test_api_client import FakeAction1, _call

from action1_mcp._json import MAX_CHARS, dump_json_capped
from action1_mcp.tools._common import list_result


def _package(i: int) -> dict:
    """A record shaped like the INT /updates reply: small facts plus very large version payloads."""
    return {
        "id": f"pkg-{i}",
        "type": "SoftwareRepositoryPackage",
        "builtin": "yes",
        "name": f"Package {i}",
        "vendor": "Vendor",
        "platform": "Windows",
        "update_type": "App",
        "classification": "Application",
        "status": "Published",
        "kb_number": "None",
        "reboot_needed": "Unknown",
        "organization_ids": ["org-1"],
        "internal_notes": "n" * 3000,
        "description": "d" * 1500,
        "versions": [
            {
                "id": f"ver-{i}",
                "version": "1.2.3",
                "version_outdated": "1.0.0",  # version installed on the device (endpoint_id queries)
                "release_date": "2026-11-20",
                "security_severity": "Critical" if i % 2 else "Unspecified",
                "approval_status": "New",
                "update_type": "Regular Updates",
                "status": "Published",
                "EULA_text": "e" * 800,
                "notes": "r" * 800,
                "silent_install_switches": "/S",
                "additional_actions": [
                    {"name": "Check", "params": {"run_script_text": "x" * 1500}} for _ in range(2)
                ],
                "file_name": {"Windows_64": {"name": "setup.exe", "hash": "sha256:" + "a" * 64}},
            }
        ],
    }


def _updates_reply(count: int = 7):
    items = [_package(i) for i in range(count)]

    def reply(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params.get("from", 0))
        size = int(request.url.params.get("limit", 50))
        page = items[start : start + size]
        doc = {"items": page, "total_items": str(count), "limit": str(size)}
        if start + size < count:  # Action1 sends no next_page on the last page
            doc["next_page"] = f"https://app.action1.com/api/3.0/updates/all?from={start + size}&limit={size}"
        return httpx.Response(200, json=doc)

    return reply


async def test_missing_updates_default_page_is_compact_and_complete(monkeypatch):
    fake = FakeAction1(_updates_reply())
    out = await _call(monkeypatch, fake, "action1_list_missing_updates", {})
    assert out["count"] == 7 and out["has_more"] is False
    assert "truncated" not in out and "fields_truncated" not in out
    first = out["items"][0]
    assert first["name"] == "Package 0" and first["id"] == "pkg-0"
    assert "internal_notes" not in first and "description" not in first
    version = first["versions"][0]
    assert version["version_outdated"] == "1.0.0"
    assert version["version"] == "1.2.3" and version["security_severity"] == "Unspecified"
    assert version["approval_status"] == "New" and version["release_date"] == "2026-11-20"
    assert "EULA_text" not in version and "additional_actions" not in version


def test_cut_page_without_next_page_still_gives_a_correct_next_offset():
    # Records that stay large after shaping: the page is cut and has no API next_page (last page).
    rows = [{"id": i, **{f"f{j}": f"value-{j:04d}" for j in range(120)}} for i in range(7)]
    doc = {"items": rows, "total_items": "7"}
    seen: list[int] = []
    offset = 0
    for _ in range(20):
        out = json.loads(dump_json_capped(list_result({**doc, "items": rows[offset:]}, offset=offset)))
        assert len(json.dumps(out)) <= MAX_CHARS
        seen += [r["id"] for r in out["items"]]
        if not out["has_more"]:
            assert out["next_offset"] is None
            break
        assert isinstance(out["next_offset"], int) and out["next_offset"] == offset + out["count"]
        offset = out["next_offset"]
    assert seen == list(range(7))


async def test_next_offset_pages_through_every_record_via_the_tool(monkeypatch):
    # Same cut, end to end: tiny cap so each page holds only part of the 7 records.
    monkeypatch.setattr("action1_mcp._json.MAX_CHARS", 1500)
    monkeypatch.setattr("action1_mcp._json.dump_json_capped.__defaults__", (1500,))
    fake = FakeAction1(_updates_reply())
    seen: list[str] = []
    offset = None
    for _ in range(10):
        args = {} if offset is None else {"offset": offset}
        out = await _call(monkeypatch, fake, "action1_list_missing_updates", args)
        seen += [r["id"] for r in out["items"]]
        if not out["has_more"]:
            break
        assert out["next_offset"] > (offset or 0)
        offset = out["next_offset"]
    assert seen == [f"pkg-{i}" for i in range(7)]


ENDPOINT = {
    "id": "ep-1",
    "name": "WS-001",
    "update_status": "UNDEFINED",
    "vulnerability_status": "UNDEFINED",
    "missing_updates": {"critical": 3, "other": 4},
}


async def test_list_endpoints_requests_missing_update_counts(monkeypatch):
    # Action1 returns update_status / missing_updates only when 'fields' asks for them.
    fake = FakeAction1(lambda r: httpx.Response(200, json={"items": [ENDPOINT], "total_items": "1"}))
    out = await _call(monkeypatch, fake, "action1_list_endpoints", {"organization_id": "org-1"})
    assert fake.requests[-1].url.params["fields"] == "missing_updates"
    item = out["items"][0]
    assert item["missing_updates"] == {"critical": 3, "other": 4}
    assert item["update_status"] == "ERROR"  # derived from the counts, never UNDEFINED
    assert "vulnerability_status" not in item  # not requested, so not shown as if it were known


async def test_list_endpoints_without_counts_does_not_show_a_misleading_status(monkeypatch):
    plain = {"id": "ep-1", "name": "WS-001", "update_status": "UNDEFINED", "vulnerability_status": "UNDEFINED"}
    fake = FakeAction1(lambda r: httpx.Response(200, json={"items": [plain], "total_items": "1"}))
    out = await _call(
        monkeypatch, fake, "action1_list_endpoints", {"organization_id": "org-1", "include_update_counts": False}
    )
    assert "fields" not in fake.requests[-1].url.params
    assert "update_status" not in out["items"][0] and "missing_updates" not in out["items"][0]


async def test_list_endpoints_status_filter_is_kept(monkeypatch):
    fake = FakeAction1(lambda r: httpx.Response(200, json={"items": [], "total_items": "0"}))
    await _call(monkeypatch, fake, "action1_list_endpoints", {"organization_id": "o", "update_status": "ERROR"})
    params = fake.requests[-1].url.params
    assert params["update_status"] == "ERROR" and params["fields"] == "missing_updates"


async def test_get_endpoint_omits_empty_custom_attributes(monkeypatch):
    doc = {
        "id": "ep-1",
        "custom": [
            {"name": "Custom Attribute 1", "value": ""},
            {"name": "Custom Attribute 2", "value": "Front desk"},
        ],
    }
    fake = FakeAction1(lambda r: httpx.Response(200, json=doc))
    out = await _call(monkeypatch, fake, "action1_get_endpoint", {"endpoint_id": "ep-1"})
    assert out["custom"] == [{"name": "Custom Attribute 2", "value": "Front desk"}]
    doc["custom"] = [{"name": "Custom Attribute 1", "value": ""}]
    out = await _call(monkeypatch, fake, "action1_get_endpoint", {"endpoint_id": "ep-1"})
    assert "custom" not in out


async def test_get_policy_returns_name_and_schedule_text(monkeypatch):
    row = {"id": "p-1", "name": "Patch Tuesday", "settings": "DISABLED ONCE AT:09-00-00 DATE:2027-12-31",
           "settings_timezone": "UTC", "actions": [{"name": "x"}]}

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/p-1"):
            return httpx.Response(200, json=row)
        return httpx.Response(200, json={"items": [row], "total_items": "1"})

    out = await _call(
        monkeypatch, FakeAction1(reply), "action1_get_policy", {"automation_id": "p-1", "organization_id": "org-1"}
    )
    assert out == {"id": "p-1", "name": "Patch Tuesday", "settings": row["settings"], "settings_timezone": "UTC"}


def test_policy_organization_description_matches_behaviour():
    import asyncio

    from action1_mcp.server import create_mcp_server

    tools = {t.name: t for t in asyncio.run(create_mcp_server().list_tools())}
    text = tools["action1_list_policies"].inputSchema["properties"]["organization_id"]["description"].lower()
    assert "required" in text and "default" in text


async def test_get_endpoint_drops_undefined_statuses_but_keeps_real_ones(monkeypatch):
    doc = {"id": "ep-1", "update_status": "UNDEFINED", "vulnerability_status": "UNDEFINED"}
    out = await _call(monkeypatch, FakeAction1(lambda r: httpx.Response(200, json=doc)), "action1_get_endpoint",
                      {"endpoint_id": "ep-1"})
    assert out == {"id": "ep-1"}
    doc = {"id": "ep-1", "update_status": "ERROR", "vulnerability_status": "WARNING"}
    out = await _call(monkeypatch, FakeAction1(lambda r: httpx.Response(200, json=doc)), "action1_get_endpoint",
                      {"endpoint_id": "ep-1"})
    assert out["update_status"] == "ERROR" and out["vulnerability_status"] == "WARNING"


def _api_calls(fake):
    return [r for r in fake.requests if not r.url.path.endswith("/oauth2/token")]


async def test_list_endpoints_timeout_with_counts_falls_back_once_without_counts(monkeypatch):
    plain = {"id": "ep-1", "name": "WS-001", "update_status": "UNDEFINED"}

    def reply(request: httpx.Request) -> httpx.Response:
        if "fields" in request.url.params:
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(200, json={"items": [plain], "total_items": "1"})

    fake = FakeAction1(reply)
    out = await _call(monkeypatch, fake, "action1_list_endpoints", {"organization_id": "org-1"})
    calls = _api_calls(fake)
    assert len(calls) == 2  # one counted attempt (no retries), one plain
    assert "fields" in calls[0].url.params and "fields" not in calls[1].url.params
    assert out["items"][0]["name"] == "WS-001" and "update_status" not in out["items"][0]
    assert "include_update_counts=false" in out["update_counts_unavailable"]


async def test_list_endpoints_timeout_without_counts_is_still_an_error(monkeypatch):
    def reply(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    fake = FakeAction1(reply)
    out = await _call(
        monkeypatch, fake, "action1_list_endpoints", {"organization_id": "o", "include_update_counts": False}
    )
    assert out["error"]["code"] == "upstream_error"
    assert len(_api_calls(fake)) == 3  # the usual 3 attempts, no fallback


async def test_list_endpoints_other_errors_do_not_fall_back(monkeypatch):
    for status, code in ((401, "unauthorized"), (403, "unauthorized"), (429, "rate_limited")):
        fake = FakeAction1(lambda r, s=status: httpx.Response(s, json={"message": "no"}, headers={"Retry-After": "0"}))
        out = await _call(monkeypatch, fake, "action1_list_endpoints", {"organization_id": "o"})
        assert out["error"]["code"] == code
        assert all("fields" in r.url.params for r in _api_calls(fake))  # never retried without counts
