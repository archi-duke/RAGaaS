"""문서 처리 서비스 중계. 브라우저는 문서 처리 서비스를 직접 부르지 않는다 — 거기에는 KB 접근 확인이 없다."""
from typing import Any, Dict, List

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.core import caller as cl
from app.services.ingestion.ingest_client import INGEST_SERVICE_URL, service_headers

router = APIRouter()


class SaveTriplesBody(BaseModel):
    chunk_id: str = Field(min_length=1, max_length=200)
    triples: List[Dict[str, Any]]


async def _post(path: str, body: Dict[str, Any]) -> Any:
    try:
        async with httpx.AsyncClient(timeout=600) as client:
            r = await client.post(f"{INGEST_SERVICE_URL.rstrip('/')}/api/v2/{path}", json=body,
                                  headers=service_headers(cl.current().user_id))
    except httpx.HTTPError:
        raise HTTPException(status_code=503, detail="문서 처리 서비스가 응답하지 않습니다.")
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code in (401, 403):       # 서비스 사이의 설정 문제 — 사용자의 로그인 문제로 보이지 않게
        raise HTTPException(status_code=502, detail="문서 처리 서비스와의 인증에 실패했습니다. 서비스 토큰 설정을 확인해 주세요.")
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=data.get("detail") or "문서 처리에 실패했습니다.")
    return data


@router.post("/{kb_id}/ingest/extract-chunk")
async def extract_chunk(kb_id: str, body: Dict[str, Any]):
    return await _post("extract-chunk", body)


@router.post("/{kb_id}/ingest/save-chunk-triples")
async def save_chunk_triples(kb_id: str, body: SaveTriplesBody):
    return await _post("save-chunk-triples", {**body.model_dump(), "kb_id": kb_id})
