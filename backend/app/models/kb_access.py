"""KB 접근 등록제 (docs/design/agent/design-kb-access.md). KB 문서와 분리 — KB 문서는 통째로 다시 저장되는 곳이 많다."""
import uuid
from datetime import datetime, timedelta
from typing import List, Optional

from beanie import Document
from pydantic import Field
from pymongo import ASCENDING, DESCENDING, IndexModel


class KbGrant(Document):
    """주체 하나의 등록 또는 신청. (kb, 종류, ID) 마다 하나."""
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    kb_id: str
    subject_type: str               # user | group | authority | agent | app
    subject_id: str                 # group 의 "everyone" = 신원이 확인된 모든 사용자, authority 는 "앱:코드>=레벨"
    role: str = "reader"            # reader | editor | owner (agent·app 은 reader 만)
    status: str = "requested"       # requested | active | rejected | revoked
    reason: str = ""
    requested_by: str = ""
    decided_by: str = ""
    # 처리한 사람의 신원이 확인된 상태였는가. False 인 등록은 enforce 에서 효력이 없다 (다시 확인 필요)
    verified: bool = False
    expires_at: Optional[datetime] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)

    class Settings:
        name = "kb_grants"
        indexes = [IndexModel([("kb_id", ASCENDING), ("subject_type", ASCENDING), ("subject_id", ASCENDING)], unique=True),
                   IndexModel([("subject_type", ASCENDING), ("subject_id", ASCENDING)])]


class KbAccessSettings(Document):
    id: str                         # kb_id
    discoverable: bool = True       # 권한 없는 사람의 카탈로그에도 보임
    allow_unattended: bool = False  # 사람 없이 도는 실행 허용
    unattended_verified: bool = False   # 켠 사람의 신원이 확인됐는가. False 면 enforce 에서 효력이 없다

    class Settings:
        name = "kb_access_settings"


class KbAccessEvent(Document):
    """등록·신청·설정이 바뀐 기록 (지우지 않는다)."""
    kb_id: str
    action: str
    actor: str
    verified: bool
    detail: str = ""
    at: datetime = Field(default_factory=datetime.utcnow)

    class Settings:
        name = "kb_access_events"
        indexes = [IndexModel([("kb_id", ASCENDING), ("at", DESCENDING)])]


class KbAccessDenial(Document):
    """막힌(report 모드에서는 '막혔을') 요청을 주체별로 묶어 센 것."""
    id: str
    kb_id: str
    user_id: str = ""
    agent_id: str = ""
    app_id: str = ""
    run_mode: str = ""
    action: str = ""
    reasons: List[str] = Field(default_factory=list)
    verified: bool = False
    enforced: bool = False
    hits: int = 0
    first_at: datetime = Field(default_factory=datetime.utcnow)
    last_at: datetime = Field(default_factory=datetime.utcnow)

    class Settings:
        name = "kb_access_denials"
        indexes = [IndexModel([("kb_id", ASCENDING), ("last_at", DESCENDING)]),
                   IndexModel([("last_at", ASCENDING)], expireAfterSeconds=int(timedelta(days=30).total_seconds()))]
