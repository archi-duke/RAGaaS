"""플랫폼 신원 확정 미들웨어 — 플랫폼 계약 docs/platform-contract/05 §1~§3 의 파이썬 어댑터.

요청마다 행위 사용자(user_id)를 확정해 request.state.user_id 에 싣는다.
핸들러는 이 값만 신뢰한다 — body/쿼리의 user 필드 신뢰 금지.

알고리즘 (계약 05 §1):
  1. OPTIONS                          → 통과 (preflight)
  2. 공개 경로                         → 통과 (신원 없음)
  3. X-Service-Token 헤더 존재:
       constant-time 비교로 env SERVICE_TOKEN 과 일치?
         일치   → user_id = X-User-Id 헤더 (act-as). introspect 생략. 통과
         불일치 → 401  (SERVICE_TOKEN 미설정이면 항상 거부 — 열리는 폴백 금지)
  4. USE_SSO=true 또는 KB_ACCESS_MODE=enforce → 401. 화면은 backend 의 중계 API 를 쓴다
  5. (dev 폴백): X-User-Id → X-Dev-User → env DEV_USER
"""
import hmac
import os

from starlette.requests import Request
from starlette.responses import JSONResponse

# 신원 없이 통과하는 공개 경로 (서비스별 자체 정의 — 계약 05 §1-2)
PUBLIC_PATHS = (
    "/",             # 루트 안내 (exact)
    "/docs",
    "/openapi.json",
    "/redoc",
    "/health",
)


def _is_public(path: str) -> bool:
    if path == "/":
        return True
    return any(p != "/" and (path == p or path.startswith(p + "/")) for p in PUBLIC_PATHS)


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
        expected = os.getenv("SERVICE_TOKEN", "")
        if expected and hmac.compare_digest(service_token, expected):
            request.state.user_id = headers.get("X-User-Id", "")
            return await call_next(request)
        return JSONResponse(status_code=401, content={"detail": "invalid service token"})

    # 4. 신원 확인을 켜면 backend 의 서비스 토큰만 받는다 — 이 서비스에는 KB 접근 확인이 없다
    if os.getenv("USE_SSO", "false").lower() == "true" or \
            os.getenv("KB_ACCESS_MODE", "report").strip().lower() not in ("report", "off"):
        return JSONResponse(status_code=401, content={"detail": "service token required"})

    # 5. dev 폴백
    request.state.user_id = (
        headers.get("X-User-Id")
        or headers.get("X-Dev-User")
        or os.getenv("DEV_USER", "dev")
    )
    return await call_next(request)


def get_user_id(request: Request) -> str:
    """핸들러에서 확정 신원 조회용 헬퍼."""
    return getattr(request.state, "user_id", "")


def service_headers(user_id: str = "") -> dict:
    """서비스간 호출 헤더 (플랫폼 계약 05 §3) — X-Service-Token + act-as X-User-Id."""
    headers: dict = {}
    token = os.getenv("SERVICE_TOKEN", "")
    if token:
        headers["X-Service-Token"] = token
    if user_id:
        headers["X-User-Id"] = user_id
    return headers
