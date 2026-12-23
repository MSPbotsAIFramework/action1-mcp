"""Changing and restricted generated tools: not served, sent once, honest about unknown results, withheld values stay out."""
import json
import re

import httpx
import pytest
from mcp.server.fastmcp import FastMCP

from action1_mcp.api_client import Action1Client, Action1Credentials, GeneratedClient
from action1_mcp.tools import generated as G
from action1_mcp.tools import generated_shape as S
from action1_mcp.tools.generated_ops import OPS

BY = {o["name"]: o for o in OPS}
CHANGING = [o for o in OPS if o["cls"] in ("write", "high_risk")]
ALL = ("read", "restricted_read", "write", "high_risk")


def _app():
    app = FastMCP("t")
    G.register(app, lambda: GeneratedClient(Action1Client(Action1Credentials("k", "s"))), check_grant=lambda n: True,
               guard=S.guard, shape=S.shape, served=ALL)
    return app


def _text(res):
    content = res[0] if isinstance(res, tuple) else res
    return "\n".join(c.text for c in content)


def _val(p):
    return {"string": "v1", "integer": 7, "number": 1.5, "boolean": True}.get(p["type"], "v1") if not p.get("enum") else p["enum"][0]


def _args(op):
    a = {p["py"]: _val(p) for p in op["params"] if p["req"]}
    if op["body"]:
        a["body"] = [{"k": "v"}] if "array" in op["body"]["desc"] else {"k": "v"}
    return a


@pytest.fixture
def upstream(monkeypatch):
    """Fake Action1: `reply` decides the answer to every call but the token request; `sent` records them."""
    state = {"reply": lambda req: httpx.Response(200, json={"ok": 1}), "sent": []}

    async def send(client, request, **kw):
        await request.aread()
        if request.url.path.endswith("/oauth2/token"):
            return httpx.Response(200, json={"access_token": "T"}, request=request)
        state["sent"].append(request)
        r = state["reply"](request)
        if isinstance(r, Exception):
            raise r
        r.request = request
        return r

    async def nosleep(*a, **k):
        return None

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr("asyncio.sleep", nosleep)
    return state


def test_all_classes_are_served():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert G.UNTESTED is True


def test_counts():
    cls = {c: sum(o["cls"] == c for o in OPS) for c in ("read", "restricted_read", "write", "high_risk")}
    assert cls == {"read": 32, "restricted_read": 40, "write": 23, "high_risk": 42}
    assert sum(o["method"] == "DELETE" for o in OPS) == 18


def test_every_operation_is_well_formed():
    for o in OPS:
        wires = {p["wire"] for p in o["params"] if p["loc"] == "path"}
        assert set(re.findall(r"{(\w+)}", o["path"])) == wires, o["name"]
        if o["body"] and o["method"] in ("POST", "PATCH", "PUT"):
            assert o["body"]["req"] is True, o["name"]
        if o["cls"] in ("read", "restricted_read"):
            assert o["method"] == "GET" and not o["body"], o["name"]
        if o["method"] != "GET":
            assert o["cls"] in ("write", "high_risk"), o["name"]
    assert len({o["name"] for o in OPS}) == len(OPS)
    assert not [o["name"] for o in OPS if any(p["py"] == "reset_cache" for p in o["params"])]


def test_every_change_says_what_it_does():
    for o in CHANGING:
        assert len(G.EFFECTS.get(o["name"], "")) > 40, o["name"]
    for o in OPS:
        if o["method"] == "DELETE":
            assert re.search(r"[Nn]ot recoverable|Undo", G.EFFECTS[o["name"]]), o["name"]


@pytest.mark.asyncio
async def test_descriptions_and_no_confirm():
    app = _app()
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    assert set(tools) == set(BY)
    for o in OPS:
        t = tools[o["name"]]
        assert "[not yet tested with a live account]" in t.description
        assert "confirm" not in t.parameters["properties"], o["name"]
        assert t.meta["requiresExplicitGrant"] is True
        if o["cls"] in ("write", "high_risk"):
            assert G.EFFECTS[o["name"]] in t.description


def test_default_registration_serves_every_class():
    app = FastMCP("t")
    G.register(app, lambda: None, check_grant=lambda n: True)
    names = {t.name for t in app._tool_manager.list_tools()}
    assert names == {o["name"] for o in OPS}


@pytest.mark.asyncio
@pytest.mark.parametrize("op", CHANGING, ids=lambda o: o["name"])
async def test_a_change_is_sent_once(upstream, op):
    app = _app()
    for status in (429, 500, 503):
        upstream["sent"].clear()
        upstream["reply"] = lambda req, s=status: httpx.Response(s, json={"message": "x"})
        data = json.loads(_text(await app.call_tool(op["name"], _args(op))))
        assert len(upstream["sent"]) == 1, status
        err = data["error"]
        if status == 429:
            assert err["retryable"] is True and "Not carried out" in err["message"]
        else:
            assert err["retryable"] is False and "may already have been carried out" in err["message"]


@pytest.mark.asyncio
async def test_unknown_results_are_never_retryable(upstream):
    app = _app()
    op = BY["action1_endpoints_groups"]
    cases = {
        "timeout": httpx.ReadTimeout("t"),
        "disconnect": httpx.RemoteProtocolError("d"),
        "empty 200": httpx.Response(200),
        "not json": httpx.Response(200, text="<html>ok</html>"),
    }
    cases.update({f"redirect {c}": httpx.Response(c, headers={"location": "https://example.com/x"}, json={"moved": True})
                  for c in (301, 302, 307, 308)})
    for label, reply in cases.items():
        upstream["sent"].clear()
        upstream["reply"] = lambda req, r=reply: r if isinstance(r, Exception) else httpx.Response(r.status_code, content=r.content, headers=r.headers)
        data = json.loads(_text(await app.call_tool(op["name"], _args(op))))
        assert len(upstream["sent"]) == 1, label
        assert data["error"]["retryable"] is False, label
        assert "may already have been carried out" in data["error"]["message"], label


@pytest.mark.asyncio
async def test_other_4xx_give_the_real_reason(upstream):
    app = _app()
    op = BY["action1_endpoints_groups"]
    upstream["reply"] = lambda req: httpx.Response(400, json={"message": "name already used"})
    err = json.loads(_text(await app.call_tool(op["name"], _args(op))))["error"]
    assert err["code"] == "invalid_argument" and "name already used" in err["message"] and err["retryable"] is False
    assert "may already" not in err["message"]


@pytest.mark.asyncio
async def test_clear_answers_confirm_a_change(upstream):
    app = _app()
    delete = BY["action1_endpoints_groups_group_id_delete"]
    upstream["reply"] = lambda req: httpx.Response(204)
    assert json.loads(_text(await app.call_tool(delete["name"], _args(delete)))) == {"no_content": True}
    upstream["reply"] = lambda req: httpx.Response(200, json={"id": "g1", "name": "n"})
    assert json.loads(_text(await app.call_tool("action1_endpoints_groups", _args(BY["action1_endpoints_groups"])))) == {"id": "g1", "name": "n"}


@pytest.mark.asyncio
async def test_reads_are_retried(upstream):
    app = _app()
    upstream["reply"] = lambda req: httpx.Response(503, json={})
    data = json.loads(_text(await app.call_tool("action1_organizations_get", {})))
    assert len(upstream["sent"]) == 3 and data["error"]["retryable"] is True


@pytest.mark.asyncio
async def test_custom_attributes_never_come_back(upstream):
    app = _app()
    row = {"id": "e1", "name": "pc1", "custom": [{"name": "Owner", "value": "secret-owner"}], "password": "p", "client_secret": "s",
           "nested": {"token": "t", "api_key": "k", "keep": "yes"}}
    upstream["reply"] = lambda req: httpx.Response(200, json={"items": [row], "total_items": 1})
    for name in ("action1_endpoints_managed", "action1_users_get"):
        text = _text(await app.call_tool(name, _args(BY[name])))
        assert "secret-owner" not in text and "Owner" not in text and '"p"' not in text and "client_secret" not in text, name
        assert '"keep":"yes"' in text
    upstream["reply"] = lambda req: httpx.Response(200, json=row)
    patch = BY["action1_endpoints_managed_endpoint_id_patch"]
    assert "secret-owner" not in _text(await app.call_tool(patch["name"], _args(patch)))


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {"filter": "owner"},
    {"sortby": "custom_owner"},
    {"sortby": "-name,custom.x"},
    {"fields": "*"},
])
@pytest.mark.parametrize("name", ["action1_endpoints_managed", "action1_endpoints_groups_group_id_contents_get"])
async def test_filters_cannot_reach_withheld_values(upstream, name, args):
    app = _app()
    base = _args(BY[name])
    base.pop("filter", None)
    data = json.loads(_text(await app.call_tool(name, base | args)))
    assert data["error"]["code"] == "invalid_argument"
    assert not upstream["sent"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["action1_updates_org_id_package_id_versions_version_id_en_bb143f",
                                  "action1_vulnerabilities_org_id_cve_id_endpoints_get",
                                  "action1_reportdata_org_id_report_id_data_get",
                                  "action1_reportdata_org_id_report_id_data_report_row_id_d_5e7497"])
async def test_free_text_filter_is_refused_where_rows_hold_endpoint_data(upstream, name):
    app = _app()
    data = json.loads(_text(await app.call_tool(name, _args(BY[name]) | {"filter": "x"})))
    assert data["error"]["code"] == "invalid_argument" and not upstream["sent"]
    if "reportdata" in name:
        data = json.loads(_text(await app.call_tool(name, _args(BY[name]) | {"sortby": "name"})))
        assert data["error"]["code"] == "invalid_argument" and not upstream["sent"]


@pytest.mark.asyncio
async def test_plain_sort_and_fields_are_allowed(upstream):
    app = _app()
    await app.call_tool("action1_endpoints_managed", _args(BY["action1_endpoints_managed"]) | {"sortby": "-last_seen,name", "fields": "missing_updates"})
    q = upstream["sent"][0].url.params
    assert q["sortby"] == "-last_seen,name" and q["fields"] == "missing_updates" and "reset_cache" not in q


@pytest.mark.asyncio
async def test_paging_says_how_to_continue(upstream):
    app = _app()
    items = [{"id": str(i), "name": f"pc{i}"} for i in range(10)]
    upstream["reply"] = lambda req: httpx.Response(200, json={"items": items, "total_items": 25})
    out = json.loads(_text(await app.call_tool("action1_endpoints_managed", {"org_id": "o1", "p_from": 10, "limit": 10})))
    assert "p_from=20" in out["paging"]
    upstream["reply"] = lambda req: httpx.Response(200, json={"items": items, "total_items": 10})
    out = json.loads(_text(await app.call_tool("action1_endpoints_managed", {"org_id": "o1"})))
    assert "paging" not in out
    items = [{"id": str(i), "name": f"pc{i}"} for i in range(80)]
    upstream["reply"] = lambda req: httpx.Response(200, json={"items": items, "total_items": 200, "next_page": "https://x/y?from=80&limit=80"})
    out = json.loads(_text(await app.call_tool("action1_endpoints_managed", {"org_id": "o1", "limit": 80})))
    assert "p_from=50" in out["paging"] and "cut" in out["paging"]
    big = [{"id": str(i), "name": "x" * 500, "note": "y" * 500, "more": "z" * 500} for i in range(50)]
    upstream["reply"] = lambda req: httpx.Response(200, json={"items": big, "total_items": 50})
    out = json.loads(_text(await app.call_tool("action1_endpoints_managed", {"org_id": "o1", "limit": 50})))
    assert out["truncated"] is True and "smaller limit" in out["paging"] and "p_from=0" in out["paging"]


@pytest.mark.asyncio
async def test_an_export_comes_back_as_text(upstream):
    app = _app()
    name = "action1_reportdata_org_id_report_id_export_get"
    upstream["reply"] = lambda req: httpx.Response(200, text="a,b\n1,2\n", headers={"content-type": "text/csv"})
    assert json.loads(_text(await app.call_tool(name, _args(BY[name]))))["content"] == "a,b\n1,2\n"
    upstream["reply"] = lambda req: httpx.Response(200, text="x" * 40000)
    out = json.loads(_text(await app.call_tool(name, _args(BY[name]))))
    assert out["truncated"] is True and "p_from" in out["paging"] and len(out["content"]) == G.MAX_CHARS


@pytest.mark.parametrize("name", ["action1_search", "action1_packages_all_get", "action1_packages_all_package_id_get",
                                  "action1_policies_schedules_org_id_get", "action1_policies_schedules_org_id_automation_id_get",
                                  "action1_endpoints_agent_installation", "action1_scripts_org_id_script_id_get"])
def test_content_and_secret_bearing_reads_are_restricted(name):
    assert BY[name]["cls"] == "restricted_read"


def test_export_columns_and_filters_withheld():
    csv_text = "Name,Custom Attribute 1,Admin Password,Pin\nA,HUNTER2,PWX,12\n"
    out = json.loads(S.shape(BY["action1_audit_export_get"], {}, {"raw_response": csv_text}))
    assert out["content"] == "Name\nA\n"
    for n in ("action1_reportdata_org_id_report_id_export_get", "action1_audit_export_get", "action1_apps_org_id_data_get",
              "action1_reportdata_org_id_report_id_errors_get"):
        assert n in S._NO_FILTER, n


def test_secret_tools_say_so_and_keep_values():
    names = list(G.SECRET_TOOLS)
    assert len(names) == 2
    app = _app()
    tools = {t.name: t for t in app._tool_manager.list_tools()}
    for n in names:
        assert tools[n].description.startswith(G.SECRET_LEAD)
    out = json.loads(S.shape(BY[names[1]], {}, {"raw_response": "Key,Pin\nK,1\n"}))
    assert "Key,Pin" in out["content"]


def test_row_sort_is_allow_listed_and_paging_hint_is_p_from():
    a = {"sortby": "Asset Tag"}
    import asyncio
    assert asyncio.run(S.guard(BY["action1_vulnerabilities_org_id_cve_id_endpoints_get"], a, None))
    assert ("limit", "p_from") in G.PAGING_PARAMS


@pytest.mark.asyncio
async def test_remote_session_keeps_secret_others_withhold(upstream):
    body = {"id": "s1", "key": "K123", "pin": "9876", "url": "https://x/y"}
    upstream["reply"] = lambda req: httpx.Response(200, json=body)
    app = _app()
    op = BY[list(G.SECRET_TOOLS)[1]]
    assert "9876" in _text(await app.call_tool(op["name"], _args(op)))
    other = BY["action1_endpoints_managed_endpoint_id_get"] if "action1_endpoints_managed_endpoint_id_get" in BY else None
    assert not G.DROP_PATTERN.search("footprint") and not G.DROP_PATTERN.search("hotpatch") and G.DROP_PATTERN.search("otp")
    assert "9876" not in json.dumps(json.loads(G.render(body)))


@pytest.mark.parametrize("name,path", [
    ("action1_endpoints_groups", "/endpoints/groups/o1"),
    ("action1_endpoints_groups_group_id_patch", "/endpoints/groups/o1/g1"),
])
@pytest.mark.parametrize("body", [
    {"name": "p", "include_filter": [{"field_name": "custom:Owner", "mode": "contains", "field_value": "alice"}]},
    {"name": "p", "exclude_filter": [{"field_name": "CUSTOM:x", "field_value": 1}]},
])
async def test_group_body_custom_filter_refused(upstream, name, path, body):
    app = _app()
    args = {p["py"]: "o1" if "org" in p["py"] else "g1" for p in BY[name]["params"] if p["req"]}
    res = await app.call_tool(name, {**args, "body": body})
    assert "custom attribute" in _text(res)
    assert upstream["sent"] == []


@pytest.mark.parametrize("name", ["action1_reports_org_id_custom_post", "action1_reports_org_id_custom_report_id_patch"])
@pytest.mark.parametrize("body", [
    {"name": "r", "filter_set": {"data_source": "/API/data-sources/all/2052"}},
    {"name": "r", "simple_columns": ["custom:Owner"]},
    {"name": "r", "drilldown_columns": [{"field": "Custom Attributes"}]},
])
async def test_report_body_custom_refused(upstream, name, body):
    app = _app()
    args = {p["py"]: "o1" for p in BY[name]["params"] if p["req"]}
    res = await app.call_tool(name, {**args, "body": body})
    assert "custom attribute" in _text(res)
    assert upstream["sent"] == []


async def test_group_body_plain_still_sent(upstream):
    app = _app()
    name = "action1_endpoints_groups"
    args = {p["py"]: "o1" for p in BY[name]["params"] if p["req"]}
    await app.call_tool(name, {**args, "body": {"name": "Custom servers", "include_filter": [{"field_name": "name", "field_value": "a"}]}})
    assert len(upstream["sent"]) == 1


@pytest.mark.parametrize("body", [
    {"data_sources": ["/API/data-sources/all/2052"], "simple_columns": ["Owner"]},
    {"data_sources": "2052"},
    {"summary_columns": ["custom:Owner"]},
    {"column_aliases": {"custom:Owner": "x"}},
    {"simple_columns": ["ｃustom:Owner"]},
])
async def test_report_body_more_custom_refused(upstream, body):
    name = "action1_reports_org_id_custom_post"
    args = {p["py"]: "o1" for p in BY[name]["params"] if p["req"]}
    res = await _app().call_tool(name, {**args, "body": body})
    assert "custom attribute" in _text(res)
    assert upstream["sent"] == []


async def test_report_and_group_plain_bodies_sent(upstream):
    n = "action1_reports_org_id_custom_post"
    args = {p["py"]: "o1" for p in BY[n]["params"] if p["req"]}
    await _app().call_tool(n, {**args, "body": {"name": "Custom view", "data_sources": ["/API/data-sources/all/2051"], "simple_columns": ["Name"]}})
    g = "action1_endpoints_groups"
    gargs = {p["py"]: "o1" for p in BY[g]["params"] if p["req"]}
    await _app().call_tool(g, {**gargs, "body": {"name": "g", "include_filter": [{"field_name": "name", "field_value": "custom"}]}})
    assert len(upstream["sent"]) == 2


@pytest.mark.asyncio
async def test_secret_tool_returns_long_values_whole(upstream):
    long_url = "https://x/y?t=" + "a" * 2000
    upstream["reply"] = lambda req: httpx.Response(200, json={"id": "s1", "key": "K" * 1500, "url": long_url})
    op = BY[list(G.SECRET_TOOLS)[1]]
    text = _text(await _app().call_tool(op["name"], _args(op)))
    assert long_url in text and "K" * 1500 in text


@pytest.mark.parametrize("body", [
    {"simple_columns": [{"name": "custom:Owner"}]},
    {"filter_set": {"conditions": [{"name": "Custom Attributes"}]}},
    {"data_sources": ["/API/data-sources/all/02052"]},
    {"data_sources": ["/API/data-sources/all/%32052"]},
    {"data_sources": ["/API/data-sources/all/20%352"]},
    {"simple_columns": ["cu‌stom:Owner"]},
])
async def test_report_body_nested_and_encoded_refused(upstream, body):
    name = "action1_reports_org_id_custom_post"
    args = {p["py"]: "o1" for p in BY[name]["params"] if p["req"]}
    assert "custom attribute" in _text(await _app().call_tool(name, {**args, "body": body}))
    assert upstream["sent"] == []


async def test_group_body_other_filter_keys_refused(upstream):
    name = "action1_endpoints_groups"
    args = {p["py"]: "o1" for p in BY[name]["params"] if p["req"]}
    res = await _app().call_tool(name, {**args, "body": {"name": "g", "include_filter": [{"field": "custom:Owner"}]}})
    assert "custom attribute" in _text(res)
    assert upstream["sent"] == []
