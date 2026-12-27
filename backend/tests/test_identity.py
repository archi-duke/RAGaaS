"""신원 확인: 호출자별 토큰, Agent 대행, SSO, 상한, WebSocket, 운영자·내부 전용."""
import asyncio
import hashlib

import pytest

pytest.importorskip("mcp")
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import main
from app.core import caller as cl
from app.core import platform_auth as pa
from app.core.websocket_manager import ConnectionManager
from app.services import kb_access as ka

h = lambda t: hashlib.sha256(t.encode()).hexdigest()
POLICY = ka.Policy(grants={("user", "kim"): "reader"})


@pytest.fixture
def env(monkeypatch):
    for k in ("USE_SSO", "KB_ACCESS_MODE", "SERVICE_TOKEN", "SERVICE_TOKENS", "RAGAAS_ADMINS", "SERVICE_RATE_PER_MIN", "AGENT_GATEWAYS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SERVICE_TOKEN", "shared")
    monkeypatch.setenv("SERVICE_TOKENS", f"agentd:{h('a-token')},crm:{h('c-token')}")
    monkeypatch.setenv("RAGAAS_ADMINS", "root")
    pa._seen.clear()
    cl._calls.clear()

    async def introspect(token):
        if token == "down":
            raise pa.SsoUnavailable()
        return token[3:] if token.startswith("ok-") else None

    async def load(kb_id):
        return POLICY if kb_id == "kb" else None

    async def record(*a):
        pass
    monkeypatch.setattr(pa, "introspect", introspect)
    monkeypatch.setattr(ka, "load_policy", load)
    monkeypatch.setattr(ka, "_record", record)
    return monkeypatch


client = TestClient(main.app, raise_server_exceptions=False)


def access(**headers):
    r = client.get("/api/v2/search/knowledge-bases/kb/access", headers={k.replace("_", "-"): v for k, v in headers.items()})
    return r.status_code, r.json().get("reasons", r.json().get("detail"))


def test_token_owner_decides_what_it_may_claim(env):
    env.setenv("KB_ACCESS_MODE", "enforce")
    talk = dict(X_User_Id="kim", X_Run_Mode="interactive")
    assert access(X_Service_Token="a-token", X_Agent_Id="t/a", **talk) == (200, [])
    assert access(X_Service_Token="a-token", X_Agent_Id="t/b", **talk) == (200, [])
    assert access(X_Service_Token="a-token", **talk) == (200, [])                       # Agent 가 없어도 사용자로 판정
    assert access(X_Service_Token="a-token", X_Run_Mode="interactive") == (200, ["user_missing"])
    assert access(X_Service_Token="shared", **talk) == (200, ["internal_token"])        # 내부 토큰은 사용자를 대신하지 못한다
    assert access(X_Service_Token="c-token", **talk) == (200, [])
    env.setenv("SERVICE_TOKENS", f"other:{h('o-token')}")        # 토큰 목록에서 빠진 앱은 바로 막힌다
    assert access(X_Service_Token="a-token", **talk)[0] == 401
    assert access(X_Service_Token=h("o-token"), **talk)[0] == 401     # 해시를 알아도 토큰이 아니다


def test_bad_token_entries_are_ignored(env):
    env.setenv("SERVICE_TOKENS", f"a:plain,internal:{h('x')},:{h('y')},ok:{h('z')}")
    assert cl.service_tokens() == {"ok": h("z")}
    env.delenv("SERVICE_TOKEN")
    assert cl.identify_service("") is None


def test_sso_login(env):
    assert access(X_User_Id="kim") == (200, [])      # 켜기 전에는 폴백
    env.setenv("USE_SSO", "true")
    r = client.get("/api/v2/search/knowledge-bases/kb/access", headers={"X-User-Id": "kim"})
    assert (r.status_code, r.json()["detail"]["code"]) == (401, "unauthenticated")
    assert access(Authorization="Bearer ok-kim") == (200, [])
    assert access(Authorization="Bearer no")[0] == 401
    r = client.get("/api/v2/search/knowledge-bases/kb/access", headers={"Authorization": "Bearer down"})
    assert (r.status_code, r.json()["detail"]["code"]) == (503, "identity_unavailable")


def test_enforce_has_no_dev_fallback(env):
    env.setenv("KB_ACCESS_MODE", "enforce")
    assert access(X_User_Id="kim")[0] == 401
    assert client.get("/health/../api/v2/providers", headers={}).status_code == 401
    assert client.put("/api/v2/providers/builtin/health", headers={}).status_code == 401


def test_rate_limit_per_agent(env):
    env.setenv("SERVICE_RATE_PER_MIN", "2")
    a = dict(X_Service_Token="a-token", X_Agent_Id="t/a")
    assert [access(**a)[0] for _ in range(3)] == [200, 200, 429]
    assert access(**{**a, "X_Agent_Id": "t/b"})[0] == 200
    assert [access(X_Service_Token="shared")[0] for _ in range(3)] == [200] * 3


GLOBAL = [("PUT", "/api/v2/providers/builtin/openai/key"), ("POST", "/api/v2/providers/fetch-models"),
          ("POST", "/api/v2/providers/custom"), ("PUT", "/api/v2/providers/custom/x"), ("DELETE", "/api/v2/providers/custom/x"),
          ("PUT", "/api/v2/knowledge-bases/settings/rerank-prompt"), ("PUT", "/api/v2/knowledge-bases/settings/chat-prompt"),
          ("POST", "/api/v2/knowledge-bases/extraction-rules/save"), ("POST", "/api/v2/knowledge-bases/query-prompt/save"),
          ("POST", "/api/v2/knowledge-bases/extraction-prompt/save")]


def code(r):
    d = r.json().get("detail")
    return d.get("code") if isinstance(d, dict) else None


@pytest.mark.parametrize("method,path", GLOBAL)
def test_global_settings_operator_only(env, method, path):
    env.setenv("USE_SSO", "true")
    call = lambda **hd: client.request(method, path, headers={k.replace("_", "-"): v for k, v in hd.items()})
    assert code(call(Authorization="Bearer ok-kim")) == "operator_only"
    assert code(call(X_Service_Token="a-token", X_User_Id="root")) == "operator_only"


def test_no_unlisted_global_writes():
    """KB 에 속하지 않는 쓰기 API 가 새로 생기면 여기서 드러난다."""
    known = {(m, p) for m, p in GLOBAL}
    found = set()
    for path, ops in main.app.openapi()["paths"].items():
        for m, op in ops.items():
            if m != "get" and "kb_id" not in {p["name"] for p in op.get("parameters", [])}:
                found.add((m.upper(), path.replace("{provider_id}", "openai" if "builtin" in path else "x")))
    assert found - known == {("POST", "/api/v2/knowledge-bases/"), ("POST", "/api/v2/knowledge-bases/ingest/callback"),
                             ("POST", "/api/v2/knowledge-bases/extraction-rules/validate")}


def test_callback_and_create(env):
    env.setenv("USE_SSO", "true")
    cb = "/api/v2/knowledge-bases/ingest/callback"
    assert code(client.post(cb, json={}, headers={"Authorization": "Bearer ok-root"})) == "internal_only"
    assert code(client.post(cb, json={}, headers={"X-Service-Token": "a-token"})) == "internal_only"
    assert client.post(cb, json={}, headers={"X-Service-Token": "shared"}).status_code == 422
    assert code(client.post("/api/v2/knowledge-bases/", json={}, headers={"X-Service-Token": "a-token"})) == "person_only"


def ws(first=None):
    try:
        with client.websocket_connect("/api/v2/ws/kb") as s:
            if first:
                s.send_json(first)
            s.send_text("ping")
            s.close()
            return "open"
    except WebSocketDisconnect as e:
        return e.code


def ws_closed_code(first):
    with client.websocket_connect("/api/v2/ws/kb") as s:
        s.send_json(first)
        with pytest.raises(WebSocketDisconnect) as e:
            s.receive_text()
        return e.value.code


def test_websocket(env):
    assert ws() == "open"
    env.setenv("USE_SSO", "true")
    env.setenv("KB_ACCESS_MODE", "enforce")
    assert ws_closed_code({"type": "auth", "token": "no"}) == 4401
    assert ws_closed_code(["x"]) == 4401
    assert ws_closed_code({"type": "auth", "token": "down"}) == 4401
    assert ws_closed_code({"type": "auth", "token": "ok-lee"}) == 4403
    assert ws({"type": "auth", "token": "ok-kim"}) == "open"


def test_broadcast_rechecks_permission(env):
    env.setenv("KB_ACCESS_MODE", "enforce")

    class WS:
        def __init__(self):
            self.sent, self.closed = [], None

        async def send_text(self, t):
            self.sent.append(t)

        async def close(self, code):
            self.closed = code
    kim, lee, m = WS(), WS(), ConnectionManager()
    m.register(kim, "kb", cl.Caller(user_id="kim", verified=True))
    m.register(lee, "kb", cl.Caller(user_id="lee", verified=True))
    asyncio.run(m.broadcast("kb", {"a": 1}))
    assert (len(kim.sent), lee.sent, lee.closed, m.active_connections["kb"]) == (1, [], 4403, [kim])


def test_login_token_is_not_logged(caplog):
    import logging
    log = logging.getLogger("httpx")
    with caplog.at_level(logging.INFO, logger="httpx"):
        log.info('HTTP Request: %s %s "%s"', "GET", "http://sso/Account/introspect?token=secret", "200")
        log.info('HTTP Request: %s %s "%s"', "GET", "http://x/other", "200")
    assert [r.getMessage() for r in caplog.records] == ['HTTP Request: GET http://x/other "200"']


@pytest.mark.parametrize("method,path", [("GET", "/grants"), ("POST", "/grants"), ("DELETE", "/grants/x"), ("PUT", "/settings"),
                                         ("POST", "/requests/x/decision"), ("GET", "/denials"), ("GET", "/events")])
def test_grants_are_guarded_in_report_mode_once_identity_is_on(env, method, path):
    """기록만 하는 모드에서 만든 등록이 막는 모드에서 효력을 가지므로, 등록 관리는 미리 막는다."""
    url = "/api/v2/knowledge-bases/kb/access" + path
    call = lambda **hd: client.request(method, url, headers={k.replace("_", "-"): v for k, v in hd.items()})
    assert call(X_User_Id="kim").status_code != 403                 # 신원 확인을 켜기 전
    env.setenv("USE_SSO", "true")
    assert code(call(Authorization="Bearer ok-kim")) == "kb_forbidden"
    assert code(call(X_Service_Token="a-token", X_User_Id="root", X_Agent_Id="t/a", X_Run_Mode="interactive")) == "kb_forbidden"
    assert call(Authorization="Bearer ok-root").status_code != 403
    assert client.get("/api/v2/search/knowledge-bases/kb/access", headers={"Authorization": "Bearer ok-lee"}).json()["enforced"] is False
