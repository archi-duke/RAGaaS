"""같은 이름으로 다시 올리면 인제스트에 replace_existing 이 실리는지, 새 문서에는 안 실리는지."""
import asyncio
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import document as api
from app.services.ingestion import ingest_client as ic


class FakeDoc:
    kb_id = filename = "field"
    existing = None

    def __init__(self, **kw):
        self.__dict__.update({"id": "d1", "created_at": datetime(2026, 1, 1), "updated_at": datetime(2026, 1, 1),
                              "pipeline_status": "UPLOADED", "file_type": "md", **kw})

    async def save(self):
        pass

    insert = save

    def dict(self):
        return {k: v for k, v in self.__dict__.items()}

    @classmethod
    async def find_one(cls, *_):
        return cls.existing


@pytest.fixture
def client(monkeypatch, tmp_path):
    kb = SimpleNamespace(id="kb", graph_backend="none", enable_graph_rag=False, chunking_config={}, is_promoted=False,
                         chunking_strategy="fixed_size")

    class KB:
        @staticmethod
        async def get(_):
            return kb

    async def models(**_):
        return dict.fromkeys(("embedding_model", "ingest_llm", "chunk_grouping_llm", "subject_restoration_llm",
                              "noun_extraction_llm"))

    async def noop(*a, **k):
        pass

    sent = []

    async def create(**kw):
        sent.append(kw)

    monkeypatch.setattr(api, "KBModel", KB)
    monkeypatch.setattr(api, "DocModel", FakeDoc)
    monkeypatch.setattr(api, "_build_and_validate_upload_model_configs", models)
    monkeypatch.setattr(api.manager, "broadcast", noop)
    monkeypatch.setattr(api.settings, "SHARED_STORAGE_PATH", str(tmp_path))
    monkeypatch.setattr(ic.ingest_client, "create_ingest_job", create)
    app = FastAPI()
    app.include_router(api.router)
    c = TestClient(app)
    c.sent = sent
    return c


@pytest.mark.parametrize("exists", [False, True])
@pytest.mark.parametrize("how", ["file", "text"])
def test_replace_flag(client, monkeypatch, exists, how):
    monkeypatch.setattr(FakeDoc, "existing", FakeDoc(kb_id="kb", filename="a.md") if exists else None)
    if how == "file":
        r = client.post("/kb/documents", files={"file": ("a.md", b"# new")})
    else:
        r = client.post("/kb/documents/upload-text", json={"title": "a", "content": "new"})
    assert r.status_code == 200, r.text
    assert [s["replace_existing"] for s in client.sent] == [exists]


def test_preview_and_confirm_use_v2_path(monkeypatch):
    urls = []

    class Client:
        def __init__(self, **_): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass

        async def post(self, url, **kw):
            urls.append(url)
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(ic.httpx, "AsyncClient", Client)
    asyncio.run(ic.ingest_client.create_preview("kb", "d", "f", {}, {}, replace_existing=True))
    asyncio.run(ic.ingest_client.confirm_preview("p1"))
    assert [u.split("/api/")[1] for u in urls] == ["v2/preview", "v2/confirm/p1"]
