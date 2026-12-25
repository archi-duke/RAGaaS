"""앱용 검색 (REST /api/v2/search, MCP list_kbs·search·check_access 가 함께 쓰는 서비스 함수).

설계: docs/design/agent/design-app-search-api.md
KB 접근 권한 확인(등록제)은 이 모듈에 넣는다 — REST 와 MCP 가 같은 판정을 지나게.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

from app.services.retrieval import search_policy as sp

MAX_TOP_K = 20
SNIPPET_CHARS = 800


async def list_catalog() -> List[Dict[str, Any]]:
    """KB 카탈로그. 이름·설명과 쓸 수 있는 검색만 — 내부 설정(모델·파이프라인)은 싣지 않는다."""
    from app.models.knowledge_base import KnowledgeBase
    rows = await KnowledgeBase.find_all().to_list()
    return [{"kb_id": str(k.id), "name": k.name, "description": (k.description or "")[:500],
             "allowed": None,        # 등록제 적용 전 — 판정하지 않음 (check_access 와 같은 뜻)
             "searchable": bool(sp.summarize(k.pipeline_config)["search_filters"]),
             "graph_queryable": (k.graph_backend or "") == "ontology",
             "graph_backend": k.graph_backend or "none"} for k in rows]


async def check_access(kb_id: str) -> Dict[str, Any]:
    """이 KB 를 볼 수 있는가. 등록제가 적용되기 전이라 판정하지 않는다 (allowed=null)."""
    await _get_kb(kb_id)
    return {"kb_id": kb_id, "enforced": False, "allowed": None,
            "message": "KB 접근 등록제가 아직 적용되지 않았습니다. 지금은 모든 요청이 조회할 수 있습니다."}


async def _get_kb(kb_id: str):
    from app.models.knowledge_base import KnowledgeBase
    kb = await KnowledgeBase.get(kb_id)
    if not kb:
        raise error(404, "kb_not_found", "KB 를 찾을 수 없습니다.")
    return kb


def error(status: int, code: str, message: str, **extra) -> HTTPException:
    """앱 계약의 오류 모양: {"detail": {"code", "message", ...}} — 앱은 문구가 아니라 code 로 구분한다."""
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


async def list_documents(kb_id: str) -> List[Dict[str, Any]]:
    """문서 필터에 쓸 이름 목록. 처리 설정·파일 경로는 싣지 않는다."""
    from app.models.document import Document
    await _get_kb(kb_id)
    rows = await Document.find({"kb_id": kb_id}).sort("filename").to_list()
    return [{"doc_id": str(d.id), "document": d.filename, "status": d.status,
             "updated_at": d.updated_at.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"} for d in rows]


async def get_chunk(kb_id: str, chunk_id: str) -> Dict[str, Any]:
    """근거 원문. 그 KB 의 컬렉션만 보므로 다른 KB 의 chunk_id 는 없는 것으로 나온다."""
    from app.services.agent_query import catalog
    await _get_kb(kb_id)
    _, off = await sp.guard(kb_id, "search")
    if off:
        raise error(409, "search_disabled", off["reason"])
    rows = (await catalog.get_chunks(kb_id, [chunk_id], max_chars=8000))["chunks"]
    if not rows:
        raise error(404, "chunk_not_found", "이 KB 에 그 청크가 없습니다.")
    r = rows[0]
    return {"chunk_id": r["id"], "document": r["doc"], "section": r["section"], "text": r["text"],
            "truncated": r["truncated"]}


async def _doc_names(doc_ids: List[str]) -> Dict[str, str]:
    from app.models.document import Document
    if not doc_ids:
        return {}
    rows = await Document.find({"_id": {"$in": doc_ids}}).to_list()
    return {str(d.id): d.filename for d in rows}


async def _doc_ids_by_name(kb_id: str, names: List[str]) -> Dict[str, str]:
    from app.models.document import Document
    rows = await Document.find({"kb_id": kb_id, "filename": {"$in": names}}).to_list()
    return {d.filename: str(d.id) for d in rows}


async def run_search(kb_id: str, query: str, *, top_k: int = 8, answer: bool = False,
                     documents: Optional[List[str]] = None, agentic: str = "pipeline",
                     caller: str = "api") -> Dict[str, Any]:
    """KB 운영 파이프라인으로 검색한다. documents 는 문서 이름 목록(정확히 일치)."""
    from app.api.retrieval import ChatRequest, chat_with_kb

    await _get_kb(kb_id)
    out: Dict[str, Any] = {"request_id": str(uuid.uuid4()), "status": "ok", "chunks": []}
    doc_ids = None
    if documents is not None:      # 빈 목록도 조건이다 — 전체 검색으로 넓히지 않는다
        found = await _doc_ids_by_name(kb_id, documents)
        out["unmatched_documents"] = [n for n in documents if n not in found]
        doc_ids = list(found.values())
        if not doc_ids:          # 조건에 맞는 문서가 없다 — 전체 검색으로 넓히지 않는다
            if answer:
                out["answer"] = ""
            return out

    resp = await chat_with_kb(kb_id, ChatRequest(query=query, config="live", caller=caller, answer=answer,
                                                 agentic="skip" if agentic == "skip" else "pipeline",
                                                 doc_ids=doc_ids))
    d = resp.model_dump()
    out.update(applied_policy=d.get("applied_policy"), execution_time=d.get("execution_time"))
    if d.get("status") == "disabled":
        out.update(status="disabled", reason="이 KB 의 운영 파이프라인에 검색 필터가 없습니다 — 검색 결과 없음.")
        return out

    rows = [c for c in (d.get("chunks") or []) if c.get("chunk_id") != "GRAPH_METADATA_ONLY"]
    errors = [e["message"] for e in d.get("infra_errors") or []] or \
             [f"{f.get('stage')}: {f.get('message')}" for f in d.get("stage_failures") or [] if f.get("kind") == "error"]
    if errors:
        out.update(status="partial" if rows else "error", errors=errors)
    rows = rows[: max(1, min(top_k, MAX_TOP_K))]
    names = await _doc_names(list({(c.get("metadata") or {}).get("doc_id") for c in rows} - {None}))
    for c in rows:
        doc_id = (c.get("metadata") or {}).get("doc_id")
        text = c.get("content") or ""
        out["chunks"].append({"chunk_id": c.get("chunk_id"), "doc_id": doc_id, "document": names.get(doc_id),
                              "score": c.get("score"), "text": text[:SNIPPET_CHARS],
                              "truncated": len(text) > SNIPPET_CHARS})
    g = next((c.get("graph_metadata") for c in d.get("chunks") or [] if c.get("graph_metadata")), None) or {}
    out.update(result_summary=g.get("result_summary"), triples=(g.get("triples") or [])[:40])
    if answer:
        out["answer"] = d.get("answer")
    return out
