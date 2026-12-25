"""KB 접근 판정과 등록 관리 (docs/design/agent/design-kb-access.md).

판정 규칙 (agent-platform docs/design/zeroone-agent.md 5.6):
- 사람이 있는 대화: 사용자 등록 ∩ Agent(또는 앱) 등록. 결과를 받는 사람이 더 있으면 그 사람들도 모두.
- 사람 없는 실행: Agent(앱) 등록 + KB '무인 실행 허용' + 받는 사람 모두 등록. 받는 사람을 모르면 거부.
- 화면에서 직접: 사용자 등록. 운영자는 화면에서 모든 KB 를 다룬다 (Agent 를 거치면 운영자도 등록이 필요).

KB_ACCESS_MODE: report(기본 — 막지 않고 막혔을 요청만 기록) | enforce(막음) | off
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Tuple

from fastapi import HTTPException

from app.core import caller as cl
from app.services import platform_authority as pa

logger = logging.getLogger(__name__)

EVERYONE = "everyone"
AUTHORITY_UNKNOWN = "authority_unavailable"
ROLES = ("reader", "editor", "owner")
NEEDS = {"read": "reader", "write": "editor", "manage": "owner"}
CACHE_SEC = 10                  # 해제가 곧 반영되게 짧게
MAX_DENIAL_ROWS = 500           # KB 당 — 주체를 바꿔 가며 부르는 요청이 기록을 끝없이 늘리지 않게


def mode() -> str:
    m = os.getenv("KB_ACCESS_MODE", "report").strip().lower()
    if m in ("report", "enforce", "off"):
        return m
    logger.error(f"KB_ACCESS_MODE 값을 모릅니다: {m!r} — enforce 로 동작합니다")
    return "enforce"


def operators() -> set:
    return {u.strip() for u in os.getenv("RAGAAS_ADMINS", "").split(",") if u.strip()}


@dataclass
class Policy:
    """한 KB 의 등록 상태."""
    grants: Dict[Tuple[str, str], str] = field(default_factory=dict)    # (종류, ID) → role
    discoverable: bool = True
    allow_unattended: bool = False
    by_authority: FrozenSet[str] = frozenset()      # 이 요청에 나온 사람 중 '권한 조건' 을 만족하는 사람 (with_authority)
    authority_unknown: bool = False                 # 셸에서 확인하지 못한 사람이 있음


@dataclass
class Decision:
    allowed: bool
    reasons: List[str] = field(default_factory=list)


# ── 판정 (순수 함수) ─────────────────────────────────────────────────────────

def _has(policy: Policy, kind: str, sid: str, need: str) -> bool:
    role = policy.grants.get((kind, sid))
    return role is not None and ROLES.index(role) >= ROLES.index(need)


def _person_ok(policy: Policy, user_id: str, need: str) -> bool:
    return bool(user_id) and (_has(policy, "user", user_id, need) or _has(policy, "group", EVERYONE, need)
                              or (need == "reader" and user_id in policy.by_authority))


def _receiver_ok(policy: Policy, who: str) -> bool:
    """받는 사람: 사용자 ID, 또는 'group:<ID>' (그 그룹 자체가 등록돼 있어야 함)."""
    if who.startswith("group:"):
        return _has(policy, "group", who[6:], "reader") or _has(policy, "group", EVERYONE, "reader")
    return _person_ok(policy, who, "reader")


def evaluate(policy: Policy, c: cl.Caller, action: str = "read", ops: Iterable[str] = ()) -> Decision:
    need = NEEDS[action]
    reasons: List[str] = []
    if not c.service:
        if c.user_id and c.user_id in set(ops):
            return Decision(True)
        if not _person_ok(policy, c.user_id, need):
            reasons.append("user_not_registered" if c.user_id else "user_missing")
        return Decision(not reasons, reasons)

    # 서비스 호출 (agentd·앱): 대신 부르는 쪽도 등록돼 있어야 한다. Agent·앱은 읽기만.
    if action != "read":
        reasons.append("service_read_only")
    if c.agent_id:
        if not _has(policy, "agent", c.agent_id, "reader"):
            reasons.append("agent_not_registered")
    elif not (c.app_id and _has(policy, "app", c.app_id, "reader")):
        reasons.append("app_not_registered")

    receivers = list(c.audience)
    if c.run_mode == cl.INTERACTIVE:
        if not _person_ok(policy, c.user_id, "reader"):
            reasons.append("user_not_registered" if c.user_id else "user_missing")
    else:
        if not policy.allow_unattended:
            reasons.append("unattended_not_allowed")
        if not receivers:
            reasons.append("audience_missing")
        if c.user_id:           # 원래 사용자가 있으면 그 사람보다 넓어지지 않는다
            receivers.append(c.user_id)
    if any(not _receiver_ok(policy, r) for r in receivers):
        reasons.append("audience_not_registered")
    return Decision(not reasons, reasons)


async def with_authority(policy: Policy, c: cl.Caller) -> Policy:
    """등록에 권한 조건이 있으면, 다른 등록으로 볼 수 없는 사람만 셸에 물어 채운다."""
    conds = [x for x in (pa.parse(sid) for kind, sid in policy.grants if kind == "authority") if x]
    if not conds:
        return policy
    people = [u for u in (c.user_id, *c.audience) if u and not u.startswith("group:")
              and not _person_ok(policy, u, "reader")]
    if not c.service and c.user_id in operators():
        people = []
    ok, failed = await pa.matching(people, conds)
    return replace(policy, by_authority=frozenset(ok), authority_unknown=failed)


async def judge(policy: Policy, c: cl.Caller, action: str = "read") -> Decision:
    """지금 요청의 판정. 막는 모드에서는 확인된 신원만 받는다."""
    if mode() == "enforce" and not c.verified:
        return Decision(False, ["identity_not_verified"])
    policy = await with_authority(policy, c)
    d = evaluate(policy, c, action, operators())
    if not d.allowed and policy.authority_unknown:
        d.reasons.append(AUTHORITY_UNKNOWN)
    return d


# ── 등록 상태 읽기 ───────────────────────────────────────────────────────────

_cache: Dict[str, Tuple[float, Optional[Policy]]] = {}


def invalidate(kb_id: str) -> None:
    _cache.pop(kb_id, None)


async def load_policy(kb_id: str) -> Optional[Policy]:
    """KB 가 없으면 None."""
    hit = _cache.get(kb_id)
    if hit and time.monotonic() - hit[0] < CACHE_SEC:
        return hit[1]
    from app.models.kb_access import KbAccessSettings, KbGrant
    from app.models.knowledge_base import KnowledgeBase
    policy = None
    if await KnowledgeBase.get(kb_id):
        s = await KbAccessSettings.get(kb_id)
        rows = await KbGrant.find({"kb_id": kb_id, "status": "active"}).to_list()
        policy = build_policy(rows, s, require_verified=mode() == "enforce")
    if len(_cache) > 2000:
        _cache.clear()
    _cache[kb_id] = (time.monotonic(), policy)
    return policy


def build_policy(rows, settings, require_verified: bool, now: Optional[datetime] = None) -> Policy:
    now = now or datetime.utcnow()
    grants = {(g.subject_type, g.subject_id): g.role for g in rows
              if g.status == "active" and (g.verified or not require_verified)
              and (g.expires_at is None or g.expires_at > now)}
    return Policy(grants=grants, discoverable=settings.discoverable if settings else True,
                  allow_unattended=bool(settings and settings.allow_unattended
                                        and (settings.unattended_verified or not require_verified)))


# ── 요청 확인 ────────────────────────────────────────────────────────────────

def request_info(kb_id: str) -> Dict[str, str]:
    return {"how": "접근 신청 화면에서 이유를 적어 신청하면 KB 담당자가 승인합니다.", "url": f"/ragaas/request-access/{kb_id}"}


def not_found() -> HTTPException:
    return HTTPException(status_code=404, detail={"code": "kb_not_found", "message": "KB 를 찾을 수 없습니다."})


def forbidden(kb_id: str, reasons: List[str]) -> HTTPException:
    return HTTPException(status_code=403, detail={"code": "kb_forbidden", "message": "이 KB 를 볼 권한이 없습니다.",
                                                  "reasons": reasons, "request": request_info(kb_id)})


def _only_unknown(reasons: List[str]) -> bool:
    """셸에 물어봤다면 허용됐을 수도 있는 거부인가 — 다른 이유가 있으면 다시 시도해도 같다."""
    return AUTHORITY_UNKNOWN in reasons and set(reasons) <= {AUTHORITY_UNKNOWN, "user_not_registered",
                                                             "audience_not_registered"}


_tasks: set = set()


async def require_kb(kb_id: str, action: str = "read", strict: bool = False) -> None:
    """REST·MCP·화면용 API 가 모두 지나는 확인. report 모드에서는 요청을 늦추거나 막지 않는다.
    strict: 모드와 관계없이 막는다."""
    m = "enforce" if strict else mode()
    if m == "off":
        return
    c = cl.current()
    if m == "report":
        t = asyncio.create_task(_report(kb_id, c, action))
        _tasks.add(t)
        t.add_done_callback(_tasks.discard)
        return
    policy = await load_policy(kb_id)
    if policy is None:
        raise not_found()
    d = await judge(policy, c, action)
    if d.allowed:
        return
    await _record_quietly(kb_id, c, action, d.reasons, True)
    can_see = policy.discoverable or (action != "read" and (await judge(policy, c, "read")).allowed)
    if can_see and _only_unknown(d.reasons):
        raise HTTPException(status_code=503, detail={"code": AUTHORITY_UNKNOWN,
                                                     "message": "권한을 확인하지 못했습니다. 잠시 뒤 다시 시도해 주세요."})
    raise forbidden(kb_id, d.reasons) if can_see else not_found()


async def can_read(kb_id: str, c: cl.Caller) -> bool:
    """실시간 알림용: 지금 이 사람이 받아도 되는가. 막는 모드가 아니면 항상 True."""
    if mode() != "enforce":
        return True
    policy = await load_policy(kb_id)
    return policy is not None and (await judge(policy, c, "read")).allowed


async def _report(kb_id: str, c: cl.Caller, action: str) -> None:
    try:
        policy = await load_policy(kb_id)
        if policy is None:
            return
        d = await judge(policy, c, action)
        if not d.allowed:
            await _record(kb_id, c, action, d.reasons, False)
    except Exception as e:      # 기록 실패가 요청에 영향을 주지 않는다
        logger.warning(f"[KbAccess] 기록 실패: {e}")


async def _record_quietly(*a) -> None:
    try:
        await _record(*a)
    except Exception as e:
        logger.warning(f"[KbAccess] 기록 실패: {e}")


async def _record(kb_id: str, c: cl.Caller, action: str, reasons: List[str], enforced: bool) -> None:
    from app.models.kb_access import KbAccessDenial
    user, agent, app = c.user_id[:200], c.agent_id[:200], c.app_id[:200]
    key = "\x1f".join([kb_id, user, agent, app, c.run_mode, action, str(c.verified), str(enforced)])
    _id = hashlib.sha256(key.encode()).hexdigest()[:32]
    col = KbAccessDenial.get_motor_collection()
    now = datetime.utcnow()
    upd = {"$set": {"reasons": reasons, "last_at": now}, "$inc": {"hits": 1}}
    r = await col.update_one({"_id": _id}, upd)
    if r.matched_count or await col.count_documents({"kb_id": kb_id}, limit=MAX_DENIAL_ROWS) >= MAX_DENIAL_ROWS:
        return
    await col.update_one({"_id": _id}, {**upd, "$setOnInsert": {
        "kb_id": kb_id, "user_id": user, "agent_id": agent, "app_id": app, "run_mode": c.run_mode, "action": action,
        "verified": c.verified, "enforced": enforced, "first_at": now}}, upsert=True)


async def describe(kb_id: str) -> Dict[str, Any]:
    """check_access: 내용 없이 볼 수 있는지와 신청 방법만."""
    policy = await load_policy(kb_id)
    if policy is None:
        raise not_found()
    d = await judge(policy, cl.current(), "read")
    if mode() != "enforce":
        return {"kb_id": kb_id, "enforced": False, "allowed": None, "would_allow": d.allowed, "reasons": d.reasons,
                "message": "KB 접근 등록제가 아직 적용되지 않았습니다. would_allow 는 적용되면 나올 판정입니다.",
                "request": None if d.allowed else request_info(kb_id)}
    if not d.allowed and not policy.discoverable:
        raise not_found()
    return {"kb_id": kb_id, "enforced": True, "allowed": d.allowed, "would_allow": d.allowed, "reasons": d.reasons,
            "message": "볼 수 있습니다." if d.allowed else "이 KB 를 볼 권한이 없습니다.",
            "request": None if d.allowed else request_info(kb_id)}


async def visibility(kb_id: str) -> Tuple[bool, Optional[bool]]:
    """카탈로그용: (보이는가, allowed)."""
    if mode() != "enforce":
        return True, None
    policy = await load_policy(kb_id)
    if policy is None:
        return False, False
    ok = (await judge(policy, cl.current(), "read")).allowed
    return ok or policy.discoverable, ok


# ── 등록 관리 ────────────────────────────────────────────────────────────────

async def log_event(kb_id: str, action: str, detail: str = "") -> None:
    from app.models.kb_access import KbAccessEvent
    c = cl.current()
    await KbAccessEvent(kb_id=kb_id, action=action, actor=c.user_id, verified=c.verified, detail=detail[:500]).insert()


async def add_creator(kb_id: str) -> None:
    """KB 를 만든 사람을 owner 로. 신원이 확인되지 않았으면 등록하지 않는다."""
    from app.models.kb_access import KbGrant
    c = cl.current()
    if not (c.verified and c.user_id and not c.agent_id):
        return
    await KbGrant(kb_id=kb_id, subject_type="user", subject_id=c.user_id, role="owner", status="active",
                  reason="KB 를 만듦", requested_by=c.user_id, decided_by=c.user_id, verified=True).insert()
    await log_event(kb_id, "grant.add", f"user:{c.user_id} owner (KB 를 만듦)")
    invalidate(kb_id)


async def forget_kb(kb_id: str) -> None:
    """KB 를 지울 때 등록·설정·막힘 기록을 지운다. 변경 기록은 남긴다."""
    from app.models.kb_access import KbAccessDenial, KbAccessSettings, KbGrant
    await KbGrant.find({"kb_id": kb_id}).delete()
    await KbAccessSettings.find({"_id": kb_id}).delete()
    await KbAccessDenial.find({"kb_id": kb_id}).delete()
    await log_event(kb_id, "kb.delete")
    invalidate(kb_id)
