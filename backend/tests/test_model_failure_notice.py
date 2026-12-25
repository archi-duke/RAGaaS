"""모델 호출 실패가 '결과 없음' 으로 보이지 않게: 분류, 요청 기록, 재시도 여부."""
import asyncio

import httpx
import openai
import pytest

from app.core import infra, llm
from app.services.embedding import EmbeddingService

CFG = {"api_key": "k", "model": "m", "base_url": "http://model.internal/v1"}
MSG = [{"role": "user", "content": "q"}]
NO_BALANCE = '{"error":{"code":"1113","message":"Insufficient balance or no resource package."}}'
OK = '{"choices":[{"message":{"content":"답"}}]}'


@pytest.fixture
def server(monkeypatch):
    """replies 를 차례로 돌려준다 (마지막 것은 반복). 예외면 던진다."""
    class S:
        replies, calls = [], 0

        def handle(self, request):
            r = self.replies[min(self.calls, len(self.replies) - 1)]
            self.calls += 1
            if isinstance(r, Exception):
                raise r
            return httpx.Response(r[0], text=r[1])
    s = S()
    ac, c = httpx.AsyncClient, httpx.Client
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: ac(transport=httpx.MockTransport(s.handle)))
    monkeypatch.setattr(httpx, "Client", lambda **k: c(transport=httpx.MockTransport(s.handle)))
    monkeypatch.setattr(llm, "_retry_wait", lambda *a: 0)
    infra.begin()
    return s


async def _stream():
    return "".join([p async for p in llm.achat_stream(CFG, MSG)])


CALLS = {"achat": lambda: asyncio.run(_swallow(llm.achat(CFG, MSG))),
         "stream": lambda: asyncio.run(_swallow(_stream())),
         "chat": lambda: _sync()}


async def _swallow(coro):
    """검색 단계처럼 예외를 삼키고, 그 요청의 기록을 돌려준다."""
    infra.begin()
    try:
        await coro
    except llm.LLMError:
        pass
    return infra.errors()


def _sync():
    infra.begin()
    try:
        llm.chat(CFG, MSG)
    except llm.LLMError:
        pass
    return infra.errors()


@pytest.mark.parametrize("how", CALLS)
@pytest.mark.parametrize("reply,kind,calls", [
    ((429, NO_BALANCE), "quota", 1),                       # 기다려도 풀리지 않는다 — 한 번만
    ((429, '{"error":{"code":"insufficient_quota"}}'), "quota", 1),
    ((402, ""), "quota", 1),
    ((429, "Rate limit reached for requests"), "rate", llm.LLM_RATE_RETRIES + 1),
    ((401, "bad key"), "auth", 1),
    ((500, "oops"), "server", 1),
    ((404, "no such model"), "rejected", 1),
    (httpx.ConnectError("x"), "connect", 1),
    (httpx.ReadTimeout("x"), "timeout", 1),
])
def test_swallowed_failure_is_still_reported(server, how, reply, kind, calls):
    server.replies = [reply]
    errs = CALLS[how]()
    assert [(e["service"], e["kind"]) for e in errs] == [("llm", kind)]
    assert "model.internal" not in errs[0]["message"] and "모델 호출 실패" in errs[0]["message"]
    assert server.calls == calls


@pytest.mark.parametrize("how", ["achat", "chat"])
def test_recovered_rate_limit_is_not_a_failure(server, how):
    server.replies = [(429, "Rate limit reached"), (200, OK)]
    assert CALLS[how]() == [] and server.calls == 2


@pytest.mark.parametrize("fmt", ["openai", "minimal"])
def test_embedding_failure_is_reported(fmt):
    svc = EmbeddingService(api_key="k", base_url="http://model.internal/v1", embedding_request_format=fmt)
    req = httpx.Request("POST", "http://model.internal/v1")
    resp = httpx.Response(429, text='{"error":{"code":"insufficient_quota"}}', request=req)
    exc = openai.RateLimitError("x", response=resp, body=None) if fmt == "openai" else \
        httpx.HTTPStatusError("x", request=req, response=resp)

    async def fail(_):
        raise exc
    svc._embed = fail
    infra.begin()
    with pytest.raises(type(exc)):
        asyncio.run(svc.get_embeddings(["a"]))
    assert [(e["service"], e["kind"]) for e in infra.errors()] == [("embedding", "quota")]
