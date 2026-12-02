"""인프라 응답 없음 알림 (2026-11-30) — 조회 예외가 빈 결과로 바뀌어도 응답 없음은 남아야 한다."""
import asyncio
import socket
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import pytest

from app.core import infra
from app.core.fuseki import FusekiClient
from app.core.milvus import MilvusUnavailableError, run_milvus


@pytest.fixture(autouse=True)
def fresh():
    infra.begin()


def _client(exc):
    w = MagicMock()
    w.query.side_effect = exc
    return patch("app.core.fuseki.SPARQLWrapper", return_value=w), w


def test_fuseki_connect_failure_is_noted_and_rest_fails_fast():
    p, w = _client(URLError(ConnectionRefusedError(61, "refused 10.1.2.3")))
    with p:
        c = FusekiClient()
        assert c.query_sparql("kb", "q") == {}
        assert c.query_sparql("kb", "q") == {}
    assert w.query.call_count == 1
    errs = infra.errors()
    assert [e["service"] for e in errs] == ["fuseki"]
    assert "10.1.2.3" not in errs[0]["message"] and "Fuseki" in errs[0]["message"]


def test_one_slow_query_does_not_stop_the_rest():
    p, w = _client(socket.timeout("timed out"))
    with p:
        c = FusekiClient()
        for _ in range(3):
            c.query_sparql("kb", "q")
    assert w.query.call_count == 2
    assert infra.errors()[0]["kind"] == "timeout"


@pytest.mark.parametrize("exc", [ValueError("bad query"), HTTPError("u", 404, "nf", None, None),
                                 HTTPError("u", 400, "bad", None, None)])
def test_query_errors_are_not_infra(exc):
    p, _ = _client(exc)
    with p:
        FusekiClient().query_sparql("kb", "q")
    assert infra.errors() == []


def test_milvus_kinds():
    from pymilvus.exceptions import MilvusException

    def down():
        raise MilvusException(2, "Fail connecting to server on 10.1.2.3:19530")

    def missing():
        raise MilvusException(100, "collection not found")

    with pytest.raises(MilvusUnavailableError) as e:
        asyncio.run(run_milvus(missing))
    assert infra.classify(e.value) is None
    with pytest.raises(MilvusUnavailableError) as e:
        asyncio.run(run_milvus(down))
    assert infra.classify(e.value)["service"] == "milvus"
    assert "10.1.2.3" not in str(e.value)


def test_record_is_shared_with_threads_and_tasks_but_not_requests():
    async def req(svc):
        infra.begin()
        await asyncio.to_thread(infra.note, svc, "connect")
        await asyncio.create_task(asyncio.sleep(0))
        return [e["service"] for e in infra.errors()]

    async def main():
        return await asyncio.gather(asyncio.create_task(req("fuseki")), asyncio.create_task(req("milvus")))

    assert asyncio.run(main()) == [["fuseki"], ["milvus"]]


def test_mongo_down_is_503_without_address():
    from fastapi.testclient import TestClient
    from pymongo.errors import ServerSelectionTimeoutError
    from main import app   # 운영 진입점 (uvicorn main:app)
    with patch("app.api.knowledge_base.KBModel.find_all",
               side_effect=ServerSelectionTimeoutError("10.1.2.3:27017 refused")):
        r = TestClient(app, raise_server_exceptions=False).get("/api/v2/knowledge-bases/")
    assert r.status_code == 503
    assert r.json()["infra"]["service"] == "mongo" and "10.1.2.3" not in r.text


# --- 용어 사전 표기로 앵커 연결 ---------------------------------------------------

def _anchors(primary, aliases, graph):
    from app.services.retrieval.graph_backends.fuseki import FusekiBackend
    b = FusekiBackend()
    with patch.object(b, "_resolve_entity_to_uri", side_effect=lambda kb, e: graph.get(e)):
        return b._resolve_anchors("kb", "", [], {"primary_entities": primary, "lexicon_aliases": aliases}, lambda m: None)


G = {"아인슈타인": "http://rag.local/inst/아인슈타인", "광양자 가설": "http://rag.local/inst/광양자_가설"}


def test_missing_primary_links_through_lexicon():
    got = _anchors(["아인슈타인", "광양자설"], {"광양자설": "광양자 가설"}, G)
    assert [u for _, u in got] == [G["아인슈타인"], G["광양자 가설"]]


def test_no_alias_keeps_old_behaviour():
    assert len(_anchors(["아인슈타인", "광양자설"], {}, G)) == 1


def test_direct_match_wins_over_alias():
    got = _anchors(["아인슈타인"], {"아인슈타인": "광양자 가설"}, G)
    assert [u for _, u in got] == [G["아인슈타인"]]


def test_expand_query_entities_alias_only_when_unambiguous():
    from app.services.agent_query import lexicon as lx
    from types import SimpleNamespace as N

    def ent(label, syn):
        return N(label=label, norm=lx._compact(label), variants=[], ko=[], en=[], syn=syn, broader=[],
                 concept_only=False, skip=False)

    idx = lx.build_index([ent("광양자 가설", ["광양자설"]), ent("갑", ["공통말"]), ent("을", ["공통말"])])

    async def fake_idx(_):
        return idx

    async def noop(_):
        return None

    with patch.object(lx, "get_index", fake_idx), patch.object(lx, "ensure_fresh", noop):
        r = asyncio.run(lx.expand_query_entities("kb", ["광양자설", "공통말"], []))
    assert r["aliases"] == {"광양자설": "광양자 가설"}


def test_catalog_built_while_down_is_not_cached():
    from app.services.retrieval.graph_backends.fuseki import FusekiBackend
    b = FusekiBackend()

    async def empty(_):
        return {"key_pairs": [], "ignore_pairs": [], "value_map": {}}

    p, _ = _client(URLError("refused"))
    with p, patch.object(b, "_load_schema_rules", empty), patch.object(b, "_load_schema_overlay", empty):
        asyncio.run(b._class_catalog("kb-down", lambda m: None))
    assert "kb-down" not in FusekiBackend._CLASS_CATALOG_CACHE
