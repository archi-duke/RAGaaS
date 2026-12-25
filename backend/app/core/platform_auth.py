"""플랫폼 신원 확정 미들웨어 — 플랫폼 계약 docs/platform-contract/05 §1~§3 의 파이썬 어댑터.

요청마다 행위 사용자(user_id)를 확정해 request.state.user_id 에 싣는다.
핸들러는 이 값만 신뢰한다 — body/쿼리의 user 필드 신뢰 금지.

알고리즘 (계약 05 §1):
  1. OPTIONS                          → 통과 (preflight)
  2. 공개 경로                         → 통과 (신원 없음)
  3. X-Service-Token 헤더 존재:
       constant-time 비교로 SERVICE_TOKENS(호출자별 해시)·SERVICE_TOKEN(내부 공유) 중 하나와 일치?
         일치   → user_id = X-User-Id 헤더 (act-as). introspect 생략. 통과
         불일치 → 401  (토큰 미설정이면 항상 거부 — 열리는 폴백 금지)
  4. env USE_SSO == "true":
       Authorization: Bearer <token> → introspect (사내 SSO 로 나가는 outbound 검증)
         성공 → user_id = loginid / 실패 → 401
  5. (dev 폴백): X-User-Id → X-Dev-User → env DEV_USER.
     KB_ACCESS_MODE=enforce 면 폴백 없이 401.

Starlette HTTP 미들웨어는 WebSocket 을 가로채지 않는다 — /api/v2/ws 는 main.py 에서 authenticate_ws 로 확인한다.
"""
import hashlib
import logging
import os
import time
from dataclasses import replace

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core import caller as cl

# 신원 없이 통과하는 공개 경로 (서비스별 자체 정의 — 계약 05 §1-2)
PUBLIC_PATHS = (
    "/",             # 루트 안내 (exact)
    "/docs",
    "/openapi.json",
    "/redoc",
    "/health",
)

_introspect_client: httpx.AsyncClient | None = None


class _NoTokenInLog(logging.Filter):
    """httpx 는 요청 주소를 INFO 로 남긴다. introspect 주소에는 로그인 토큰이 들어 있어 남기지 않는다."""

    def filter(self, record: logging.LogRecord) -> bool:
        return "/Account/introspect" not in record.getMessage()


logging.getLogger("httpx").addFilter(_NoTokenInLog())


def _client() -> httpx.AsyncClient:
    global _introspect_client
    if _introspect_client is None:
        verify = os.getenv("SSO_INSECURE_TLS", "false").lower() != "true"
        _introspect_client = httpx.AsyncClient(verify=verify, timeout=3.0)
    return _introspect_client


def _is_public(path: str) -> bool:
    if path == "/":
        return True
    return any(p != "/" and (path == p or path.startswith(p + "/")) for p in PUBLIC_PATHS) \
        or path == "/api/v2/health"


class SsoUnavailable(Exception):
    """SSO 가 응답하지 않음 — 로그인 실패(401)와 구분한다 (401 이면 화면이 로그인으로 계속 되돌아간다)."""


INTROSPECT_CACHE_SEC = 30       # 계약 05 §2: 60초 이하
_seen: dict = {}                # 토큰 해시 → (시각, loginid)


def sso_enabled() -> bool:
    return os.getenv("USE_SSO", "false").lower() == "true"


def identity_required() -> bool:
    """확인되지 않은 신원을 받지 않는가."""
    from app.services import kb_access
    return sso_enabled() or kb_access.mode() == "enforce"


def denied(status: int, code: str, message: str, **headers) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": {"code": code, "message": message}},
                        headers={k.replace("_", "-"): v for k, v in headers.items()})


async def login_id(token: str) -> str | None:
    """introspect + 짧은 캐시 (성공만)."""
    if not token:
        return None
    key = hashlib.sha256(token.encode()).hexdigest()
    hit = _seen.get(key)
    if hit and time.monotonic() - hit[0] < INTROSPECT_CACHE_SEC:
        return hit[1]
    loginid = await introspect(token)
    if loginid:
        if len(_seen) > 5000:
            _seen.clear()
        _seen[key] = (time.monotonic(), loginid)
    return loginid


async def introspect(token: str) -> str | None:
    """사내 SSO 로 나가는 토큰 검증 (계약 05 §2). 성공 시 loginid, 실패 시 None."""
    base = os.environ.get("SSO_INTROSPECT_URL", "").rstrip("/")
    if not base:
        return None
    try:
        r = await _client().get(f"{base}/Account/introspect", params={"token": token})
    except httpx.HTTPError as e:
        raise SsoUnavailable(type(e).__name__)
    if r.status_code >= 500:
        raise SsoUnavailable(str(r.status_code))
    if r.status_code != 200:
        return None
    try:
        d = r.json()
    except ValueError:
        return None
    if not d.get("loginid") or d.get("active") == "false":
        return None
    return d["loginid"]


async def platform_auth_middleware(request: Request, call_next):
    # 1. preflight
    if request.method == "OPTIONS":
        return await call_next(request)

    # 2. 공개 경로
    if _is_public(request.url.path):
        return await call_next(request)

    headers = request.headers

    # 3. 서비스간 인증 (X-Service-Token)
    service_token = headers.get("X-Service-Token")
    if service_token is not None:
        app_id = cl.identify_service(service_token)
        if app_id is None:
            return denied(401, "unauthenticated", "서비스 토큰이 맞지 않습니다.")
        caller = cl.from_service(headers, app_id, may_name_agent=cl.is_agent_gateway(app_id))
        if cl.rate_limited(caller):
            return denied(429, "rate_limited", "호출이 너무 많습니다. 잠시 뒤 다시 시도해 주세요.", Retry_After="60")
        request.state.user_id = caller.user_id
        cl.set_current(caller)
        return await call_next(request)

    # 4. SSO 모드 — Bearer + introspect
    if sso_enabled():
        auth = headers.get("Authorization", "")
        token = auth[7:] if auth.startswith("Bearer ") else ""
        try:
            loginid = await login_id(token)
        except SsoUnavailable:
            return denied(503, "identity_unavailable", "로그인 확인 서버가 응답하지 않습니다.")
        if not loginid:
            return denied(401, "unauthenticated", "로그인이 필요합니다.")
        request.state.user_id = loginid
        cl.set_current(cl.Caller(user_id=loginid, verified=True))
        return await call_next(request)

    # 5. dev 폴백 — 등록제로 막는 모드에서는 쓰지 않는다
    if identity_required():
        return denied(401, "unauthenticated", "신원을 확인할 수 없습니다.")
    request.state.user_id = (
        headers.get("X-User-Id")
        or headers.get("X-Dev-User")
        or os.getenv("DEV_USER", "dev")
    )
    # 확인되지 않은 신원 (verified=False) — KB 접근 기록에만 쓰인다. Agent 가 부른 것이면 서비스 호출로 적는다
    if headers.get("X-Agent-Id"):
        cl.set_current(replace(cl.from_service(headers), verified=False))
    else:
        cl.set_current(cl.Caller(user_id=request.state.user_id))
    return await call_next(request)


def get_user_id(request: Request) -> str:
    """핸들러에서 확정 신원 조회용 헬퍼."""
    return getattr(request.state, "user_id", "")


async def authenticate_ws(websocket) -> cl.Caller | None:
    """WebSocket 신원. 브라우저는 WS 에 헤더를 붙일 수 없어, 연결 뒤 첫 메시지 {"type": "auth", "token"} 로 받는다
    (주소에 넣으면 접속 기록에 남는다). 확인하지 못하면 4401 로 닫고 None."""
    import asyncio
    await websocket.accept()
    if not identity_required():
        return cl.Caller()
    loginid = None
    if sso_enabled():
        try:
            msg = await asyncio.wait_for(websocket.receive_json(), timeout=10)
            token = msg.get("token") if isinstance(msg, dict) and msg.get("type") == "auth" else None
            loginid = await login_id(token) if isinstance(token, str) else None
        except (asyncio.TimeoutError, ValueError, KeyError, SsoUnavailable):
            loginid = None
    if not loginid:
        await websocket.close(code=4401)
        return None
    return cl.Caller(user_id=loginid, verified=True)


def _deny_if(bad: bool, code: str, message: str) -> None:
    from fastapi import HTTPException
    if bad and identity_required():
        raise HTTPException(status_code=403, detail={"code": code, "message": message})


async def person_only() -> None:
    """사람이 화면에서 하는 일 (KB 만들기). 신원 확인을 켠 뒤부터 서비스 호출을 받지 않는다."""
    c = cl.current()
    _deny_if(c.service or not c.verified, "person_only", "화면에서 로그인한 사용자만 할 수 있습니다.")


async def internal_only() -> None:
    """RAGaaS 내부 서비스끼리의 호출 (문서 처리 완료 알림)."""
    c = cl.current()
    _deny_if(not (c.verified and c.app_id == cl.INTERNAL), "internal_only", "내부 서비스 전용입니다.")


async def operator_only() -> None:
    """전체에 영향을 주는 설정(모델 제공자·공용 프롬프트)을 바꾸는 API 의 의존성. 신원 확인을 켠 뒤부터 운영자만."""
    from app.services import kb_access
    c = cl.current()
    _deny_if(c.service or not c.verified or c.user_id not in kb_access.operators(),
             "operator_only", "운영자만 바꿀 수 있는 설정입니다.")
