"""같은 문서를 다시 올릴 때 옛 청크·트리플이 남지 않는지 (저장소는 메모리 가짜)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.api import ingest as api


class FakeStore:
    def __init__(self):
        self.rows, self.deletes = [], 0

    async def insert_chunks(self, kb_id, doc_id, chunks, embeddings):
        self.rows += [(doc_id, c["content"]) for c in chunks]

    async def insert_triples(self, kb_id, doc_id, triples, generate_inverse=True):
        self.rows += [(doc_id, t["object"]) for t in triples]

    async def delete_by_doc_id(self, kb_id, doc_id):
        self.deletes += 1
        self.rows = [r for r in self.rows if r[0] != doc_id]


def result(text, triples=True):
    node = SimpleNamespace(node_id=f"id-{text}", metadata={}, get_content=lambda: text)
    t = [{"subject": "s", "predicate": "p", "object": text}] if triples else []
    return {"nodes": [node], "embeddings": [[0.0]], "triples": t, "node_count": 1, "triple_count": len(t)}


@pytest.fixture
def env(monkeypatch):
    e = SimpleNamespace(milvus=FakeStore(), fuseki=FakeStore(), neo4j=FakeStore(), out=result("old"), gate=None)
    monkeypatch.setattr(api, "milvus_connector", e.milvus)
    monkeypatch.setattr(api, "fuseki_connector", e.fuseki)
    monkeypatch.setattr(api, "neo4j_connector", e.neo4j)
    monkeypatch.setattr(api, "jobs", {})
    monkeypatch.setattr(api, "preview_cache", {})

    async def process(*a, **k):
        out = e.out
        if e.gate:
            await e.gate.wait()
        if isinstance(out, Exception):
            raise out
        return out

    async def read(_):
        return "본문"

    async def save_triples(*a):
        pass

    from app.utils import file_utils, temp_storage as ts
    monkeypatch.setattr(api.ingest_pipeline, "process", process)
    monkeypatch.setattr(file_utils, "read_text_file", read)
    monkeypatch.setattr(ts.temp_storage, "save_triples", save_triples)
    return e


def req(graph=True, **kw):
    return api.IngestRequest(kb_id="kb", doc_id="d1", file_path="a.md", graph_store="fuseki" if graph else "neo4j",
                             graph={"extractor_type": "simple" if graph else "none"},
                             enable_subject_restoration=False, embedding_model={"model": "e"},
                             ingest_llm={"model": "m"}, **kw)


async def submit(r):
    """엔드포인트로 작업을 만들고 백그라운드 작업을 태스크로 돌린다."""
    tasks = []
    bg = SimpleNamespace(add_task=lambda f, *a: tasks.append(asyncio.create_task(f(*a))))
    resp = await api.create_ingest_job(r, bg)
    return resp.job_id, tasks[0]


async def run(r):
    jid, task = await submit(r)
    await task
    return api.jobs[jid]


def test_reupload_replaces_chunks_and_triples(env):
    async def go():
        env.milvus.rows.append(("d2", "다른 문서"))
        await run(req())
        env.out = result("new")
        job = await run(req(replace_existing=True))
        assert job["status"] == api.JobStatus.COMPLETED
    asyncio.run(go())
    assert env.milvus.rows == [("d2", "다른 문서"), ("d1", "new")]
    assert env.fuseki.rows == [("d1", "new")]


def test_failed_reupload_keeps_old_content(env):
    async def go():
        await run(req())
        env.out = RuntimeError("추출 실패")
        assert (await run(req(replace_existing=True)))["status"] == api.JobStatus.FAILED
    asyncio.run(go())
    assert env.milvus.rows == [("d1", "old")]


def test_vector_only_kb_does_not_touch_graph_store(env):
    async def go():
        env.out = result("new", triples=False)
        assert (await run(req(graph=False, replace_existing=True)))["status"] == api.JobStatus.COMPLETED
    asyncio.run(go())
    assert (env.milvus.deletes, env.neo4j.deletes, env.fuseki.deletes) == (1, 0, 0)


def test_reupload_cancels_unfinished_older_job(env):
    async def go():
        env.gate = slow = asyncio.Event()
        old_id, old_task = await submit(req())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        env.gate, env.out = None, result("new")
        await run(req(replace_existing=True))
        slow.set()
        await old_task
        assert api.jobs[old_id]["status"] == api.JobStatus.CANCELLED
    asyncio.run(go())
    assert env.milvus.rows == [("d1", "new")]


@pytest.mark.parametrize("replace,expected", [(True, ["new"]), (False, ["old", "new"])])
def test_confirm_preview_honours_replace_flag(env, replace, expected):
    env.milvus.rows, env.fuseki.rows = [("d1", "old")], [("d1", "old")]
    api.jobs["j"] = {"status": api.JobStatus.PENDING, "progress": 0}
    api.preview_cache["p"] = {"kb_id": "kb", "doc_id": "d1", "graph_store": "fuseki", "replace_existing": replace,
                              "generate_inverse_relations": False, "alignment": None, **result("new")}
    asyncio.run(api._save_preview_data("j", "p", False, None))
    assert api.jobs["j"]["status"] == api.JobStatus.COMPLETED
    assert [r[1] for r in env.milvus.rows] == expected
    assert [r[1] for r in env.fuseki.rows] == expected
