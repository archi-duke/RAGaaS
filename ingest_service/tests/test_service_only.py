"""신원 확인을 켜면 문서 처리 서비스는 backend 의 서비스 토큰만 받는다."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.platform_auth import platform_auth_middleware

app = FastAPI()
app.middleware("http")(platform_auth_middleware)
app.get("/api/v2/jobs")(lambda: 1)
app.get("/health")(lambda: 1)
client = TestClient(app)


@pytest.mark.parametrize("env,want", [({}, 200), ({"KB_ACCESS_MODE": "report"}, 200), ({"USE_SSO": "true"}, 401), ({"KB_ACCESS_MODE": "enforce"}, 401)])
def test_direct_calls(monkeypatch, env, want):
    for k in ("USE_SSO", "KB_ACCESS_MODE"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SERVICE_TOKEN", "t")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert client.get("/api/v2/jobs", headers={"Authorization": "Bearer x"}).status_code == want
    assert client.get("/api/v2/jobs", headers={"X-Service-Token": "t"}).status_code == 200
    assert client.get("/api/v2/jobs", headers={"X-Service-Token": "no"}).status_code == 401
    assert client.get("/health").status_code == 200
