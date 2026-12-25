"""KB 접근 등록제 API 와 라우터 공통 확인 (docs/design/agent/design-kb-access.md)."""
from datetime import datetime, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.core import caller as cl
from app.core.platform_auth import identity_required
from app.services import kb_access as ka
from app.services import platform_authority as pa

router = APIRouter()

# 규칙은 라우트 템플릿의 끝으로 맞춘다 (FastAPI 버전에 따라 접두사가 빠져 있다)
# POST 이지만 읽기인 경로
READ_POSTS = ("/{kb_id}/retrieve", "/{kb_id}/chat", "/{kb_id}/chat/stream", "/{kb_id}/agent/values",
              "/{kb_id}/agent/entities", "/{kb_id}/agent/entity", "/{kb_id}/agent/chunks", "/{kb_id}/agent/plan",
              "/knowledge-bases/{kb_id}")
MANAGE = (("DELETE", "/{kb_id}"), ("POST", "/{kb_id}/agent/sparql"))
# 등록이 없어도 부를 수 있는 것: 볼 수 있는지 확인, 신청 (각자 숨긴 KB 는 404)
OPEN = (("GET", "/{kb_id}/access"), ("GET", "/{kb_id}/access/me"), ("POST", "/{kb_id}/access/requests"))


def action_for(method: str, template: str) -> Optional[str]:
    """라우트 → read | write | manage. None 이면 확인하지 않음."""
    def hit(rules):
        return any(method == m and template.endswith(t) for m, t in rules)
    if hit(OPEN):
        return None
    if "/{kb_id}/access" in template or hit(MANAGE):
        return "manage"
    if method in ("GET", "HEAD") or (method == "POST" and template.endswith(READ_POSTS)):
        return "read"
    return "write"


async def kb_guard(request: Request) -> None:
    """KB 라우터에 거는 의존성. kb_id 는 경로나 쿼리에 있다 (MCP 는 도구 안에서 확인)."""
    kb_id = request.path_params.get("kb_id") or request.query_params.get("kb_id")
    if not kb_id:
        return
    path = request.scope["route"].path.rstrip("/")
    action = action_for(request.method, path)
    if action:
        # 등록·승인은 신원 확인을 켜면 기록만 하는 모드에서도 막는다 — 이때 만든 등록이 막는 모드에서 그대로 쓰인다
        strict = action == "manage" and "/{kb_id}/access" in path and identity_required()
        await ka.require_kb(kb_id, action, strict)


# ── API ──────────────────────────────────────────────────────────────────────

class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GrantBody(_Body):
    subject_type: Literal["user", "group", "authority", "agent", "app"]
    subject_id: str = Field(min_length=1, max_length=200)
    role: Literal["reader", "editor", "owner"] = "reader"
    reason: str = Field("", max_length=500)
    expires_at: Optional[datetime] = None


class RequestBody(_Body):
    reason: str = Field(min_length=1, max_length=500)
    role: Literal["reader", "editor"] = "reader"


class DecisionBody(_Body):
    approve: bool


class SettingsBody(_Body):
    discoverable: Optional[bool] = None
    allow_unattended: Optional[bool] = None


def _utc(d: Optional[datetime]) -> Optional[datetime]:
    return d.astimezone(timezone.utc).replace(tzinfo=None) if d and d.tzinfo else d


def _iso(d: Optional[datetime]) -> Optional[str]:
    return d.replace(tzinfo=None).isoformat(timespec="seconds") + "Z" if d else None


def _grant(g) -> dict:
    return {"id": g.id, "subject_type": g.subject_type, "subject_id": g.subject_id, "role": g.role, "status": g.status,
            "reason": g.reason, "requested_by": g.requested_by, "decided_by": g.decided_by, "verified": g.verified,
            "expires_at": _iso(g.expires_at), "updated_at": _iso(g.updated_at)}


def _settings(s) -> dict:
    return {"discoverable": s.discoverable, "allow_unattended": s.allow_unattended,
            "unattended_verified": s.unattended_verified}


def _clean_subject(kind: str, sid: str, role: str) -> str:
    sid = sid.strip()
    if not sid:
        raise HTTPException(422, "등록할 ID 를 적어 주세요.")
    if kind == "group" and sid != ka.EVERYONE:
        raise HTTPException(422, "그룹은 everyone(모든 사용자)만 등록할 수 있습니다. 일부 사람은 권한 조건으로 등록해 주세요.")
    if kind == "authority":
        cond = pa.parse(sid)
        if cond is None:
            raise HTTPException(422, "권한 조건은 '앱:코드>=레벨' 형식으로 적어 주세요. 예: agent_plt:AGENT>=15")
        if not pa.configured():
            raise HTTPException(422, "셸 플랫폼의 권한 조회가 아직 연결되지 않아 권한 조건을 등록할 수 없습니다.")
        if role != "reader":
            raise HTTPException(422, "권한 조건은 읽기(reader)로만 등록할 수 있습니다.")
        return str(cond)
    if kind in ("agent", "app") and role != "reader":
        raise HTTPException(422, "Agent 와 앱은 읽기(reader)로만 등록할 수 있습니다.")
    if kind == "group" and role != "reader":
        raise HTTPException(422, "모든 사용자는 읽기(reader)로만 등록할 수 있습니다.")
    return sid


async def _exists(kb_id: str) -> ka.Policy:
    policy = await ka.load_policy(kb_id)
    if policy is None:
        raise ka.not_found()
    return policy


async def _get_grant(kb_id: str, grant_id: str):
    from app.models.kb_access import KbGrant
    g = await KbGrant.get(grant_id)
    if g is None or g.kb_id != kb_id:
        raise HTTPException(404, "등록을 찾을 수 없습니다.")
    return g


@router.get("/{kb_id}/access/grants")
async def overview(kb_id: str):
    from app.models.kb_access import KbAccessSettings, KbGrant
    await _exists(kb_id)
    s = await KbAccessSettings.get(kb_id) or KbAccessSettings(id=kb_id)
    rows = await KbGrant.find({"kb_id": kb_id}).sort("subject_type", "subject_id").to_list()
    return {"mode": ka.mode(), "authority_ready": pa.configured(), "settings": _settings(s),
            "grants": [_grant(g) for g in rows if g.status == "active"],
            "requests": [_grant(g) for g in rows if g.status == "requested"]}


@router.get("/{kb_id}/access/me")
async def me(kb_id: str):
    from app.models.kb_access import KbGrant
    d = await ka.describe(kb_id)
    c = cl.current()
    g = await KbGrant.find_one({"kb_id": kb_id, "subject_type": "user", "subject_id": c.user_id}) if c.user_id else None
    return {**d, "user_id": c.user_id, "my_status": g.status if g else None, "my_role": g.role if g else None}


@router.put("/{kb_id}/access/settings")
async def put_settings(kb_id: str, body: SettingsBody):
    from app.models.kb_access import KbAccessSettings
    await _exists(kb_id)
    s = await KbAccessSettings.get(kb_id) or KbAccessSettings(id=kb_id)
    changes = body.model_dump(exclude_none=True)
    for k, v in changes.items():
        setattr(s, k, v)
    if "allow_unattended" in changes:
        s.unattended_verified = cl.current().verified
    await s.save()
    await ka.log_event(kb_id, "settings", ", ".join(f"{k}={v}" for k, v in changes.items()))
    ka.invalidate(kb_id)
    return _settings(s)


@router.post("/{kb_id}/access/grants")
async def put_grant(kb_id: str, body: GrantBody):
    """등록하거나 바꾼다 (같은 주체면 덮어씀)."""
    from app.models.kb_access import KbGrant
    await _exists(kb_id)
    sid = _clean_subject(body.subject_type, body.subject_id, body.role)
    expires = _utc(body.expires_at)
    if expires and expires <= datetime.utcnow():
        raise HTTPException(422, "만료일이 이미 지났습니다.")
    c = cl.current()
    g = await KbGrant.find_one({"kb_id": kb_id, "subject_type": body.subject_type, "subject_id": sid}) \
        or KbGrant(kb_id=kb_id, subject_type=body.subject_type, subject_id=sid, requested_by=c.user_id)
    g.role, g.status, g.expires_at = body.role, "active", expires
    g.reason = body.reason or g.reason
    g.decided_by, g.verified, g.updated_at = c.user_id, c.verified, datetime.utcnow()
    await g.save()
    await ka.log_event(kb_id, "grant.add", f"{g.subject_type}:{sid} {g.role}")
    ka.invalidate(kb_id)
    return _grant(g)


@router.delete("/{kb_id}/access/grants/{grant_id}")
async def revoke(kb_id: str, grant_id: str):
    g = await _get_grant(kb_id, grant_id)
    c = cl.current()
    g.status, g.decided_by, g.verified, g.updated_at = "revoked", c.user_id, c.verified, datetime.utcnow()
    await g.save()
    await ka.log_event(kb_id, "grant.revoke", f"{g.subject_type}:{g.subject_id} {g.role}")
    ka.invalidate(kb_id)
    return {"ok": True}


@router.post("/{kb_id}/access/requests")
async def request_access(kb_id: str, body: RequestBody):
    """내 접근 신청. 숨긴 KB 는 볼 수 없는 사람에게 없는 KB 와 같다."""
    from app.models.kb_access import KbGrant
    visible, _ = await ka.visibility(kb_id)
    await _exists(kb_id)
    if not visible:
        raise ka.not_found()
    c = cl.current()
    if not c.user_id or c.service:
        raise HTTPException(403, "신청은 로그인한 사용자가 화면에서 직접 합니다.")
    g = await KbGrant.find_one({"kb_id": kb_id, "subject_type": "user", "subject_id": c.user_id})
    expired = bool(g and g.expires_at and g.expires_at <= datetime.utcnow())
    if g and g.status == "active" and not expired and ka.ROLES.index(g.role) >= ka.ROLES.index(body.role):
        raise HTTPException(409, "이미 등록되어 있습니다.")
    if g and g.status == "active" and not expired:
        raise HTTPException(409, "이미 읽기로 등록되어 있습니다. 역할 변경은 KB 담당자에게 요청해 주세요.")
    g = g or KbGrant(kb_id=kb_id, subject_type="user", subject_id=c.user_id)
    g.role, g.status, g.reason, g.requested_by = body.role, "requested", body.reason, c.user_id
    g.decided_by, g.verified, g.expires_at, g.updated_at = "", False, None, datetime.utcnow()
    await g.save()
    await ka.log_event(kb_id, "request", f"user:{c.user_id} {g.role}")
    ka.invalidate(kb_id)
    return _grant(g)


@router.post("/{kb_id}/access/requests/{grant_id}/decision")
async def decide(kb_id: str, grant_id: str, body: DecisionBody):
    g = await _get_grant(kb_id, grant_id)
    if g.status != "requested":
        raise HTTPException(409, "이미 처리된 신청입니다.")
    c = cl.current()
    g.status = "active" if body.approve else "rejected"
    g.decided_by, g.verified, g.updated_at = c.user_id, c.verified, datetime.utcnow()
    await g.save()
    await ka.log_event(kb_id, "request.approve" if body.approve else "request.reject", f"user:{g.subject_id} {g.role}")
    ka.invalidate(kb_id)
    return _grant(g)


@router.get("/{kb_id}/access/denials")
async def denials(kb_id: str, limit: int = 100) -> List[dict]:
    from app.models.kb_access import KbAccessDenial
    rows = await KbAccessDenial.find({"kb_id": kb_id}).sort("-last_at").limit(max(1, min(limit, 500))).to_list()
    return [{**r.model_dump(include={"user_id", "agent_id", "app_id", "run_mode", "action", "reasons", "verified",
                                     "enforced", "hits"}),
             "first_at": _iso(r.first_at), "last_at": _iso(r.last_at)} for r in rows]


@router.get("/{kb_id}/access/events")
async def events(kb_id: str, limit: int = 100) -> List[dict]:
    from app.models.kb_access import KbAccessEvent
    rows = await KbAccessEvent.find({"kb_id": kb_id}).sort("-at").limit(max(1, min(limit, 500))).to_list()
    return [{"action": r.action, "actor": r.actor, "verified": r.verified, "detail": r.detail, "at": _iso(r.at)}
            for r in rows]
