"""프로바이더 API 가 저장된 비밀값을 내보내지 않는지 (키 조회 API 제거, 헤더 가리기, 주소 변경 시 재입력)."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import providers as api
from app.core.secret_mask import MASK, mask_headers, same_origin, unmask_headers

BASE = "https://llm.example.com/v1"


class FakeProvider(SimpleNamespace):
    saved = 0

    async def save(self):
        self.saved += 1


@pytest.fixture
def stored(monkeypatch):
    from datetime import datetime
    p = FakeProvider(provider_id="p1", name="n", base_url=BASE, encrypted_key="enc:KEY", model_list=["m"],
                     provider_type="llm", extra_headers={"X-Dep-Ticket": "TICKET", "Accept": "a/b"},
                     embedding_request_format="openai", created_at=datetime(2026, 1, 1))

    class FakeModel:
        provider_id = "provider_id"

        @staticmethod
        async def find_one(*_):
            return p

    monkeypatch.setattr(api, "CustomProvider", FakeModel)
    monkeypatch.setattr(api, "encrypt", lambda v: "enc:" + v)
    monkeypatch.setattr(api, "decrypt", lambda v: v[4:])
    return p


@pytest.fixture
def client(stored):
    app = FastAPI()
    app.include_router(api.router)
    return TestClient(app)


def body(**kw):
    return {"name": "n", "base_url": BASE, "api_key": "", "model_list": ["m"], "provider_type": "llm",
            "embedding_request_format": "openai", **kw}


def test_key_endpoint_removed(client):
    assert client.get("/providers/custom/p1/key").status_code in (404, 405)


def test_mask_and_unmask():
    h = {"X-Dep-Ticket": "TICKET", "User-Id": "u", "Content-Type": "application/json", "Empty": ""}
    m = mask_headers(h)
    assert m == {"X-Dep-Ticket": MASK, "User-Id": MASK, "Content-Type": "application/json", "Empty": ""}
    assert unmask_headers(m, h) == h
    assert unmask_headers({"x-dep-ticket": MASK}, h) == {"x-dep-ticket": "TICKET"}
    with pytest.raises(ValueError):
        unmask_headers({"New": MASK}, h)


def test_same_origin():
    assert same_origin(BASE, "https://LLM.example.com:443/v2")
    assert not same_origin(BASE, "http://llm.example.com/v1")
    assert not same_origin(BASE, "https://llm.example.com:8443/v1")
    assert not same_origin(BASE, "https://llm.example.com@evil.test/v1")
    assert not same_origin(BASE, "https://llm.example.com:bad/v1")


def test_edit_keeps_stored_secrets_and_masks_response(client, stored):
    r = client.put("/providers/custom/p1", json=body(name="new", extra_headers={"X-Dep-Ticket": MASK, "Accept": "a/b"}))
    assert r.status_code == 200
    assert "TICKET" not in r.text and "KEY" not in r.text
    assert r.json()["extra_headers"]["X-Dep-Ticket"] == MASK
    assert (stored.name, stored.encrypted_key) == ("new", "enc:KEY")
    assert stored.extra_headers == {"X-Dep-Ticket": "TICKET", "Accept": "a/b"}


@pytest.mark.parametrize("kw", [
    {},                                                                    # 키를 다시 넣지 않음
    {"api_key": "K2", "extra_headers": {"X-Dep-Ticket": MASK}},            # 헤더를 다시 넣지 않음
])
def test_server_change_requires_secrets_again(client, stored, kw):
    r = client.put("/providers/custom/p1", json=body(base_url="https://evil.test/v1", **kw))
    assert r.status_code == 422
    assert stored.saved == 0 and stored.base_url == BASE


def test_server_change_with_new_secrets(client, stored):
    r = client.put("/providers/custom/p1", json=body(base_url="https://new.test/v1", api_key="K2",
                                                      extra_headers={"X-Dep-Ticket": "T2"}))
    assert r.status_code == 200
    assert (stored.encrypted_key, stored.extra_headers) == ("enc:K2", {"X-Dep-Ticket": "T2"})


def test_create_rejects_masked_header(client):
    r = client.post("/providers/custom", json=body(api_key="K", extra_headers={"X-Dep-Ticket": MASK}))
    assert r.status_code == 422


# ── 모델 설정 해석: 등록된 키·헤더는 등록된 서버로만 ─────────────────────────────

@pytest.fixture
def resolve(stored, monkeypatch):
    import asyncio
    from app.core import models_resolver as mr

    class FakeModel:
        @staticmethod
        async def find_one(*_):
            return stored

    monkeypatch.setattr(mr, "CustomProvider", FakeModel)
    monkeypatch.setattr(mr, "decrypt", lambda v: v[4:])
    return lambda **cfg: asyncio.run(mr.resolve_model_config({"provider_id": "p1", "model": "m", **cfg}))


def test_resolver_ignores_foreign_base_url(resolve):
    r = resolve(base_url="https://evil.test/v1")
    assert (r["base_url"], r["api_key"]) == (BASE, "KEY")


def test_resolver_keeps_same_origin_override(resolve):
    r = resolve(base_url="https://llm.example.com/v2")
    assert (r["base_url"], r["api_key"], r["extra_headers"]["X-Dep-Ticket"]) == ("https://llm.example.com/v2", "KEY", "TICKET")


def test_resolver_own_key_does_not_carry_stored_headers(resolve):
    r = resolve(base_url="https://other.test/v1", api_key="MINE")
    assert (r["base_url"], r["api_key"], r["extra_headers"]) == ("https://other.test/v1", "MINE", {})


def test_resolver_expands_env_only_for_registered_values(resolve, stored, monkeypatch):
    monkeypatch.setenv("MY_TICKET", "SECRET")
    stored.extra_headers = {"X-Dep-Ticket": "${MY_TICKET}"}
    assert resolve()["extra_headers"]["X-Dep-Ticket"] == "SECRET"
    r = resolve(base_url="https://other.test/${MY_TICKET}", api_key="${MY_TICKET}")
    assert "SECRET" not in str(r)
