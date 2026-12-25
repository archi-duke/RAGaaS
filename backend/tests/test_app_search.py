"""앱용 검색: 계약(필드·검증), 문서 필터가 넓어지거나 섞이지 않는지, 상태 구분."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import app_search as api
from app.api import retrieval
from app.core.milvus import doc_filter_expr
from app.services import app_search as svc
from app.services.retrieval import search_policy as sp

URL = "/knowledge-bases/kb"


@pytest.fixture
def env(monkeypatch):
    e = SimpleNamespace(calls=[], resp={}, docs={"a.md": "d1"})

    async def chat(kb_id, req):
        e.calls.append(req)
        base = dict(answer="답", chunks=[], applied_policy={"skipped": ["graph (문서 필터)"]})
        return retrieval.ChatResponse(**{**base, **e.resp})

    async def ids(kb_id, names):
        return {n: e.docs[n] for n in names if n in e.docs}

    async def names(doc_ids):
        return {i: n for n, i in e.docs.items() if i in doc_ids}

    async def kb(_):
        return SimpleNamespace()

    monkeypatch.setattr(retrieval, "chat_with_kb", chat)
    monkeypatch.setattr(svc, "_doc_ids_by_name", ids)
    monkeypatch.setattr(svc, "_doc_names", names)
    monkeypatch.setattr(svc, "_get_kb", kb)
    app = FastAPI()
    app.include_router(api.router)
    e.client = TestClient(app)
    return e


def chunk(i, text="본문", doc="d1"):
    return {"chunk_id": f"c{i}", "content": text, "score": 0.5, "metadata": {"doc_id": doc, "secret_setting": 1}}


def test_contract_fields_and_limits(env):
    env.resp = {"chunks": [chunk("GRAPH")] + [chunk(i, "가" * 900) for i in range(30)]}
    env.resp["chunks"][0]["chunk_id"] = "GRAPH_METADATA_ONLY"
    r = env.client.post(URL, json={"query": "q", "top_k": 3})
    d = r.json()
    assert r.status_code == 200 and d["status"] == "ok" and d["request_id"]
    assert [c["chunk_id"] for c in d["chunks"]] == ["c0", "c1", "c2"]
    assert set(d["chunks"][0]) == {"chunk_id", "doc_id", "document", "score", "text", "truncated"}
    assert (d["chunks"][0]["document"], len(d["chunks"][0]["text"]), d["chunks"][0]["truncated"]) == ("a.md", 800, True)
    assert "applied_policy" not in d and d["answer"] is None
    assert env.calls[0].answer is False and env.calls[0].doc_ids is None


@pytest.mark.parametrize("body", [
    {"query": ""}, {"query": "q", "top_k": 21}, {"query": "q", "filters": {"tags": ["x"]}},
    {"query": "q", "filters": {"documents": []}}, {"query": "q", "pipeline": {"stages": []}},
])
def test_rejects_bad_request(env, body):
    assert env.client.post(URL, json=body).status_code == 422
    assert env.calls == []


def test_document_filter(env):
    d = env.client.post(URL, json={"query": "q", "filters": {"documents": ["a.md", "없음.md"]}}).json()
    assert env.calls[0].doc_ids == ["d1"]
    assert (d["unmatched_documents"], d["skipped"]) == (["없음.md"], ["graph (문서 필터)"])


def test_unknown_documents_do_not_widen_search(env):
    d = env.client.post(URL, json={"query": "q", "filters": {"documents": ["없음.md"]}}).json()
    assert (d["chunks"], d["unmatched_documents"], env.calls) == ([], ["없음.md"], [])
    assert asyncio.run(svc.run_search("kb", "q", documents=[]))["chunks"] == [] and env.calls == []


def test_status_disabled_error_partial(env):
    env.resp = {"status": "disabled"}
    assert env.client.post(URL, json={"query": "q"}).json()["status"] == "disabled"
    env.resp = {"infra_errors": [{"service": "milvus", "kind": "timeout", "message": "Milvus 응답 없음"}]}
    r = env.client.post(URL, json={"query": "q"})
    assert r.status_code == 503 and r.json()["detail"]["errors"] == ["Milvus 응답 없음"] and r.json()["detail"]["code"] == "search_failed"
    env.resp["chunks"] = [chunk(1)]
    assert env.client.post(URL, json={"query": "q"}).json()["status"] == "partial"


def test_chunk_of_other_kb_is_404(env, monkeypatch):
    from app.core import milvus
    from app.services.agent_query import catalog

    class Collection:
        def __init__(self, ids):
            self.ids = ids

        def load(self):
            pass

        def query(self, expr, **_):
            return [{"chunk_id": i, "content": "원문", "metadata": {}, "doc_id": None} for i in self.ids if f'"{i}"' in expr]

    async def ok(*_):
        return {}, None

    monkeypatch.setattr(milvus, "create_collection", lambda kb: Collection({"kb": ["mine"], "other": ["theirs"]}[kb]))
    monkeypatch.setattr(catalog, "_kb", ok)
    monkeypatch.setattr(sp, "guard", ok)
    assert env.client.get(URL + "/chunks/mine").json()["text"] == "원문"
    r = env.client.get(URL + "/chunks/theirs")
    assert (r.status_code, r.json()["detail"]["code"]) == (404, "chunk_not_found")
    assert env.client.get("/knowledge-bases/other/chunks/theirs").status_code == 200

    async def off(*_):
        return {}, {"reason": "검색 필터 없음"}
    monkeypatch.setattr(sp, "guard", off)
    r = env.client.get(URL + "/chunks/mine")
    assert (r.status_code, r.json()["detail"]["code"]) == (409, "search_disabled")


def test_pipeline_for_documents():
    graph = {"type": "graph", "id": "g", "on_failure": "a", "params": {"top_k": 7}}
    p, skipped = sp.for_documents({"stages": [{"type": "smalltalk"}, {"type": "agentic"}, graph, {"type": "answer_check"}]})
    assert [s["type"] for s in p["stages"]] == ["smalltalk", "ann", "answer_check"]
    assert p["stages"][1]["params"]["top_k"] == 7 and len(skipped) == 2
    p, _ = sp.for_documents({"stages": [graph, {"type": "ann", "id": "a", "params": {"top_k": 3}}]})
    assert [(s["type"], s["params"]) for s in p["stages"]] == [("ann", {"top_k": 3})]
    assert sp.for_documents({"stages": [{"type": "smalltalk"}]})[0]["stages"] == [{"type": "smalltalk"}]   # 검색 필터 없음은 그대로


def test_doc_filter_expr():
    assert doc_filter_expr(None) is None
    assert doc_filter_expr([]) == "doc_id in []"
    assert doc_filter_expr(['a" or 1==1']) == 'doc_id in ["a\\" or 1==1"]'
