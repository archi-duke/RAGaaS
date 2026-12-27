# 신원 확인

2026-12-26. KB 접근 등록제(`design-kb-access.md`)가 믿을 수 있는 신원을 만드는 방법. 모두 환경 변수로 켜고, 켜기 전에는 동작이 바뀌지 않는다.

## 1. 부르는 쪽

| 부르는 쪽 | 확인 방법 |
|---|---|
| 화면 | SSO 토큰 (`USE_SSO=true`). 확인 결과는 30초 기억한다 |
| agentd·앱 | 호출자마다 다른 `X-Service-Token`. 토큰의 주인이 앱 ID 가 된다 |
| RAGaaS 내부 (backend ↔ 문서 처리) | 공유 `SERVICE_TOKEN` |

- 토큰의 주인이 할 수 있는 말만 믿는다. `X-Agent-Id` 는 `AGENT_GATEWAYS`(기본 `agentd`)의 토큰일 때만 읽고, 다른 앱이 보내면 무시한다. 기록과 호출 상한에만 쓰고 KB 판정에는 쓰지 않는다.
- SSO 서버가 응답하지 않으면 401 이 아니라 503 `identity_unavailable` 이다. 401 이면 화면이 로그인으로 계속 되돌아간다.
- `KB_ACCESS_MODE=enforce` 에서는 개발용 폴백(`X-User-Id`, `DEV_USER`)을 받지 않는다.
- 로그인 토큰이 든 SSO 확인 주소는 로그에 남기지 않는다.

## 2. 환경 변수

| 이름 | 뜻 |
|---|---|
| `USE_SSO`, `SSO_INTROSPECT_URL` | 화면 사용자의 SSO 확인 |
| `SERVICE_TOKEN` | 내부 공유 토큰. backend 와 문서 처리 서비스가 같은 값 |
| `SERVICE_TOKENS` | `이름:sha256` 을 쉼표로. 토큰 원문이 아니라 해시만 둔다 |
| `AGENT_GATEWAYS` | Agent 를 대신해 부를 수 있는 이름 (기본 `agentd`) |
| `RAGAAS_ADMINS` | 운영자 사용자 ID |
| `SERVICE_RATE_PER_MIN` | 서비스별(Agent 는 Agent 별) 분당 호출 상한. 0 이면 없음. 넘으면 429 `rate_limited` |

토큰 만들기: `openssl rand -hex 32` 로 만들어 호출자에게 안전하게 전하고, RAGaaS 에는 `printf %s "$TOKEN" | shasum -a 256` 의 값만 넣는다. 이름마다 토큰은 하나라 바꿀 때는 양쪽을 함께 바꾼다.

## 3. 신원 확인을 켠 뒤 달라지는 것

| 대상 | 누가 |
|---|---|
| 모델 제공자·키, 공용 프롬프트·추출 규칙 저장 | 운영자 (`operator_only`) |
| KB 만들기 | 로그인한 사용자 (`person_only`) |
| 문서 처리 완료 알림 | 내부 서비스 (`internal_only`) |
| 문서 처리 서비스 직접 호출 | 내부 서비스 토큰만. 화면은 backend 의 `/{kb_id}/ingest/...` 중계를 쓴다 (KB 확인을 지나게) |
| 실시간 알림 (WebSocket) | 연결 뒤 첫 메시지 `{"type": "auth", "token": "…"}`. 실패 4401, 권한 없음 4403. 보낼 때마다 권한을 다시 본다 |

KB 에 속하지 않는 쓰기 API 를 새로 만들면 시험이 실패한다. 누가 쓸 수 있는지 정하고 표에 넣는다.

## 4. 켜는 순서

1. `SERVICE_TOKEN` 을 backend 와 문서 처리 서비스에 함께 넣는다.
2. `SERVICE_TOKENS` 를 넣고 호출자가 토큰을 보내게 한다.
3. `RAGAAS_ADMINS` 와 SSO 주소를 정하고 `USE_SSO=true`. 이때부터 화면과 토큰 없는 호출은 로그인이 필요하다. KB 접근은 아직 기록만 한다.
4. 등록을 다시 확인하고 `KB_ACCESS_MODE=enforce` (backend 와 문서 처리 서비스 모두).

되돌리기는 바꾼 환경 변수를 되돌리고 컨테이너를 다시 만드는 것이다. 데이터는 바뀌지 않는다.
