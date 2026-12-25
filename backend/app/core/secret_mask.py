"""프로바이더 비밀값을 API 응답에서 가리고, 가린 값이 되돌아오면 저장된 값으로 푼다.

extra_headers 에는 x-dep-ticket 같은 인증값이 들어간다. 헤더 이름만 보고 비밀인지 가려내기 어려우므로
비밀이 아닌 것이 분명한 헤더만 그대로 보여 주고 나머지는 모두 가린다.
"""
from typing import Dict, Optional
from urllib.parse import urlsplit

MASK = "********"
_PUBLIC_HEADERS = {"accept", "content-type"}
_DEFAULT_PORTS = {"http": 80, "https": 443}


def mask_headers(headers: Optional[Dict[str, str]]) -> Dict[str, str]:
    return {k: (v if k.lower() in _PUBLIC_HEADERS or not v else MASK) for k, v in (headers or {}).items()}


def has_masked(headers: Optional[Dict[str, str]]) -> bool:
    return any(v == MASK for v in (headers or {}).values())


def unmask_headers(incoming: Optional[Dict[str, str]], stored: Optional[Dict[str, str]]) -> Dict[str, str]:
    """가린 값은 같은 이름(대소문자 무시)의 저장된 값으로 바꾼다. 저장된 값이 없으면 ValueError."""
    saved = {k.lower(): v for k, v in (stored or {}).items()}
    out: Dict[str, str] = {}
    for k, v in (incoming or {}).items():
        if v == MASK:
            if k.lower() not in saved:
                raise ValueError(k)
            v = saved[k.lower()]
        out[k] = v
    return out


def same_origin(a: str, b: str) -> bool:
    """scheme·host·port 가 같은가 — 저장된 비밀값을 그대로 써도 되는 서버인지 판단."""
    def origin(url: str):
        u = urlsplit((url or "").strip())
        scheme = u.scheme.lower()
        return scheme, (u.hostname or "").lower(), u.port or _DEFAULT_PORTS.get(scheme)
    try:
        return origin(a) == origin(b)
    except ValueError:      # 포트가 숫자가 아닌 주소 등
        return False
