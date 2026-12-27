# 앱용 검색 API

2026-12-25. 앱은 REST, Agent 는 MCP 로 RAGaaS 를 조회한다. 화면용 API(`/api/v2/knowledge-bases/...`)는 조정 값이 많고 자주 바뀌므로 앱 계약과 나눈다.

## 1. 계약 (`/api/v2/search`, 게이트웨이 `/ragaas/api/v2/search`)

| 메서드 | 경로 | 하는 일 |
|---|---|---|
| GET | `/knowledge-bases` | KB 카탈로그: `kb_id, name, description, allowed, searchable, graph_queryable` |
| GET | `/knowledge-bases/{kb_id}/access` | 볼 수 있는지와 신청 방법 (내용 없음) |
| GET | `/knowledge-bases/{kb_id}/documents` | 문서 이름 목록: `doc_id, document, status, updated_at` (필터에 쓸 이름) |
| POST | `/knowledge-bases/{kb_id}` | 검색 |
| GET | `/knowledge-bases/{kb_id}/chunks/{chunk_id}` | 근거 원문 (최대 8,000자) |

검색 요청:

```json
{"query": "배포 순서", "top_k": 8, "filters": {"documents": ["docs__deploy.md"]}, "answer": false}
```

- `top_k` 는 1~20 의 상한이다. KB 파이프라인이 주는 수보다 많아지지 않는다.
- 모르는 필드나 필터는 422. 조용히 무시하면 의도보다 넓게 검색된다.

검색 응답:

```json
{"request_id": "…", "status": "ok", "chunks": [{"chunk_id": "…", "doc_id": "…", "document": "docs__deploy.md",
  "score": 0.71, "text": "…", "truncated": false}], "answer": null, "unmatched_documents": [], "skipped": [], "errors": []}
```

- `status`: `ok`(0건도 포함) · `partial`(일부 단계 실패) · `disabled`(KB 에 검색 필터가 없어 검색하지 않음). 근거 없이 실패하면 503. 모델 제공자의 실패(잔액 부족, 한도 초과, 인증 거부, 연결 실패)도 실패로 본다. 모델 없이 대체 방식으로 찾은 결과는 `partial` 이다.
- 원문 조회는 상태 필드가 없으므로 검색 필터가 없는 KB 면 409 `search_disabled` 다. 검색은 200 에 `status: disabled` 로 알린다.
- `score` 는 같은 응답 안의 순서용이다. KB 마다 파이프라인이 달라 서로 비교할 수 없다.

## 2. 문서 필터

- 문서 이름이 정확히 같은 것만. 없는 이름은 `unmatched_documents` 로 알리고, 맞는 문서가 하나도 없으면 0건이다 (전체 검색으로 넓히지 않는다).
- 벡터·키워드 검색은 Milvus 조건으로 좁힌다. 그래프와 에이전틱은 문서 단위로 좁힐 수 없어 다른 문서의 내용이 섞이므로 건너뛰고 `skipped` 에 적는다. 남는 검색이 없으면 벡터 검색을 쓴다.
- 태그는 문서에 필드가 없어 넣지 않았다.

## 3. MCP

`list_kbs`·`search`·`check_access` 는 같은 서비스 함수(`app/services/app_search.py`)를 부른다. `search` 에 `documents` 가 생겼고, 청크에 문서 이름이 함께 나온다.

## 4. 오류

모양은 모두 `{"detail": {"code": "...", "message": "..."}}` 이다. 문구는 바뀔 수 있으니 `code` 로 구분한다. 요청 형식 오류(422)만 FastAPI 기본 모양(`detail` 이 목록)이다.

| HTTP | code | 언제 |
|---|---|---|
| 401 | `unauthenticated` | 신원을 확인하지 못함 |
| 429 | `rate_limited` | 호출 상한을 넘음. `Retry-After` 뒤 다시 시도 |
| 503 | `identity_unavailable` | 로그인 확인 서버가 응답하지 않음 |
| 503 | `authority_unavailable` | 셸 플랫폼에서 사용자 권한을 확인하지 못함. 잠시 뒤 다시 시도 |
| 403 | `kb_forbidden` | KB 는 보이지만 볼 권한이 없음 (5단계부터) |
| 404 | `kb_not_found` | KB 가 없음. **숨긴 KB 에 권한이 없을 때도 똑같이 404** — 있다는 사실을 알리지 않는다 |
| 404 | `chunk_not_found` | 그 KB 에 청크가 없음. 다른 KB 의 `chunk_id` 도 여기에 해당 |
| 409 | `search_disabled` | 원문 조회: KB 에 검색 필터가 없음 |
| 503 | `search_failed` | 근거 없이 검색이 실패함 (`errors`, `request_id` 포함) |

거부 응답에는 신청 방법이 들어간다:

```json
{"detail": {"code": "kb_forbidden", "message": "이 KB 를 볼 권한이 없습니다.",
            "reasons": ["user_not_registered"],
            "request": {"how": "접근 신청 화면에서 …", "url": "/ragaas/request-access/{kb_id}"}}}
```

`request.url` 은 게이트웨이 기준 경로다. `access` 응답도 `allowed: false` 일 때 같은 `request` 를 준다. MCP 도구는 같은 값을 `{"status": "error", "code": "kb_forbidden", …}` 로 준다.

## 5. 접근 권한과 KB 공개

판정과 등록은 `design-kb-access.md`. REST 와 MCP 가 같은 판정을 지난다.

- 적용 전에는 `access` 가 `enforced: false, allowed: null` 이고 카탈로그도 `allowed: null` 이다. **`null` 은 허용이 아니라 "아직 판정하지 않음"** 이다. 이때 `would_allow` 와 `reasons` 는 적용되면 나올 판정과 이유다.
- "목록에 보임" 을 끈 KB 는 권한 없는 사람의 카탈로그에서 빠지고 모든 경로가 404 가 된다.

## 6. 신원 헤더

| 헤더 | 뜻 |
|---|---|
| `X-Service-Token` | 호출하는 서비스. 호출자마다 다른 값 |
| `X-User-Id` | 원래 사용자. 다른 Agent 에 넘겨도 그대로 |
| `X-Agent-Id` | 대신 부르는 Agent (agentd 만 붙임). 기록용이며 없어도 된다 |
| `X-Run-Mode` | `interactive`(대화) · `delegated`(사람이 시작한 평가 등) · `unattended`. 없거나 모르는 값이면 `unattended` |
| `X-Audience` | 결과를 받는 사람들 (무인 실행·여럿이 보는 곳) |

- 뒤의 네 헤더는 `X-Service-Token` 이 맞을 때만 믿는다. `X-Agent-Id` 는 Agent 를 대신할 수 있게 정한 호출자의 것만 읽는다 (`design-verified-identity.md`).
- 그 전에는 이 헤더들을 권한 판단의 근거로 삼지 않는다. 서비스 토큰을 받기 전에는 `X-Service-Token` 을 보내지 않는다 (맞지 않는 토큰은 401).

## 7. 비용과 호출 상한

- 검색도 질문 임베딩에 모델을 쓴다. 그래프·재정렬·에이전틱이 있는 KB 는 `answer: false` 여도 LLM 을 쓸 수 있다.
- `answer: true` 는 답변 생성 LLM 을 더 쓴다. 비용은 그 KB 에 설정된 모델 제공자의 키, 곧 RAGaaS 운영 쪽에서 나간다. 답변을 직접 쓰는 앱과 Agent 는 `false` 를 쓴다.
- 호출자별 분당 상한을 둘 수 있다. 넘으면 429 를 준다. 앱은 처음부터 429 를 다룰 수 있게 만든다.

## 8. 호환 규칙

- 응답에는 필드를 더하기만 한다. 앱은 모르는 응답 필드와 `code` 를 무시할 수 있어야 한다.
- 요청에 모르는 필드가 있으면 422 다.
- 필드를 없애거나 뜻을 바꿔야 하면 새 버전 경로를 만든다.
