"""KB 접근 등록제: 판정 표, 모드별 동작, 모든 KB 경로가 확인을 지나는지."""
import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.kb_access import action_for
from app.core.caller import Caller, from_service, set_current
from app.services import kb_access as ka

P = ka.Policy(grants={("user", "kim"): "reader", ("user", "lee"): "editor", ("user", "own"): "owner",
                      ("agent", "t/old"): "reader", ("app", "old"): "reader"})      # 예전 등록 — 판정에 쓰지 않는다
PU = ka.Policy(grants=P.grants, allow_unattended=True)
OPEN = ka.Policy(grants={("group", "everyone"): "reader"})


def agent(user="", mode="interactive", audience=(), agent_id="t/a", app=""):
    return Caller(user_id=user, agent_id=agent_id, app_id=app, service=True, run_mode=mode, audience=audience, verified=True)


@pytest.mark.parametrize("policy,caller,action,reasons", [
    # 화면에서 직접
    (P, Caller(user_id="kim"), "read", []),
    (P, Caller(user_id="kim"), "write", ["user_not_registered"]),
    (P, Caller(user_id="lee"), "write", []),
    (P, Caller(user_id="lee"), "manage", ["user_not_registered"]),
    (P, Caller(user_id="own"), "manage", []),
    (P, Caller(user_id="admin"), "manage", []),
    (P, Caller(), "read", ["user_missing"]),
    (OPEN, Caller(), "read", ["user_missing"]),
    (OPEN, Caller(user_id="x"), "read", []),
    # 대화: 사용자 권한만. 어느 Agent 인지는 보지 않는다
    (P, agent("kim"), "read", []),
    (P, agent("x"), "read", ["user_not_registered"]),
    (P, agent("kim", agent_id="t/b"), "read", []),
    (P, agent("kim", agent_id="", app="agentd"), "read", []),
    (P, agent("x", agent_id="t/old"), "read", ["user_not_registered"]),
    (P, agent("x", agent_id="", app="old"), "read", ["user_not_registered"]),
    (P, agent(""), "read", ["user_missing"]),
    (P, agent("admin"), "read", ["user_not_registered"]),              # 운영자 특권은 Agent 를 거치면 없음
    (P, agent("own"), "write", ["service_read_only"]),
    # 위임 실행: 대화와 같은 판정. 무인 실행 허용은 필요 없지만 시작한 사람이 없으면 거부
    (P, agent("kim", mode="delegated"), "read", []),
    (P, agent("x", mode="delegated"), "read", ["user_not_registered"]),
    (PU, agent("", mode="delegated", audience=("kim",)), "read", ["user_missing"]),
    (P, agent("kim", mode="delegated", audience=("kim", "x")), "read", ["audience_not_registered"]),
    (P, agent("own", mode="delegated"), "write", ["service_read_only"]),
    # 여럿이 보는 곳 (C6)
    (P, agent("kim", audience=("kim", "lee")), "read", []),
    (P, agent("kim", audience=("kim", "x")), "read", ["audience_not_registered"]),
    (P, agent("kim", audience=("group:dev",)), "read", ["audience_not_registered"]),
    # 무인 실행 (C5)
    (PU, agent(mode="unattended", audience=("kim",)), "read", []),
    (P, agent(mode="unattended", audience=("kim",)), "read", ["unattended_not_allowed"]),
    (PU, agent(mode="unattended"), "read", ["audience_missing"]),
    (PU, agent("x", mode="unattended", audience=("kim",)), "read", ["audience_not_registered"]),
    # 내부 공유 토큰은 사용자를 대신할 수 없다
    (P, agent("kim", agent_id="", app="internal"), "read", ["internal_token"]),
    (PU, agent(mode="unattended", audience=("kim",), agent_id="", app="internal"), "read", ["internal_token"]),
])
def test_evaluate(policy, caller, action, reasons):
    d = ka.evaluate(policy, caller, action, {"admin"})
    assert (d.allowed, d.reasons) == (not reasons, reasons)


def test_run_mode_defaults_to_unattended():
    assert from_service({}).run_mode == "unattended"
    assert from_service({"X-Run-Mode": "뭔가"}).run_mode == "unattended"
    assert from_service({"X-Run-Mode": " Delegated "}).run_mode == "delegated"
    c = from_service({"X-Run-Mode": "Interactive", "X-Audience": "a, b,,"})
    assert (c.run_mode, c.audience) == ("interactive", ("a", "b"))


def test_unattended_setting_needs_verified_person_when_enforced():
    s = lambda v: SimpleNamespace(discoverable=False, allow_unattended=True, unattended_verified=v)
    got = [ka.build_policy([], s(v), need).allow_unattended for v, need in ((True, True), (False, True), (False, False))]
    assert got == [True, False, True] and ka.build_policy([], s(False), True).discoverable is False


def test_build_policy_expiry_and_verified():
    now = datetime(2026, 1, 2)
    g = lambda sid, **k: SimpleNamespace(**{**dict(subject_type="user", subject_id=sid, role="reader", status="active",
                                                   verified=True, expires_at=None), **k})
    rows = [g("a"), g("b", expires_at=now - timedelta(1)), g("c", verified=False), g("d", status="revoked")]
    assert set(ka.build_policy(rows, None, True, now).grants) == {("user", "a")}
    assert set(ka.build_policy(rows, None, False, now).grants) == {("user", "a"), ("user", "c")}


@pytest.fixture
def env(monkeypatch):
    e = SimpleNamespace(policy=P, recorded=[])

    async def load(kb_id):
        return e.policy

    async def record(kb_id, c, action, reasons, enforced):
        e.recorded.append((c.user_id, action, reasons, enforced))
    monkeypatch.setattr(ka, "load_policy", load)
    monkeypatch.setattr(ka, "_record", record)
    return e


def run(caller, action="read"):
    async def go():
        set_current(caller)
        await ka.require_kb("kb", action)
        await asyncio.gather(*ka._tasks)
    asyncio.run(go())


def test_report_mode_never_blocks(env, monkeypatch):
    monkeypatch.delenv("KB_ACCESS_MODE", raising=False)
    run(Caller(user_id="x"))
    assert env.recorded == [("x", "read", ["user_not_registered"], False)]
    run(Caller(user_id="kim"))
    env.policy = None
    run(Caller(user_id="x"))
    assert len(env.recorded) == 1


def test_enforce(env, monkeypatch):
    monkeypatch.setenv("KB_ACCESS_MODE", "enforce")
    ok = lambda u: Caller(user_id=u, verified=True)
    run(ok("kim"))
    with pytest.raises(HTTPException) as e:
        run(ok("x"))
    assert (e.value.status_code, e.value.detail["code"], e.value.detail["request"]["url"]) == \
           (403, "kb_forbidden", "/ragaas/request-access/kb")
    with pytest.raises(HTTPException) as e:
        run(Caller(user_id="kim"))
    assert e.value.detail["reasons"] == ["identity_not_verified"]
    # 숨긴 KB: 볼 수 없는 사람에게는 없는 KB 와 똑같다. 읽을 수 있는 사람의 쓰기 거부는 403
    env.policy = ka.Policy(grants=P.grants, discoverable=False)
    with pytest.raises(HTTPException) as hidden:
        run(ok("x"))
    with pytest.raises(HTTPException) as w:
        run(ok("kim"), "write")
    env.policy = None
    with pytest.raises(HTTPException) as gone:
        run(ok("x"))
    assert (hidden.value.status_code, hidden.value.detail) == (gone.value.status_code, gone.value.detail) == (404, gone.value.detail)
    assert w.value.status_code == 403


def test_unknown_mode_is_strict(monkeypatch):
    monkeypatch.setenv("KB_ACCESS_MODE", "enforced")
    assert ka.mode() == "enforce"


def test_describe(env, monkeypatch):
    async def go(c):
        set_current(c)
        return await ka.describe("kb"), await ka.visibility("kb")
    monkeypatch.setenv("KB_ACCESS_MODE", "report")
    d, v = asyncio.run(go(Caller(user_id="x")))
    assert (d["enforced"], d["allowed"], d["would_allow"], v) == (False, None, False, (True, None)) and d["request"]
    monkeypatch.setenv("KB_ACCESS_MODE", "enforce")
    d, v = asyncio.run(go(Caller(user_id="kim", verified=True)))
    assert (d["allowed"], d["request"], v) == (True, None, (True, True))


# ── 빠진 경로가 없는지 ────────────────────────────────────────────────────────

def _routes():
    from app.api import agent_query, app_search, document, graph_viewer, kb_access, knowledge_base, retrieval, schema_alignment
    for m in (agent_query, app_search, document, graph_viewer, kb_access, knowledge_base, retrieval, schema_alignment):
        for r in m.router.routes:
            for method in r.methods:
                yield m.__name__.split(".")[-1], method, r.path


def test_action_table():
    t = {(m, p): action_for(m, p) for _, m, p in _routes() if "{kb_id}" in p}
    assert {k for k, v in t.items() if v is None} == {
        ("GET", "/knowledge-bases/{kb_id}/access"), ("GET", "/{kb_id}/access/me"), ("POST", "/{kb_id}/access/requests")}
    assert {p for (m, p), v in t.items() if v == "read" and m != "GET"} == {
        "/{kb_id}/retrieve", "/{kb_id}/chat", "/{kb_id}/chat/stream", "/knowledge-bases/{kb_id}", "/{kb_id}/agent/values",
        "/{kb_id}/agent/entities", "/{kb_id}/agent/entity", "/{kb_id}/agent/chunks", "/{kb_id}/agent/plan"}
    assert {(m, p) for (m, p), v in t.items() if v == "manage"} == {
        ("DELETE", "/{kb_id}"), ("POST", "/{kb_id}/agent/sparql"), ("GET", "/{kb_id}/access/grants"),
        ("POST", "/{kb_id}/access/grants"), ("DELETE", "/{kb_id}/access/grants/{grant_id}"),
        ("PUT", "/{kb_id}/access/settings"), ("POST", "/{kb_id}/access/requests/{grant_id}/decision"),
        ("GET", "/{kb_id}/access/denials"), ("GET", "/{kb_id}/access/events")}


def test_http_routes_are_guarded(env, monkeypatch):
    """앱에 실제로 붙은 KB 경로를 모두 불러 막히는지 본다."""
    pytest.importorskip("mcp")
    from fastapi.testclient import TestClient
    import main
    monkeypatch.setenv("KB_ACCESS_MODE", "enforce")
    monkeypatch.setenv("SERVICE_TOKEN", "t")
    client = TestClient(main.app, raise_server_exceptions=False)
    seen = 0
    for path, ops in main.app.openapi()["paths"].items():
        for method, op in ops.items():
            where = {p["name"]: p["in"] for p in op.get("parameters", [])}
            if "kb_id" not in where or path.endswith(("/access", "/access/me", "/access/requests")):
                continue
            url = path
            for name, loc in where.items():
                url = url.replace("{%s}" % name, "x")
            r = client.request(method, url, params={"kb_id": "x"} if where["kb_id"] == "query" else None,
                               headers={"X-Service-Token": "t", "X-User-Id": "nobody"})
            assert r.status_code == 403, (method, path, r.status_code)
            seen += 1
    assert seen > 80


def test_mcp_tools_are_guarded(env, monkeypatch):
    pytest.importorskip("mcp")
    import json
    from app.mcp_server import mcp
    monkeypatch.setenv("KB_ACCESS_MODE", "enforce")
    args = dict(kb_id="kb", terms=["a"], names=["a"], name="a", kind="k", chunk_ids=["a"], query="q")

    async def go():
        out = {}
        for t in await mcp.list_tools():
            props = (getattr(t, "input_schema", None) or t.inputSchema)["properties"]
            if "kb_id" in props and t.name != "check_access":
                r = await mcp.call_tool(t.name, {k: v for k, v in args.items() if k in props})
                out[t.name] = str(r)
        return out
    set_current(Caller(user_id="x", verified=True))
    out = asyncio.run(go())
    assert len(out) == 7 and all("kb_forbidden" in v for v in out.values()), out
