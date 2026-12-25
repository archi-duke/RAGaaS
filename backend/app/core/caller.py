"""요청한 쪽의 신원. platform_auth 미들웨어가 채우고 KB 접근 판정이 읽는다."""
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Mapping, Tuple

INTERACTIVE, UNATTENDED = "interactive", "unattended"


@dataclass(frozen=True)
class Caller:
    user_id: str = ""
    agent_id: str = ""
    app_id: str = ""                # 서비스 토큰의 주인 (호출자별 토큰 전에는 비어 있음)
    service: bool = False           # 서비스 토큰으로 들어옴
    run_mode: str = INTERACTIVE
    audience: Tuple[str, ...] = field(default_factory=tuple)
    verified: bool = False          # 서비스 토큰·SSO 로 확인됨 (dev 폴백이면 False)


_current: ContextVar[Caller] = ContextVar("ragaas_caller", default=Caller())


def current() -> Caller:
    return _current.get()


def set_current(caller: Caller) -> None:
    _current.set(caller)


def from_service(headers: Mapping[str, str]) -> Caller:
    """서비스 토큰이 맞은 요청. 실행 종류가 없거나 모르는 값이면 더 엄격한 unattended 로 본다."""
    mode = (headers.get("X-Run-Mode") or "").strip().lower()
    return Caller(user_id=(headers.get("X-User-Id") or "").strip(), agent_id=(headers.get("X-Agent-Id") or "").strip(),
                  service=True, run_mode=INTERACTIVE if mode == INTERACTIVE else UNATTENDED,
                  audience=tuple(a.strip() for a in (headers.get("X-Audience") or "").split(",") if a.strip()),
                  verified=True)
