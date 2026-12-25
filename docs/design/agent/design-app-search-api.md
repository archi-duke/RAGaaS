# 앱용 검색 API

2026-12-25. 앱은 REST, Agent 는 MCP 로 RAGaaS 를 조회한다. 화면용 API(`/api/v2/knowledge-bases/...`)는 조정 값이 많고 자주 바뀌므로 앱 계약과 나눈다.

## 1. 계약 (`/api/v2/search`, 게이트웨이 `/ragaas/api/v2/search`)

| 메서드 | 경로 | 하는 일 |
|---|---|---|
| GET | `/knowledge-bases` | KB 카탈로그: `kb_id, name, description, searchable, graph_queryable` |
| GET | `/knowledge-bases/{kb_id}/access` | 볼 수 있는지와 신청 방법 (내용 없음) |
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

- `status`: `ok`(0건도 포함) · `partial`(일부 단계 실패) · `disabled`(KB 에 검색 필터가 없어 검색하지 않음). 근거 없이 실패하면 503.
- `score` 는 같은 응답 안의 순서용이다. KB 마다 파이프라인이 달라 서로 비교할 수 없다.

## 2. 문서 필터

- 문서 이름이 정확히 같은 것만. 없는 이름은 `unmatched_documents` 로 알리고, 맞는 문서가 하나도 없으면 0건이다 (전체 검색으로 넓히지 않는다).
- 벡터·키워드 검색은 Milvus 조건으로 좁힌다. 그래프와 에이전틱은 문서 단위로 좁힐 수 없어 다른 문서의 내용이 섞이므로 건너뛰고 `skipped` 에 적는다. 남는 검색이 없으면 벡터 검색을 쓴다.
- 태그는 문서에 필드가 없어 넣지 않았다.

## 3. MCP

`list_kbs`·`search`·`check_access` 는 같은 서비스 함수(`app/services/app_search.py`)를 부른다. `search` 에 `documents` 가 생겼고, 청크에 문서 이름이 함께 나온다.

## 4. 접근 권한

KB 등록제는 다음 단계에서 `app_search.py` 에 넣는다. 그 전까지 `access` 는 `enforced: false, allowed: null` 을 돌려준다.
