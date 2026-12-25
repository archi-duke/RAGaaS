"""셸 플랫폼의 권한 조회 — KB 접근 등록의 '권한 조건' 이 쓴다 (docs/design/agent/design-kb-access.md §1).

GET {PLATFORM_API_URL}/api/v1/Account/me?app=<스코프>, 물어볼 사람은 X-User-Id 로 보낸다 → {user, authority: {코드: 정수}}.
설정이 없으면 쓰지 않는다 (조건 등록도 받지 않는다).
"""
import asyncio
import logging
import os
import re
import time
from typing import Dict, Iterable, NamedTuple, Optional, Set, Tuple

import httpx

logger = logging.getLogger(__name__)

CACHE_SEC = 60          # 셸 계약의 상한. 권한을 회수해도 최대 이만큼 남는다
FAIL_SEC = 5            # 셸이 응답하지 않을 때 요청마다 시간 한도까지 기다리지 않게
TIMEOUT_SEC = 3.0
CONCURRENCY = 8


class Condition(NamedTuple):
    app: str
    code: str
    min_level: int

    def __str__(self) -> str:
        return f"{self.app}:{self.code}>={self.min_level}"


class AuthorityUnavailable(RuntimeError):
    """셸에서 권한을 확인하지 못함 — '권한 없음' 과 다르다."""


def parse(text: str) -> Optional[Condition]:
    """'agent_plt:AGENT>=15' → Condition. 형식이 다르면 None."""
    m = re.fullmatch(r"([A-Za-z0-9_-]{1,40}):([A-Za-z0-9_]{1,40})>=([1-9][0-9]{0,3})", text or "")
    return Condition(m[1], m[2], int(m[3])) if m else None


def configured() -> bool:
    return bool(os.getenv("PLATFORM_API_URL", "").strip() and os.getenv("PLATFORM_SERVICE_TOKEN", "").strip())


_cache: Dict[Tuple[str, str], Tuple[float, Optional[Dict[str, int]]]] = {}     # 값이 None 이면 확인 실패


async def _fetch(user_id: str, app: str) -> Dict[str, int]:
    url = os.getenv("PLATFORM_API_URL", "").strip().rstrip("/") + "/api/v1/Account/me"
    async with httpx.AsyncClient(timeout=TIMEOUT_SEC) as client:
        r = await client.get(url, params={"app": app}, headers={
            "X-Service-Token": os.getenv("PLATFORM_SERVICE_TOKEN", "").strip(), "X-User-Id": user_id})
    if r.status_code == 404:        # 셸에 없는 사용자
        return {}
    if r.status_code != 200:
        raise AuthorityUnavailable(f"HTTP {r.status_code}")
    body = r.json()
    # 셸이 다른 신원으로 답했으면(토큰 불일치 후 기본 사용자 등) 그 권한을 이 사람 것으로 쓰지 않는다
    if str((body.get("user") or {}).get("knoxId") or "").lower() != user_id.lower():
        raise AuthorityUnavailable("응답의 사용자가 물어본 사용자와 다름")
    return {k: v for k, v in (body.get("authority") or {}).items() if isinstance(v, int) and not isinstance(v, bool)}


async def levels(user_id: str, app: str) -> Dict[str, int]:
    """이 사람의 {코드: 레벨}. 확인하지 못하면 AuthorityUnavailable."""
    if not user_id or not re.fullmatch(r"[\x21-\x7e]{1,200}", user_id):      # 헤더에 실을 수 없는 ID 는 셸에도 없다
        return {}
    if not configured():
        raise AuthorityUnavailable("셸 연결 설정 없음")
    key, now = (user_id, app), time.monotonic()
    hit = _cache.get(key)
    if hit and now - hit[0] < (FAIL_SEC if hit[1] is None else CACHE_SEC):
        if hit[1] is None:
            raise AuthorityUnavailable("조금 전 확인 실패")
        return hit[1]
    try:
        got = await _fetch(user_id, app)
    except Exception as e:
        _cache[key] = (now, None)
        logger.warning(f"[Authority] 셸 권한 확인 실패: {type(e).__name__} {e}")
        raise e if isinstance(e, AuthorityUnavailable) else AuthorityUnavailable(type(e).__name__) from e
    if len(_cache) > 5000:
        _cache.clear()
    _cache[key] = (now, got)
    return got


async def matching(users: Iterable[str], conditions: Iterable[Condition]) -> Tuple[Set[str], bool]:
    """조건을 하나라도 만족하는 사람들과, 확인하지 못한 사람이 있었는지."""
    conds, ok, failed = list(conditions), set(), False
    sem = asyncio.Semaphore(CONCURRENCY)

    async def one(user: str) -> None:
        nonlocal failed
        missed = False
        for app in dict.fromkeys(c.app for c in conds):
            try:
                async with sem:
                    lv = await levels(user, app)
            except AuthorityUnavailable:
                missed = True
                continue
            if any(c.app == app and lv.get(c.code, 0) >= c.min_level for c in conds):
                ok.add(user)
                return
        failed = failed or missed

    await asyncio.gather(*(one(u) for u in dict.fromkeys(users)))
    return ok, failed
