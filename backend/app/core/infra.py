"""인프라 응답 없음 알림 (2026-11-30).

인프라 주소는 환경마다 달라서 따로 감시하지 않는다. 대신 요청을 처리하다 Mongo·Milvus·Fuseki·Neo4j 가
응답하지 않으면 그 사실을 사용자에게 알린다. 검색 코드 곳곳이 조회 예외를 빈 결과로 바꾸므로
(그래서 장애가 '정보 없음' 답변처럼 보였다) 예외와 별개로 요청 단위 기록에 남긴다.

알림에는 서비스 이름만 싣고 주소·계정은 싣지 않는다.
"""
from __future__ import annotations

import contextvars
import socket
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError

SERVICES = {
    "mongo": "MongoDB(설정·문서 정보)",
    "milvus": "Milvus(벡터 저장소)",
    "fuseki": "Fuseki(그래프 저장소)",
    "neo4j": "Neo4j(그래프 저장소)",
    "llm": "언어 모델",
    "embedding": "임베딩 모델",
}
MODEL_KINDS = {
    "quota": "모델 제공자의 잔액이나 사용 한도가 부족합니다",
    "auth": "모델 제공자가 인증을 거부했습니다",
    "rate": "모델 제공자의 호출 한도를 넘었습니다",
    "rejected": "모델 제공자가 요청을 거부했습니다",
    "server": "모델 제공자에서 오류가 났습니다",
}

# 요청마다 새 dict. 스레드(to_thread)·태스크로 컨텍스트가 복사돼도 같은 객체를 가리킨다.
_FAILURES: "contextvars.ContextVar[Optional[Dict[str, Dict[str, Any]]]]" = contextvars.ContextVar(
    "ragaas_infra_failures", default=None)


def begin() -> None:
    """요청 하나의 기록을 시작한다."""
    _FAILURES.set({})


def note(service: str, kind: str) -> None:
    """응답 없음을 기록. kind: connect(연결 실패) | timeout(시간 초과), 모델은 MODEL_KINDS 도. 요청 밖에서는 아무 일도 하지 않는다."""
    rec = _FAILURES.get()
    if rec is None:
        return
    cur = rec.setdefault(service, {"kind": kind, "count": 0})
    cur["count"] += 1
    if kind == "connect":
        cur["kind"] = kind


def is_down(service: str) -> bool:
    """이 요청에서 이미 응답이 없다고 본 서비스인가 — 남은 호출이 매번 시간 한도까지 기다리지 않게 한다.

    연결 실패는 1번, 시간 초과는 2번부터 (느린 질의 하나를 장애로 보지 않는다).
    """
    cur = (_FAILURES.get() or {}).get(service)
    return bool(cur) and (cur["kind"] == "connect" or cur["count"] >= 2)


def noted(service: str) -> bool:
    """이 요청에서 응답 없음이 한 번이라도 있었나 — 그때 만든 결과는 캐시에 남기지 않는다."""
    return service in (_FAILURES.get() or {})


def message(service: str, kind: str) -> str:
    if service in ("llm", "embedding"):
        what = MODEL_KINDS.get(kind) or ("응답 시간이 초과됐습니다" if kind == "timeout" else "연결되지 않습니다")
        return f"모델 호출 실패 ({SERVICES[service]}): {what}."
    what = "응답 시간이 초과됐습니다" if kind == "timeout" else "연결되지 않습니다"
    return f"인프라 응답 없음: {SERVICES.get(service, service)}에 {what}."


def errors() -> List[Dict[str, str]]:
    return [{"service": s, "kind": c["kind"], "message": message(s, c["kind"])}
            for s, c in (_FAILURES.get() or {}).items()]


def model_kind(status: int, text: str = "") -> Optional[str]:
    """모델 제공자의 HTTP 응답이 실패인가 → quota | auth | rate | server | rejected | None.

    잔액 부족도 429 로 오는 제공자가 있다 (Z.ai 1113, OpenAI insufficient_quota) — 기다려도 풀리지 않으므로 나눈다.
    """
    if status < 400:
        return None
    t = (text or "").lower()
    if status == 402 or (status in (400, 403, 429) and any(
            k in t for k in ('"1113"', "insufficient_quota", "insufficient balance", "insufficient credit"))):
        return "quota"
    if status in (401, 403):
        return "auth"
    if status == 429:
        return "rate"
    return "server" if status >= 500 else "rejected"


def network_kind(e: BaseException) -> Optional[str]:
    """HTTP·소켓 예외가 응답 없음인가 → connect | timeout | None (질의 오류·404 는 None)."""
    if isinstance(e, HTTPError):
        return "connect" if e.code in (502, 503, 504) else None
    if isinstance(e, URLError):
        # urllib 은 연결 단계 실패(시간 초과 포함)를 URLError 로 감싼다
        return "connect"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timeout"
    if isinstance(e, (ConnectionError, socket.gaierror)):
        return "connect"
    return None


def milvus_kind(e: BaseException) -> Optional[str]:
    """Milvus 예외가 응답 없음인가 (컬렉션 없음·잘못된 식 등은 None)."""
    if isinstance(e, (TimeoutError, socket.timeout)) or type(e).__name__ == "TimeoutError":
        return "timeout"
    t = f"{type(e).__name__} {e}".lower()
    if any(k in t for k in ("fail connecting", "failed to connect", "connectionnotexist", "should create connection",
                            "unavailable", "connection refused")):
        return "connect"
    if any(k in t for k in ("deadline exceeded", "deadline_exceeded", "timed out", "timeout")):
        return "timeout"
    return None


def classify(e: BaseException) -> Optional[Dict[str, str]]:
    """예외 → {service, kind, message}. 인프라 응답 없음이 아니면 None."""
    service = kind = None
    try:
        from pymongo.errors import ConnectionFailure, NetworkTimeout
        if isinstance(e, ConnectionFailure):
            service, kind = "mongo", "timeout" if isinstance(e, NetworkTimeout) else "connect"
    except ImportError:
        pass
    if service is None:
        from app.core.milvus import MilvusUnavailableError
        if isinstance(e, MilvusUnavailableError):
            k = getattr(e, "kind", None)
            if k:
                service, kind = "milvus", k
    if service is None:
        try:
            from neo4j.exceptions import ServiceUnavailable, SessionExpired
            if isinstance(e, (ServiceUnavailable, SessionExpired)):
                service, kind = "neo4j", "connect"
        except ImportError:
            pass
    if service is None:
        return None
    return {"service": service, "kind": kind, "message": message(service, kind)}
