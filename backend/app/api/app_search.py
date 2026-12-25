"""앱용 검색 REST — 화면용 API 와 나눈 작고 안정된 계약 (docs/design/agent/design-app-search-api.md).

Agent 는 MCP(/api/mcp)를 쓴다. 두 길 모두 app.services.app_search 를 부른다.
"""
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.services import app_search as svc

router = APIRouter()


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")      # 모르는 조건을 조용히 무시하면 넓게 검색된다
    documents: List[str] = Field(..., min_length=1, max_length=50, description="문서 이름 (정확히 일치)")


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(..., min_length=1, max_length=4000)
    top_k: int = Field(8, ge=1, le=svc.MAX_TOP_K, description="상한. KB 파이프라인이 주는 수보다 많아지지 않는다")
    filters: Optional[SearchFilters] = None
    answer: bool = Field(False, description="true 면 답변도 생성 (LLM 사용, 수 초 더 걸림)")


class SearchChunk(BaseModel):
    chunk_id: str
    doc_id: Optional[str] = None
    document: Optional[str] = None
    score: Optional[float] = Field(None, description="같은 응답 안에서의 순서용. KB·요청끼리 비교하지 않는다")
    text: str
    truncated: bool


class SearchResponse(BaseModel):
    request_id: str
    status: Literal["ok", "partial", "disabled"]
    reason: Optional[str] = None
    chunks: List[SearchChunk]
    answer: Optional[str] = None
    unmatched_documents: List[str] = []
    skipped: List[str] = []
    errors: List[str] = []


class CatalogItem(BaseModel):
    kb_id: str
    name: str
    description: str
    searchable: bool
    graph_queryable: bool


class ChunkResponse(BaseModel):
    chunk_id: str
    document: Optional[str] = None
    section: Optional[str] = None
    text: str
    truncated: bool


@router.get("/knowledge-bases", response_model=List[CatalogItem])
async def catalog():
    return await svc.list_catalog()


@router.get("/knowledge-bases/{kb_id}/access")
async def access(kb_id: str):
    return await svc.check_access(kb_id)


@router.post("/knowledge-bases/{kb_id}", response_model=SearchResponse)
async def search(kb_id: str, req: SearchRequest):
    out = await svc.run_search(kb_id, req.query, top_k=req.top_k, answer=req.answer,
                               documents=(req.filters.documents if req.filters else None))
    if out["status"] == "error":       # 근거 0건을 '결과 없음' 으로 오해하지 않게 오류로 알린다
        raise HTTPException(status_code=503, detail={"message": "검색을 끝내지 못했습니다.", "errors": out["errors"],
                                                     "request_id": out["request_id"]})
    return {**out, "skipped": (out.get("applied_policy") or {}).get("skipped") or []}


@router.get("/knowledge-bases/{kb_id}/chunks/{chunk_id}", response_model=ChunkResponse)
async def chunk(kb_id: str, chunk_id: str):
    from app.services.agent_query import catalog as cat
    from app.services.retrieval import search_policy as sp
    _, off = await sp.guard(kb_id, "search")
    if off:
        raise HTTPException(status_code=409, detail=off["reason"])
    rows = (await cat.get_chunks(kb_id, [chunk_id], max_chars=8000))["chunks"]
    if not rows:
        raise HTTPException(status_code=404, detail="Chunk not found")
    r = rows[0]
    return {"chunk_id": r["id"], "document": r["doc"], "section": r["section"], "text": r["text"],
            "truncated": r["truncated"]}
