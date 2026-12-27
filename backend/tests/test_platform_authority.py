"""KB 등록의 권한 조건: 셸 조회, 판정, 확인 실패를 '권한 없음' 과 구분."""
import asyncio
from dataclasses import replace

import httpx
import pytest
from fastapi import HTTPException

from app.api.kb_access import _clean_subject
from app.core.caller import Caller, set_current
from app.services import kb_access as ka
from app.services import platform_authority as pa

USERS = {"admin.a": {"AGENT": 15}, "user.b": {"AGENT": 1}, "none.c": {}}
P = ka.Policy(grants={("authority", "agent_plt:AGENT>=15"): "reader", ("user", "kim"): "reader"})


@pytest.fixture
def shell(monkeypatch):
    class S:
        asked, reply = [], None

        def handle(self, r):
            u = r.headers["X-User-Id"]
            self.asked.append((u, r.url.params["app"]))
            assert r.headers["X-Service-Token"] == "shell" and r.url.path == "/api/v1/Account/me"
            if isinstance(self.reply, Exception):
                raise self.reply
            if self.reply:
                return self.reply
            if u not in USERS:
                return httpx.Response(404)
            return httpx.Response(200, json={"user": {"knoxId": u}, "authority": USERS[u]})
    s = S()
    s.asked = []
    real = httpx.AsyncClient
    monkeypatch.setattr(pa.httpx, "AsyncClient", lambda **k: real(transport=httpx.MockTransport(s.handle)))
    monkeypatch.setenv("PLATFORM_API_URL", "http://shell/")
    monkeypatch.setenv("PLATFORM_SERVICE_TOKEN", "shell")
    monkeypatch.setenv("KB_ACCESS_MODE", "enforce")
    monkeypatch.setenv("RAGAAS_ADMINS", "op")
    pa._failed.clear()

    async def load(_):
        return P

    async def record(*a):
        pass
    monkeypatch.setattr(ka, "load_policy", load)
    monkeypatch.setattr(ka, "_record", record)
    return s


def status(c, action="read"):
    async def go():
        set_current(c)
        await ka.require_kb("kb", action)
    try:
        asyncio.run(go())
        return 200
    except HTTPException as e:
        return e.status_code, e.detail["code"]


person = lambda u: Caller(user_id=u, verified=True)
agent = lambda u, aud=(): Caller(user_id=u, agent_id="t/a", service=True, verified=True, audience=aud)
NO = (403, "kb_forbidden")


@pytest.mark.parametrize("c,action,want", [
    (person("admin.a"), "read", 200), (person("user.b"), "read", NO), (person("none.c"), "read", NO),
    (person("gone"), "read", NO), (person("admin.a"), "write", NO), (person("한글"), "read", NO),
    (agent("admin.a"), "read", 200), (agent("user.b"), "read", NO),
    (agent("kim", ("admin.a",)), "read", 200), (agent("kim", ("admin.a", "user.b")), "read", NO),
])
def test_condition(shell, c, action, want):
    assert status(c, action) == want


def test_asks_only_when_needed(shell):
    assert status(person("kim")) == status(person("op")) == 200 and shell.asked == []
    assert status(person("admin.a")) == 200 and shell.asked == [("admin.a", "agent_plt")]


def test_change_applies_to_next_request(shell, monkeypatch):
    assert status(person("admin.a")) == 200
    monkeypatch.setitem(USERS, "admin.a", {"AGENT": 14})        # 회수
    assert status(person("admin.a")) == NO
    monkeypatch.setitem(USERS, "admin.a", {"AGENT": 15})        # 다시 줌
    assert status(person("admin.a")) == 200


def test_recovers_after_failure(shell, monkeypatch):
    shell.reply = httpx.Response(500)
    assert status(person("admin.a")) == (503, "authority_unavailable")
    shell.reply = None
    monkeypatch.setattr(pa, "FAIL_SEC", 0)
    assert status(person("admin.a")) == 200 and not pa._failed


@pytest.mark.parametrize("reply", [
    httpx.ConnectError("x"), httpx.Response(401), httpx.Response(500), httpx.Response(200, text="<html>"),
    httpx.Response(200, json={"user": {"knoxId": "someone"}, "authority": {"AGENT": 15}}),     # 다른 사람의 권한
])
def test_unknown_is_denied_but_not_called_forbidden(shell, reply):
    shell.reply = reply
    assert status(person("admin.a")) == (503, "authority_unavailable")
    assert status(person("kim")) == 200                                                        # 직접 등록은 그대로
    assert status(replace(agent("admin.a"), run_mode="unattended")) == NO                         # 다른 이유도 있어 다시 해도 같은 거부
    n = len(shell.asked)
    status(person("admin.a"))
    assert len(shell.asked) == n                                                               # 바로 다시 묻지 않는다


def test_register(shell, monkeypatch):
    assert _clean_subject("authority", " agent_plt:AGENT>=15 ", "reader") == "agent_plt:AGENT>=15"
    for sid, role in (("AGENT>=15", "reader"), ("a:B>=0", "reader"), ("a:B>15", "reader"), ("agent_plt:AGENT>=15", "owner")):
        with pytest.raises(HTTPException):
            _clean_subject("authority", sid, role)
    monkeypatch.delenv("PLATFORM_SERVICE_TOKEN")
    with pytest.raises(HTTPException) as e:
        _clean_subject("authority", "agent_plt:AGENT>=15", "reader")
    assert "연결되지 않아" in e.value.detail
