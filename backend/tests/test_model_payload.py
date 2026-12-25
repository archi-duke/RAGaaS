"""모델별 요청 형식: OpenAI 추론 모델은 max_tokens·temperature 를 거절한다."""
import pytest

from app.core import llm


@pytest.mark.parametrize("model,reasoning", [
    ("gpt-6-luna", True), ("gpt-5", True), ("gpt-5.2-pro", True), ("gpt-10", True), ("o3-mini", True),
    ("gpt-5-chat-latest", False), ("gpt-4o-mini", False), ("gpt-4.1", False), ("gpt-oss-120b", False), ("glm-5.2", False),
])
def test_payload_by_model(model, reasoning):
    p = llm._build_payload({"api_key": "k"}, [{"role": "user", "content": "q"}], model, 0, 10, None, None)
    if reasoning:
        assert p["max_completion_tokens"] == 4000 and p["reasoning_effort"] == "low"
        assert "max_tokens" not in p and "temperature" not in p
    else:
        assert (p["max_tokens"], p["temperature"]) == (10, 0) and "reasoning_effort" not in p
