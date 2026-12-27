"""요청한 쪽의 신원. platform_auth 미들웨어가 채우고 KB 접근 판정이 읽는다."""
import hashlib
import hmac
import logging
import os
import time
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Deque, Dict, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

INTERACTIVE, UNATTENDED = "interactive", "unattended"
DELEGATED = "delegated"             # 사람이 시작했지만 대화는 아닌 실행 (평가 등). 판정은 대화와 같고 기록만 구분한다
WITH_PERSON = (INTERACTIVE, DELEGATED)
INTERNAL = "internal"               # 공유 SERVICE_TOKEN 으로 들어온 호출 (RAGaaS 내부 서비스)


@dataclass(frozen=True)
class Caller:
    user_id: str = ""
    agent_id: str = ""
    app_id: str = ""                # 서비스 토큰의 주인
    service: bool = False           # 서비스 토큰으로 들어옴
    run_mode: str = INTERACTIVE
    audience: Tuple[str, ...] = field(default_factory=tuple)
    verified: bool = False          # 서비스 토큰·SSO 로 확인됨 (dev 폴백이면 False)


_current: ContextVar[Caller] = ContextVar("ragaas_caller", default=Caller())


def current() -> Caller:
    return _current.get()


def set_current(caller: Caller) -> None:
    _current.set(caller)


def from_service(headers: Mapping[str, str], app_id: str = "", may_name_agent: bool = True) -> Caller:
    """서비스 토큰이 맞은 요청. 실행 종류가 없거나 모르는 값이면 더 엄격한 unattended 로 본다."""
    mode = (headers.get("X-Run-Mode") or "").strip().lower()
    agent = (headers.get("X-Agent-Id") or "").strip() if may_name_agent else ""
    return Caller(user_id=(headers.get("X-User-Id") or "").strip(), agent_id=agent, app_id=app_id,
                  service=True, run_mode=mode if mode in WITH_PERSON else UNATTENDED,
                  audience=tuple(a.strip() for a in (headers.get("X-Audience") or "").split(",") if a.strip()),
                  verified=True)


# ── 서비스 토큰 ──────────────────────────────────────────────────────────────

def _names(env: str, default: str = "") -> set:
    return {n.strip() for n in os.getenv(env, default).split(",") if n.strip()}


def service_tokens() -> Dict[str, str]:
    """SERVICE_TOKENS="agentd:<sha256>,crm:<sha256>" → {이름: 해시}. 값은 토큰이 아니라 sha256 이다."""
    out: Dict[str, str] = {}
    for item in _names("SERVICE_TOKENS"):
        name, _, digest = item.partition(":")
        name, digest = name.strip(), digest.strip().lower()
        if not name or name == INTERNAL or len(digest) != 64 or set(digest) - set("0123456789abcdef"):
            logger.error(f"SERVICE_TOKENS 항목을 쓸 수 없습니다: {name or '(이름 없음)'} — '이름:sha256' 형식이어야 합니다")
            continue
        out[name] = digest
    return out


def identify_service(token: str) -> Optional[str]:
    """토큰의 주인. 맞는 것이 없으면 None."""
    shared = os.getenv("SERVICE_TOKEN", "")
    if shared and hmac.compare_digest(token.encode(), shared.encode()):
        return INTERNAL
    digest = hashlib.sha256(token.encode()).hexdigest()
    hit = None
    for name, want in service_tokens().items():
        if hmac.compare_digest(digest, want):
            hit = name
    return hit


def is_agent_gateway(app_id: str) -> bool:
    """Agent 를 대신해 부를 수 있는 서비스인가. 다른 앱이 보낸 X-Agent-Id 는 무시한다."""
    return app_id in _names("AGENT_GATEWAYS", "agentd")


# ── 호출 상한 (서비스별, 이 프로세스 안에서) ──────────────────────────────────

_calls: Dict[str, Deque[float]] = {}


def rate_limited(caller: Caller) -> bool:
    """SERVICE_RATE_PER_MIN (기본 0 = 상한 없음). Agent 는 Agent 마다 따로 센다. 내부 서비스는 세지 않는다."""
    try:
        limit = int(os.getenv("SERVICE_RATE_PER_MIN", "0"))
    except ValueError:
        logger.error("SERVICE_RATE_PER_MIN 은 숫자여야 합니다 — 상한 없이 동작합니다")
        return False
    if limit <= 0 or caller.app_id == INTERNAL:
        return False
    now = time.monotonic()
    if len(_calls) > 5000:
        for k in [k for k, q in _calls.items() if not q or now - q[-1] > 60]:
            del _calls[k]
    q = _calls.setdefault(f"{caller.app_id}\x1f{caller.agent_id}", deque())
    while q and now - q[0] > 60:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False
