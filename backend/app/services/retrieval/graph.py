import asyncio
from typing import List, Dict, Any, Optional, Tuple
from .base import RetrievalStrategy
from .graph_backends import GraphBackendFactory
from app.core.fuseki import fuseki_client
from app.core.neo4j_client import neo4j_client
from openai import AsyncOpenAI
import json
import logging
import re
import urllib.parse

from app.core import infra
from app.services.embedding import embedding_service as default_embedding_service
from app.services.retrieval.sparql_utils import escape_sparql_regex
import numpy as np

logger = logging.getLogger(__name__)

_CLASS_Q_RE = re.compile(
    r"(좋은|높은|낮은|빠른|느린|적합한|유리한|불리한|많은|적은|있는|없는|가진|갖는|하는|되는|강한|약한)\s+\S+(은|는|들은|들|이|가)?\s*\??\s*$"
    r"|(모두|목록|전부|몇\s*개|몇\s*가지|어떤\s+\S+(들|것))")



# 목록 질문(질의 계획 P) 결과 엔티티가 이 수보다 적으면 문서 검색으로 보강한다 (6.4)
SUPPLEMENT_MIN_ENTITIES = 2

def looks_class_query(query: str) -> bool:
    """유형 수준 질문(조건으로 대상을 고르는 질문)처럼 보이는가 — 질의 계획을 미리 시작할지 판단용 (틀려도 LLM 1회 낭비뿐)."""
    return bool(_CLASS_Q_RE.search((query or "").strip()))


class GraphRetrievalStrategy(RetrievalStrategy):
    def __init__(self):
        # 실제 저장 네임스페이스와 일치시킴 (sparql_generator / fuseki_connector 와 동일).
        # 과거 relation/·entity/ 로 잘못 지정돼 _expand_entities 의 rel:hasSource 제외
        # 필터가 실데이터와 매치되지 않던 문제 수정.
        self.namespace_entity = "http://rag.local/inst/"
        self.namespace_relation = "http://rag.local/rel/"

    async def search(self, kb_id: str, query: str, top_k: int, **kwargs) -> List[Dict[str, Any]]:
        use_raw_log = kwargs.get("use_raw_log", False)
        trace_logs = []

        # LLM / Embedding 동적 설정
        llm_model_config = kwargs.get("llm_model_config") or {}
        emb_service = kwargs.get("embedding_service", default_embedding_service)

        if not llm_model_config:
            raise ValueError("Graph search model is not configured.")
        from app.core.models_resolver import resolve_model_config
        resolved_llm = await resolve_model_config(llm_model_config)
        from app.core.llm import achat, has_credentials
        if not has_credentials(resolved_llm):
            raise ValueError("Graph search API key/헤더가 설정되지 않았습니다.")
        llm_cfg = resolved_llm
        llm_model_name = resolved_llm.get("model")
        
        import time
        from datetime import datetime
        
        start_time = time.time()
        start_dt = datetime.fromtimestamp(start_time).strftime('%Y/%m/%d %H:%M:%S')
        is_first_log = True

        def log(msg: str):
            nonlocal is_first_log
            current_time = time.time()
            elapsed_ms = int((current_time - start_time) * 1000)
            
            # Clean up existing prefix if present to standardize
            clean_msg = msg.lstrip()
            if clean_msg.startswith("DEBUG:"):
                clean_msg = clean_msg[6:].strip()
            
            # Simplified format per user request
            if is_first_log:
                formatted_msg = f"[Graph] Start Search ({start_dt}): {clean_msg}"
                is_first_log = False
            else:
                formatted_msg = f"[{elapsed_ms}ms] {clean_msg}"
            
            trace_logs.append(formatted_msg)

        log(f"🚀 Graph Search Start for query: {query}")
        
        # 유형 질문으로 보이면 질의 계획을 질문 분석과 **동시에** 시작한다 (차례로 부르면 LLM 2회 ≈ 6초 → 동시면 ≈ 3초)
        spec_task = None
        if kwargs.get("graph_backend", "ontology") == "ontology" and kwargs.get("llm_model_config") and looks_class_query(query):
            try:
                from app.services.retrieval.graph_backends.fuseki import FusekiBackend
                spec_task = asyncio.create_task(FusekiBackend().speculative_plan(kb_id, query, dict(kwargs)))
            except Exception:
                spec_task = None

        # 1+2. Analyze query + extract entities in a SINGLE LLM call (병합: 2 호출 → 1)
        entities, query_analysis = await self._analyze_and_extract(kb_id, query, llm_cfg=llm_cfg, llm_model=llm_model_name)
        if spec_task is not None:
            if (query_analysis.get("intent") or "").lower() == "class_query":
                kwargs["_speculative_plan"] = spec_task
            else:
                spec_task.cancel()   # 유형 질문이 아니면 버린다
        log(f"DEBUG: Query Analysis -> Type: {query_analysis.get('query_type')}, Hops: {query_analysis.get('hop_count', 1)}, Rel: {query_analysis.get('relationship_type')}, Roles: {query_analysis.get('entity_roles')}, RelAliases: {query_analysis.get('relation_aliases')}")
        log(f"DEBUG: 🔍 Extracted entities: {entities}")
        
        # 3. Expand entities - find related entities in graph (conditional)
        graph_backend_type = kwargs.get("graph_backend", "ontology")
        enable_entity_expansion = kwargs.get("enable_entity_expansion", False)
        
        # Combine with alternatives from analysis for better coverage
        alternatives = query_analysis.get("alternatives", [])
        search_entities = list(set(entities + alternatives))
        
        expanded_entities = []
        if enable_entity_expansion:
            expanded_entities = await self._expand_entities(kb_id, search_entities, backend_type=graph_backend_type)
            log(f"DEBUG: 🔗 Expanded entities: {expanded_entities}")
        else:
            log(f"DEBUG: 🔗 Entity expansion disabled")
        
        all_entities = list(set(entities + expanded_entities))

        # KB 용어 사전 (docs/design/agent/design-kb-lexicon.md L4): 한영·음역·동의어·오탈자를 그래프 표기로.
        # 질문 분석의 영어 번역(translated_entities)을 사전 대체 단계에 쓴다 — 추가 LLM 호출 없음.
        if graph_backend_type == "ontology":
            try:
                from app.services.agent_query import lexicon as _lx
                lexr = await _lx.expand_query_entities(kb_id, entities, query_analysis.get("translated_entities", []))
                # 앵커 연결용: 질문 표기 그대로는 그래프에 없고 사전으로만 닿는 엔티티 ('광양자설' → '광양자 가설')
                kwargs["lexicon_aliases"] = lexr.get("aliases") or {}
                if lexr["added"]:
                    all_entities = list(dict.fromkeys(lexr["added"] + all_entities))
                    log(f"[Lexicon] 용어 사전으로 맞춤: {'; '.join(lexr['log'])}")
            except Exception as _e:
                log(f"[Lexicon] 사용 안 함: {_e}")
        
        # 오탈자·유사어 (docs/design/agent/design-typo-synonym-matching.md): 원래 말 + 교정한 말 + 동의어를
        # 그래프의 현재 값 라벨에 맞춘다 (MCP lookup_values 와 같은 규칙). 자동 확정은 엔티티로, 후보는 질의 계획 힌트로.
        doc_query = (query_analysis.get("corrected_query") if kwargs.get("resolve_terms", True) else None) or query
        if graph_backend_type == "ontology" and kwargs.get("resolve_terms", True):
            try:
                interp = await self._resolve_terms(kb_id, query_analysis)
                if interp["auto"]:
                    all_entities = list(dict.fromkeys(all_entities + interp["auto"]))
                if interp["hints"]:
                    kwargs["term_hint_labels"] = interp["hints"]
                if interp["log"]:
                    kwargs["_interpretation"] = interp["log"]
                    log(f"[해석] {'; '.join(interp['log'])}")
            except Exception as _e:
                log(f"[해석] 오탈자·유사어 단계 건너뜀: {_e}")
        if doc_query != query:
            log(f"[해석] 오탈자 교정 질문: '{doc_query}' (문서 검색에 사용)")

        graph_backend_for_check = kwargs.get("graph_backend", "ontology")
        if not all_entities and graph_backend_for_check != "ontology":
            log(f"No entities found in query: {query}")
            return []
        # ontology 백엔드는 엔티티가 없어도 유형 수준 질문(질의 계획)으로 진행한다
        # ("스타일은 모두 몇 개야?" — docs/design/graph/design-graph-class-query.md)

        # 4. SPARQL Search with semantic relationship understanding
        graph_hops = kwargs.get("graph_hops", 1)
        
        # Detect multi-hop: LLM hop_count 우선, 문자열매칭은 폴백
        llm_hops = query_analysis.get("hop_count")
        if isinstance(llm_hops, int) and llm_hops >= 2:
            graph_hops = min(max(graph_hops, llm_hops), int(kwargs.get("max_hops") or llm_hops))
            log(f"DEBUG: 🔀 Multi-hop by LLM hop_count={llm_hops}, setting hops to {graph_hops}")
        elif any(keyword in query.lower() for keyword in ["의 스승의", "의 제자의", "master's master", "student's student"]):
            graph_hops = max(graph_hops, 2)
            log(f"DEBUG: 🔀 Detected multi-hop query (fallback), setting hops to {graph_hops}")
        
        log(f"DEBUG: 🔎 Searching graph with hops={graph_hops}")
        
        # Use Factory to get backend instance
        backend = GraphBackendFactory.get_backend(graph_backend_type)
        
        # Execute query via backend strategy
        graph_result = await backend.query(
            kb_id=kb_id,
            entities=all_entities,
            hops=graph_hops,
            query_type=query_analysis.get("query_type"),
            relationship_keywords=query_analysis.get("relationship_keywords", []),
            entity_roles=query_analysis.get("entity_roles", {}),
            relation_aliases=query_analysis.get("relation_aliases", []),
            relationship_type=query_analysis.get("relationship_type"),
            primary_entities=query_analysis.get("primary_entities", []),
            translated_entities=query_analysis.get("translated_entities", []),
            intent=query_analysis.get("intent"),
            target_class=query_analysis.get("target_class"),
            hop_count=query_analysis.get("hop_count", 1),
            query_text=query,
            **kwargs
        )

        # Merge backend trace logs
        if "trace_logs" in graph_result:
            trace_logs.extend(graph_result["trace_logs"])
        
        # Log triple count
        found_triples = graph_result.get("triples", [])
        log(f"DEBUG: 🕸️ Graph Query Completed. Found {len(found_triples)} triples.")
        if found_triples:
            log(f"DEBUG: Triple Samples: {found_triples[:5]}...")

        # Safely get chunk_ids allowing default empty list if key missing
        chunk_ids = graph_result.get("chunk_ids", [])
        
        # [FIX] Normalize chunk IDs: Fuseki (fallback) uses '_section_' but Milvus uses '_'
        if chunk_ids:
            chunk_ids = [str(cid).replace("_section_", "_") for cid in chunk_ids]

        if chunk_ids:
             log(f"DEBUG: ✅ Direct Graph Mapping Success: Mapped {len(chunk_ids)} chunks from graph nodes. IDs: {chunk_ids}")
        else:
             log(f"DEBUG: ⚠️ No direct chunks mapped from graph nodes.")

        # Else: Silent, as we will log Entity-Guided step below
        
        # 5. Fetch content from Milvus
        results = []
        ordered = graph_result.get("chunk_order") == "linkage"
        if chunk_ids:
            # 깊은 체인은 홉마다 근거가 필요하다 — Top K 10 으로는 6홉에서 홉당 1~2개뿐 (2026-11-17)
            tgh = ((graph_result.get("reasoning") or {}).get("targeting") or {})
            k_eff = top_k
            if tgh.get("mode") == "H" and int(tgh.get("hops_reached") or 0) > 2:
                k_eff = min(max(top_k, top_k + 3 * (int(tgh["hops_reached"]) - 2)), 24)
                if k_eff != top_k:
                    log(f"DEBUG: 체인 {tgh['hops_reached']}홉 → 근거 청크 {top_k} → {k_eff}")
            results = await self._fetch_chunks(
                kb_id, chunk_ids, query, k_eff, emb_service=emb_service, ordered=ordered
            )
        
        # 6. Graph-Guided Fallback: If SPARQL found entities but no chunks, or if no results at all
        # We use the entities found by SPARQL (e.g. 'Duke', 'Oh Il-nam') to guide the vector/hybrid search
        found_graph_entities = graph_result.get("found_entities", [])
        if found_graph_entities:
            log(f"DEBUG: Graph discovered new entities: {found_graph_entities}. Using for guided retrieval.")
            all_entities.extend(found_graph_entities)
            # Remove duplicates
            all_entities = list(set(all_entities))
            
        # 트리플이 있으면 그래프 근거가 있는 것이다 (청크 본문이 없어도 트리플로 답한다 — 구조화 KB 등)
        no_graph_evidence = not found_triples and (
            not results or (len(results) == 1 and results[0].get("chunk_id") == "GRAPH_METADATA_ONLY"))
        if (kwargs.get("graph_fallback") or "vector") == "vector" and (
                graph_result.get("fallback") == "vector" or no_graph_evidence):
            # 어느 그래프 경로로도 근거 청크가 없음 → 문서 검색(V). 그래프 근거가 아님을 리포트에 표시한다.
            rs = graph_result.setdefault("reasoning", {}) or {}
            graph_result["reasoning"] = rs
            tg = rs.setdefault("targeting", {})
            if tg.get("mode") != "V":
                prev_mode, prev_reason = tg.get("mode"), tg.get("reason")
                tg["mode"] = "V"
                tg["reason"] = (f"그래프 경로({prev_mode or '-'})에서 근거 없음"
                                + (f" ({prev_reason})" if prev_reason else "") + " → 문서 검색으로 답함")
            # 실패한 질의 계획의 "만족하는 엔티티 0개" 요약이 답변 컨텍스트에 들어가면
            # 답변 LLM 이 문서 근거가 있어도 "답할 수 없음" 으로 거절한다 → 제거
            graph_result.pop("result_summary", None)
            results = await self._fallback_search(kb_id, doc_query, entities, top_k, emb_service=emb_service)
            ordered = False
            log(f"DEBUG: 📄 그래프로 답할 수 없음 → 문서 검색 {len(results)}건")
        elif not results or (len(results) == 1 and results[0].get("chunk_id") == "GRAPH_METADATA_ONLY"):
             # [MODIFIED] Fallback Removed as per user request
             # log(f"DEBUG: 🔄 Fallback triggered. Reason: No direct graph-to-chunk matches found.")
             # log(f"DEBUG: Executing Entity-Guided Hybrid Search with entities: {all_entities}")
             # fallback_results = await self._fallback_search(kb_id, query, all_entities, top_k)
             # if fallback_results:
             #     log(f"DEBUG: ✅ Entity-Guided Search success! Retrieved {len(fallback_results)} chunks.")
             #     results = fallback_results
             log(f"DEBUG: Strict Mode - Fallback search disabled. Returning empty/metadata-only results.")

        
        if kwargs.get("_interpretation"):
            tgi = graph_result.setdefault("reasoning", {}).setdefault("targeting", {})
            tgi["interpretation"] = kwargs["_interpretation"]
            if graph_result.get("result_summary"):
                graph_result["result_summary"] = ("질문 표기 해석: " + "; ".join(kwargs["_interpretation"])
                                                  + " — 이 해석으로 찾았음을 답변에 밝힐 것.\n" + graph_result["result_summary"])

        # 6.4 목록 질문의 재현율 보강: 질의 계획(P) 결과 엔티티가 적으면 문서 검색 결과를 그래프 근거 뒤에 붙인다.
        # 그래프의 스키마 밖 관계·표기 차이로 놓친 사실이 문서에는 있는 경우 ('원자 폭탄 개발에 기여한 사람' →
        # 그래프 결과 아인슈타인 1명, 문서에는 파인만·보어도 있음 — 2026-11-17). 그래프 근거는 앞에 그대로 둔다.
        tg0 = ((graph_result.get("reasoning") or {}).get("targeting") or {})
        if kwargs.get("list_supplement", True) and (kwargs.get("graph_fallback") or "vector") == "vector" \
                and tg0.get("mode") == "P" and results \
                and results[0].get("chunk_id") != "GRAPH_METADATA_ONLY" \
                and len(tg0.get("result_entities") or []) < SUPPLEMENT_MIN_ENTITIES:
            extra = await self._fallback_search(kb_id, doc_query, entities, top_k, emb_service=emb_service)
            have = {r.get("chunk_id") for r in results}
            extra = [r for r in extra if r.get("chunk_id") not in have][:max(top_k // 2, 3)]
            if extra:
                results = list(results) + extra
                n_ent = len(tg0.get("result_entities") or [])
                tg0["supplement"] = f"그래프 결과 엔티티 {n_ent}개 → 문서 검색 {len(extra)}건 보강 (그래프 근거 뒤)"
                tg0.setdefault("warnings", []).append(tg0["supplement"])
                if graph_result.get("result_summary"):
                    graph_result["result_summary"] += (
                        f"\n주의: 그래프에서 찾은 것은 {n_ent}개뿐이다. 관계 이름·표기가 달라 그래프에서 놓친 사실이"
                        " 문서 근거(뒤쪽 청크)에 있을 수 있으니 함께 보고 답할 것 — 그래프 결과만으로 '그 밖에는 없다' 고 단정하지 말 것.")
                log(f"DEBUG: 📄 목록 질문 그래프 결과 {n_ent}개 → 문서 검색 {len(extra)}건 보강")

        # 6.5 추론 리포트 (Execution Log 맨 앞) — docs/design/graph/design-graph-relation-targeting.md
        reasoning = self._build_reasoning(graph_result, query_analysis, entities, results, ordered, llm_model_name)
        from app.services.retrieval.relation_targeting import render_reasoning_report
        trace_logs[:0] = render_reasoning_report(reasoning)

        # 7. Add graph metadata
        # dead-chip 방지: 추출 엔티티 중 실제 그래프 노드로 존재하는 것만 clickable 로 표시.
        # (번역 변이 "Seong Gi-hun" 이나 일반개념어는 그래프에 노드가 없어 뷰어가 빈 화면이 됨)
        graph_triples = graph_result.get("triples", [])
        clickable_entities = self._compute_clickable_entities(entities, graph_triples)
        metadata = {
            "sparql_query": graph_result.get("sparql_query", ""),
            "extracted_entities": entities,
            "clickable_entities": clickable_entities,
            "expanded_entities": expanded_entities,
            "found_graph_entities": found_graph_entities, # Add this for debugging
            "triples": graph_triples,
            "total_chunks_found": len(results), # Use final results count (includes Entity-Guided chunks)
            "query_analysis": query_analysis,
            "reasoning": self._public_reasoning(reasoning),
            "result_summary": graph_result.get("result_summary"),
            "trace_logs": trace_logs
        }

        if results and results[0].get("chunk_id") != "GRAPH_METADATA_ONLY":
            log(f"DEBUG: Attaching graph metadata to {len(results)} results")
            for res in results:
                res["graph_metadata"] = metadata
        else:
            # Return dummy result with metadata
            log("DEBUG: Returning metadata-only result")
            results = [{
                "chunk_id": "GRAPH_METADATA_ONLY",
                "content": "",
                "score": 0.0,
                "metadata": {"source": "graph_metadata"},
                "graph_metadata": metadata
            }]
        
        return results

    def _build_reasoning(
        self,
        graph_result: Dict[str, Any],
        query_analysis: Dict[str, Any],
        entities: List[str],
        results: List[Dict[str, Any]],
        ordered: bool,
        llm_model_name: Optional[str],
    ) -> Dict[str, Any]:
        """백엔드 reasoning + 질의 분석 + 실제 조회된 청크로 추론 리포트 데이터 구성."""
        reasoning: Dict[str, Any] = dict(graph_result.get("reasoning") or {})
        reasoning["analysis"] = {
            "intent": query_analysis.get("intent"),
            "entities": query_analysis.get("primary_entities") or entities,
            "entity_roles": query_analysis.get("entity_roles") or {},
            "relation_aliases": query_analysis.get("relation_aliases") or [],
            "model": llm_model_name,
            "llm_issue": query_analysis.get("llm_issue"),
            "target_class": query_analysis.get("target_class"),
        }
        fetched = {r.get("chunk_id") for r in results}
        if ordered:
            chunks = reasoning.get("chunks") or []
            for c in chunks:
                c["missing"] = c["chunk_id"] not in fetched
            reasoning.setdefault("chunk_order_label", "트리플 연결 순")
        else:
            # LLM SPARQL 생성 경로: 트리플↔청크 매핑이 없어 임베딩 유사도 순
            tg = reasoning.setdefault("targeting", {})
            tg.setdefault("mode", "C" if graph_result.get("sparql_query") else "none")
            if tg.get("mode") == "V":
                reasoning["chunk_order_label"] = "문서 검색 (벡터 유사도) — 그래프 근거 아님"
            reasoning.setdefault("sparql", graph_result.get("sparql_query") or "")
            reasoning.setdefault("triples", graph_result.get("triples") or [])
            reasoning["chunks"] = [
                {"chunk_id": r.get("chunk_id"), "triple_idx": [], "kind": "triple"}
                for r in results if r.get("chunk_id") and r.get("chunk_id") != "GRAPH_METADATA_ONLY"
            ]
            reasoning.setdefault("chunk_order_label", "임베딩 유사도 순 (LLM SPARQL 결과는 트리플별 청크 매핑 없음)")
        sq = reasoning.get("sparql") or ""
        if sq.startswith("--") or sq.startswith("No Results"):
            reasoning["sparql"] = ""
        return reasoning

    @staticmethod
    def _public_reasoning(reasoning: Dict[str, Any]) -> Dict[str, Any]:
        """UI 용 reasoning (내부 URI 필드 제거)."""
        out = {k: v for k, v in reasoning.items() if k != "triples"}
        out["triples"] = [
            {k: t.get(k) for k in ("subject", "predicate", "object", "chunk_ids", "path", "role", "entity") if k in t}
            for t in (reasoning.get("triples") or [])
        ]
        return out

    def _compute_clickable_entities(self, entities: List[str], triples: List[Dict[str, Any]]) -> List[str]:
        """추출 엔티티 중 실제 그래프 노드(트리플 subject/object)로 존재하는 것만 반환.

        그래프 뷰어는 노드가 있는 엔티티만 확장 가능하므로, 노드가 없는 번역 변이나
        일반개념어(dead-chip)를 UI 가 비활성화할 수 있도록 clickable 목록을 계산한다.
        정규화(밑줄→공백, 소문자, trim) 후 완전일치, 또는 2자 이상 양방향 부분포함으로 판정.
        """
        def _norm(s: Any) -> str:
            return str(s or "").replace("_", " ").strip().lower()

        node_texts = set()
        for t in triples or []:
            for key in ("subject", "object"):
                nt = _norm(t.get(key))
                if nt:
                    node_texts.add(nt)

        clickable = []
        for e in entities:
            ne = _norm(e)
            if not ne:
                continue
            if ne in node_texts:
                clickable.append(e)
                continue
            # 2자 이상 양방향 부분포함 (예: "장풍" ↔ "전수받은 장풍")
            if len(ne) >= 2 and any(
                (len(nt) >= 2 and (ne in nt or nt in ne)) for nt in node_texts
            ):
                clickable.append(e)
        return clickable

    async def _resolve_terms(self, kb_id: str, qa: Dict[str, Any]) -> Dict[str, Any]:
        """질문의 말 → 그래프 값 라벨 (자동 확정 / 후보). 원래 말 + 교정 질문의 말 + 질문 분석의 동의어."""
        from app.services.agent_query import catalog as _cat
        from app.services.retrieval.entity_linking import _compact
        base = [e for e in (qa.get("primary_entities") or []) if e]
        variants = qa.get("term_variants") or {}
        terms = list(dict.fromkeys(base + [v for e in base for v in variants.get(e, [])]))[:12]
        # 연도·시기·수치는 해석 대상이 아니다 (연도 조건으로 쓴다) — '1930년대 → 1950년대' 해석 문구가 답에 섞였다
        terms = [t for t in terms if not re.search(r"\d", t)]
        out = {"auto": [], "hints": [], "log": []}
        if not terms:
            return out
        r = await _cat.lookup_values(kb_id, terms, limit=6)
        # 원래 말이 그래프에 그대로 있으면 동의어 해석은 힌트로만 (답변에 '해석' 을 밝히지 않는다)
        base_found = {e for e in base if any(_compact(m["value"]) == _compact(e) for m in (r["matches"].get(e) or []))}
        for t in terms:
            ms, sug = r["matches"].get(t) or [], r["suggestions"].get(t) or []
            exact = any(_compact(m["value"]) == _compact(t) for m in ms)
            auto = [m["value"] for m in ms if not exact]
            cands = [s["value"] for s in sug][:2]
            for v in auto:
                if v not in out["auto"]:
                    out["auto"].append(v)
            for v in auto + cands + ([m["value"] for m in ms] if exact else []):
                if v not in out["hints"]:
                    out["hints"].append(v)
            src = "" if t in base else " (동의어)"
            owner = t if t in base else next((e for e in base if t in variants.get(e, [])), None)
            if owner in base_found:
                continue
            if auto and not exact:
                out["log"].append(f"'{t}'{src} → {', '.join(dict.fromkeys(auto[:3]))}")
            elif cands and not ms:
                out["log"].append(f"'{t}'{src} → 후보 {', '.join(dict.fromkeys(cands))}")
        out["hints"] = out["hints"][:10]
        return out

    async def _analyze_and_extract(self, kb_id: str, query: str, llm_cfg=None, llm_model: str = "gpt-4o-mini") -> Tuple[List[str], Dict[str, Any]]:
        """질의 분석 + 엔티티 추출을 단일 LLM 호출로 병합 (기존 2회 → 1회).

        See docs/design/graph/design-query-analysis-merge.md.

        기존 _analyze_query + _extract_entities 두 LLM 호출을 하나로 합치고,
        엔티티별 문법 역할(subject/object/ambiguous)을 추가로 뽑는다. spaCy
        가제티어 추출은 로컬(비 LLM)이라 그대로 유지한다.

        Returns:
            (entities_list, query_analysis)
            - entities_list: 원문 엔티티 + 번역 동의어 + spaCy 가제티어 (기존 반환 호환)
            - query_analysis: query_type/relationship_keywords/alternatives/hop_count
              + entity_roles({원본토큰: role}) — 백엔드 Pattern 분류의 1차 신호
        """
        analysis: Dict[str, Any] = {
            "query_type": "simple",
            "relationship_keywords": [],
            "direction": None,
            "alternatives": [],
            "hop_count": 1,
            "entity_roles": {},
            "relation_aliases": [],
            "intent": None,
            "target_class": None,
            "primary_entities": [],
        }
        entities = set()

        # --- 키워드 기반 relationship_keywords 초안 (기존 _analyze_query 계승) ---
        relationship_patterns = {
            "master": ["스승", "선생", "master", "teacher", "mentor"],
            "student": ["제자", "학생", "student", "disciple"],
            "전수": ["전수", "전해", "배우", "가르치", "teach", "learn"],
            "관계": ["관계", "연결", "relationship", "connection"],
        }
        query_lower = query.lower()
        for rel_type, keywords in relationship_patterns.items():
            if any(kw in query_lower for kw in keywords):
                analysis["relationship_keywords"].append(rel_type)

        # --- 단일 LLM 호출: 엔티티(역할 포함) + 구조 분석 ---
        prompt = f"""
        Analyze this knowledge-graph search query and output JSON only.

        Extract:
        1. entities: key entities (subjects, objects, proper nouns) as objects with a grammatical "role".
           - Entities include TOPICS and CONCEPTS, not only people/places: technical terms, products,
             architectures, methods (e.g. "micro frontend", "Kubernetes", "event sourcing").
             The thing the question is ABOUT is always an entity — never return an empty list when
             the query names a topic. (e.g. "pros of micro frontend?" -> name "micro frontend")
           - Only entities actually mentioned in the query. Never guess the answer entity.
           - The ATTRIBUTE or RELATION being asked (pros, cons, prerequisites, 장점, 테스트 복잡도,
             스승, "when to avoid") is NOT an entity — put it in relation_aliases instead.
           - role = "subject" if the entity is the actor/owner of the relationship being asked,
                    "object" if it is the target, "ambiguous" if unclear or symmetric.
           - Keep entity "name" in its ORIGINAL language as it appears in the query. Do NOT translate.
             (e.g. query "성기훈" -> name "성기훈", never "Seong Gi-hun")
        2. translated_entities: English synonyms/aliases (for recall). Separate list of plain strings.
        3. relationship_type: the relation asked (master/student/creator/etc) or null.
        4. is_multi_hop: true if it chains relations (e.g. "A's B's C").
        5. hop_count: 1, 2, or 3.
        6. alternatives: alternative entity names or related entities.
        7. relation_aliases: REQUIRED whenever the question asks for a specific attribute/relation of an
           entity ("X of Y", "Y의 X", "what are the X for Y", "when/why should ... Y", "Y의 스승").
           Give 4-8 short forms, MOST LIKELY KEY FIRST: the word as written in the query, Korean and
           English synonyms, singular/plural, and snake_case key names a JSON/YAML document might use.
           [] ONLY for overview questions that ask about the entity in general.
           (e.g. "pros of micro frontend?" -> ["pros", "장점", "advantages", "benefits"];
                 "마이크로 프론트엔드의 장점" -> ["장점", "pros", "advantages", "benefits"];
                 "what are the prerequisites for X?" -> ["prerequisites", "전제조건", "requirements"];
                 "X의 테스트 복잡도는?" -> ["테스트 복잡도", "testing_complexity", "test complexity"];
                 "when should I avoid X?" -> ["avoid", "avoid_signals", "피해야 할 때", "when_not_to_use"];
                 "성기훈의 스승은?" -> ["스승", "master", "teacher", "mentor"])
        8. intent: one of
           "attribute"        — asks a specific attribute/relation of one entity (most questions)
           "overview"         — asks about the entity in general ("X에 대해 알려줘", "tell me about X", "X란?")
           "relation_between" — asks how two named entities are related ("A와 B의 관계")
           "multi_hop"        — chains relations ("A의 스승의 제자")
           "class_query"      — asks for the SET of entities satisfying a condition, a count, or the
                                max/min — not an attribute of one named entity
                                ("테스트 복잡도가 high인 스타일은?", "X와 잘 어울리는 스타일 모두",
                                 "pros가 가장 많은 스타일은?", "스타일은 몇 개야?")
        10. corrected_query: if the query has obvious typos or misspellings, the query with ONLY those fixed
            (same language, same meaning) — e.g. "핵폭틴 개방에 기여한 사람은?" -> "핵폭탄 개발에 기여한 사람은?",
            "슈레딩거 방정식을 제안한 사람" -> "슈뢰딩거 방정식을 제안한 사람". null if there is no typo.
            Never use it to reinterpret the question.
        11. term_variants: for each entity, up to 4 other names that documents in the query's language may use
            for the SAME thing — formal name, common synonym, spelled-out abbreviation, older/newer term
            (e.g. "핵폭탄" -> ["원자폭탄", "원자 폭탄"]; "QED" -> ["양자 전기역학"]; "중력 법칙" -> ["만유인력의 법칙"]).
            If the entity itself is misspelled, put the corrected spelling FIRST
            (e.g. "핵폭틴 개방" -> ["핵폭탄 개발", "원자폭탄 개발"]).
            Only true synonyms of the same thing — not related concepts. {{}} if none.
        9. target_class: for class_query, the kind of entity being asked for as written
           (e.g. "아키텍처 스타일", "스타일", "참가자"), else null. Values or names that appear as
           CONDITIONS (e.g. "high", "microservices" in "microservices와 잘 어울리는 스타일") stay in entities.

        Query: {query}

        Output format:
        {{
          "entities": [{{"name": "홍길동", "role": "subject"}}, {{"name": "Acme Corp", "role": "object"}}],
          "translated_entities": ["Hong Gil-dong"],
          "relationship_type": "master",
          "is_multi_hop": false,
          "hop_count": 1,
          "alternatives": [],
          "relation_aliases": ["스승", "master", "teacher", "mentor"],
          "intent": "attribute",
          "target_class": null,
          "corrected_query": null,
          "term_variants": {{"홍길동": []}}
        }}
        """
        try:
            if not llm_cfg:
                raise ValueError("Graph search model is not configured.")
            from app.core.llm import achat, no_thinking_extra_body
            data = None
            for attempt in range(2):   # GLM 이 가끔 빈 응답을 준다 ("Expecting value") — 한 번 더 묻는다
                content = await achat(
                    llm_cfg,
                    [
                        {"role": "system", "content": "You are a precise query analyzer and entity extractor for Knowledge Graphs. Output JSON only. Never translate entity names in the main 'entities' list."},
                        {"role": "user", "content": prompt},
                    ],
                    model=llm_model, temperature=0, response_format={"type": "json_object"},
                    # GLM 은 기본이 사고 모드 — 끄지 않으면 다단계 질문 분석에 30초 이상 걸린다
                    extra_body=no_thinking_extra_body(llm_model),
                )
                try:
                    data = json.loads(content, strict=False)
                    break
                except ValueError:
                    if attempt:
                        raise
                    logger.warning("[Graph] 질문 분석 응답이 비었거나 JSON 이 아님 — 한 번 더 요청")

            # 엔티티 + 역할
            for ent in data.get("entities", []):
                if isinstance(ent, dict):
                    name = ent.get("name")
                    if name:
                        entities.add(name)
                        role = ent.get("role")
                        if role in ("subject", "object", "ambiguous"):
                            analysis["entity_roles"][name] = role
                elif isinstance(ent, str) and ent:
                    entities.add(ent)
            # 번역 동의어 (recall 보강, 역할 없음)
            analysis["translated_entities"] = []
            for e in data.get("translated_entities", []):
                if e:
                    entities.add(e)
                    analysis["translated_entities"].append(e)

            # 구조 분석
            if data.get("relationship_type"):
                analysis["relationship_type"] = data["relationship_type"]
            analysis["alternatives"] = data.get("alternatives", []) or []
            analysis["relation_aliases"] = [
                a.strip() for a in (data.get("relation_aliases") or [])
                if isinstance(a, str) and a.strip()
            ][:10]
            # 질의 의도 + LLM 엔티티(primary) — 그래프 백엔드의 앵커 우선순위·경로 선택에 사용
            intent = data.get("intent")
            if intent in ("attribute", "overview", "relation_between", "multi_hop", "class_query"):
                analysis["intent"] = intent
            if isinstance(data.get("target_class"), str) and data["target_class"].strip():
                analysis["target_class"] = data["target_class"].strip()
            analysis["primary_entities"] = [
                (e.get("name") if isinstance(e, dict) else e)
                for e in data.get("entities", [])
                if (e.get("name") if isinstance(e, dict) else e)
            ]
            cq_txt = data.get("corrected_query")
            if isinstance(cq_txt, str) and cq_txt.strip() and cq_txt.strip() != query.strip():
                analysis["corrected_query"] = cq_txt.strip()
            tv = data.get("term_variants")
            if isinstance(tv, dict):
                analysis["term_variants"] = {str(k): [str(x).strip() for x in (v or []) if str(x).strip()][:4]
                                             for k, v in tv.items() if isinstance(v, list)}
            if not analysis["relation_aliases"] and data.get("relationship_type"):
                analysis["relation_aliases"] = [str(data["relationship_type"])]
            # 관계어와 같은 엔티티는 엔티티에서 제거 ("pros" 가 앵커 후보가 되는 것 방지)
            from app.services.retrieval.entity_linking import _compact
            alias_c = {_compact(a) for a in analysis["relation_aliases"]}
            alias_c.discard("")
            entities = {e for e in entities if _compact(e) not in alias_c}
            analysis["primary_entities"] = [e for e in analysis["primary_entities"] if _compact(e) not in alias_c]
            hop_count = data.get("hop_count")
            if isinstance(hop_count, int) and hop_count >= 1:
                analysis["hop_count"] = hop_count
            if data.get("is_multi_hop") or analysis["hop_count"] >= 2:
                analysis["query_type"] = "multi_hop"
            elif analysis["relationship_keywords"] or data.get("relationship_type"):
                analysis["query_type"] = "relationship"
        except Exception as e:
            logger.warning(f"[Graph] Merged analyze/extract LLM call failed: {e}")
            # 추론 리포트에 표시 (분석 LLM 없이 spaCy 토큰만으로 진행됨을 알림)
            analysis["llm_issue"] = str(e)[:200]

        # --- spaCy 가제티어 (로컬, 비 LLM — 기존 _extract_entities 계승) ---
        try:
            from app.services.ingestion.spacy_processor import SpacyGraphProcessor
            processor = SpacyGraphProcessor(kb_id)
            doc = processor.nlp(query)
            for match_id, start, end in processor.matcher(doc):
                norm = processor._normalize_entity(doc[start:end])
                if norm:
                    entities.add(norm)
            for ent in doc.ents:
                norm = processor._normalize_entity(ent)
                if norm:
                    entities.add(norm)
        except Exception as e:
            logger.warning(f"Error extracting query entities with spaCy: {e}")

        return list(entities), analysis

    async def _expand_entities(self, kb_id: str, entities: List[str], backend_type: str = "ontology") -> List[str]:
        """Expand entities by finding related entities in the graph."""
        if not entities:
            return []
        
        # Internal debug log
        def log_debug(msg):
            print(f"[DEBUG_EXPAND] {msg}")

        log_debug(f"Input Entities: {entities}, Backend: {backend_type}, KB: {kb_id}")
        expanded = set()
        
        if backend_type == "neo4j":
            # Neo4j Expansion
            try:
                from app.core.neo4j_client import neo4j_client
                # Escape entities for regex
                safe_entities = [re.escape(e) for e in entities]
                regex_pattern = "(?i).*(" + "|".join(safe_entities) + ").*"
                
                # We search for neighbors of the given entities with more flexible matching
                # Fix: Handle nulls in label_ko safely using coalesce or separate conditions
                expand_query = """
                MATCH (n:Entity {kb_id: $kb_id})
                WHERE n.name =~ $regex_pattern OR coalesce(n.label_ko, '') =~ $regex_pattern
                MATCH (n)-[r]-(m)
                WHERE NOT (m.name IN $entities) AND NOT (coalesce(m.label_ko, '') IN $entities)
                RETURN DISTINCT coalesce(m.label_ko, m.name) AS relatedLabel
                LIMIT 50
                """
                log_debug(f"Executing Neo4j Expand Query with pattern: {regex_pattern}")
                records = neo4j_client.execute_query(expand_query, parameters={
                    "entities": entities, 
                    "regex_pattern": regex_pattern,
                    "kb_id": kb_id
                })
                log_debug(f"Neo4j Result count: {len(records)}")
                for record in records:
                    label = record.get("relatedLabel")
                    if label:
                        expanded.add(label)
            except Exception as e:
                log_debug(f"Error expanding entities in Neo4j: {e}")
        else:
            # Fuseki (SPARQL) Expansion
            # Escape entities for SPARQL Regex (avoiding re.escape which adds too many backslashes)
            safe_entities = [escape_sparql_regex(e) for e in entities]
            regex_pattern = "|".join(safe_entities)
            
            # Find entities connected to the initial entities
            expand_query = f"""
            PREFIX rel: <{self.namespace_relation}>
            PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
            
            SELECT DISTINCT ?relatedLabel
            WHERE {{
                {{
                    # Find entities with matching labels
                    ?entity rdfs:label ?entityLabel .
                    FILTER regex(?entityLabel, "({regex_pattern})", "i")
                    
                    # Get connected entities (1-hop)
                    ?entity ?pred ?related .
                    FILTER (?pred != rel:hasSource)
                    FILTER (?pred != rdfs:label)
                    
                    OPTIONAL {{ ?related rdfs:label ?relatedLabel }}
                }}
                UNION
                {{
                    # Inverse direction
                    ?related ?pred ?entity .
                    FILTER (?pred != rel:hasSource)
                    FILTER (?pred != rdfs:label)
                    
                    ?entity rdfs:label ?entityLabel .
                    FILTER regex(?entityLabel, "({regex_pattern})", "i")
                    
                    OPTIONAL {{ ?related rdfs:label ?relatedLabel }}
                }}
            }}
            LIMIT 50
            """
            log_debug(f"Executing Fuseki Expand Query with pattern: {regex_pattern}")
            
            try:
                from app.core.fuseki import fuseki_client
                results = fuseki_client.query_sparql(kb_id, expand_query)
                bindings = results.get("results", {}).get("bindings", [])
                log_debug(f"Fuseki Result bindings count: {len(bindings)}")
                for binding in bindings:
                    label = binding.get("relatedLabel", {}).get("value", "")
                    if label and label not in entities:
                        expanded.add(label)
            except Exception as e:
                log_debug(f"Error expanding entities in Fuseki: {e}")
        
        res = list(expanded)[:10]
        log_debug(f"Final Expanded Entities: {res}")
        return res

    async def _fallback_search(self, kb_id: str, query: str, entities: List[str], top_k: int,
                               emb_service=None) -> List[Dict[str, Any]]:
        """그래프로 답할 수 없을 때 문서(벡터) 검색 — KB 의 임베딩 설정(emb_service)을 써야 한다."""
        from .vector import VectorRetrievalStrategy

        enhanced_query = query + " " + " ".join(entities)
        print(f"DEBUG: Fallback search with query: {enhanced_query}")

        try:
            kw = {"embedding_service": emb_service} if emb_service is not None else {}
            results = await VectorRetrievalStrategy().search(
                kb_id=kb_id,
                query=enhanced_query,
                top_k=top_k,
                score_threshold=0.0,
                metric_type="COSINE",
                **kw,
            )
            
            # Mark these as fallback results
            for result in results:
                if "metadata" not in result:
                    result["metadata"] = {}
                result["metadata"]["source"] = "graph_fallback"
            
            return results
        except Exception as e:
            logger.error(f"Error in fallback search: {e}")
            return []

    async def _fetch_chunks(self, kb_id: str, chunk_ids: List[str], query: str, top_k: int, emb_service=None,
                            ordered: bool = False) -> List[Dict[str, Any]]:
        """그래프가 찾은 청크 id 의 본문을 Milvus 에서 조회.

        ordered=True (관계 타게팅 경로): 주어진 id 순서(트리플 연결 순)를 그대로 유지하고
        임베딩 호출을 생략한다. 점수는 1.0 - 0.01*rank 로 매겨 파이프라인 병합에서도
        순서가 보존되게 한다. ordered=False: 기존처럼 질문 임베딩 cosine × 1.5 로 정렬.
        """
        if emb_service is None:
            emb_service = default_embedding_service
        # Get existing collection
        collection_name = f"kb_{kb_id.replace('-', '_')}"
        from pymilvus import Collection

        # Limit to avoid huge query
        target_ids = chunk_ids[:100] # Safety limit
        expr = f'chunk_id in {json.dumps(target_ids)}'

        # Milvus load/query 는 블로킹이며, 이 서버는 특정 컬렉션이 load 되지 않고
        # 타임아웃되는 고질 이슈가 있다(무한 행 → 이벤트 루프 블로킹). 스레드로 오프로딩 +
        # wait_for 로 시간 격리하고, 실패 시 청크 없이 진행한다(답변은 트리플로 생성됨).
        def _sync_fetch():
            collection = Collection(collection_name)
            collection.load(timeout=15)
            return collection.query(
                expr=expr,
                output_fields=["content", "doc_id", "chunk_id", "vector"],
                timeout=15,
            )

        try:
            results = await asyncio.wait_for(asyncio.to_thread(_sync_fetch), timeout=20)
        except Exception as e:
            kind = infra.milvus_kind(e)
            if kind:
                infra.note("milvus", kind)
            logger.warning(f"[Graph] _fetch_chunks Milvus 조회 실패/타임아웃 — 청크 없이 진행: {str(e)[:120]}")
            return []

        retrieved = []

        if ordered:
            by_id = {h.get("chunk_id"): h for h in results}
            for rank, cid in enumerate(target_ids):
                hit = by_id.get(cid)
                if not hit:
                    continue
                retrieved.append({
                    "chunk_id": cid,
                    "content": hit.get("content"),
                    "score": max(0.0, 1.0 - 0.01 * len(retrieved)),
                    "metadata": {
                        "doc_id": hit.get("doc_id"),
                        "source": "graph",
                        "graph_rank": rank + 1,
                        "ordering": "triple_linkage",
                    },
                })
            return retrieved[:top_k]

        # Calculate cosine similarity for scoring (so we can merge with vector results)
        query_vec = (await emb_service.get_embeddings([query]))[0]
        
        for hit in results:
            chunk_vector = hit.get("vector")
            cosine_score = 0.0
            if chunk_vector:
                cosine_score = self._cosine_similarity(query_vec, chunk_vector)
            
            # BOOST: Graph-discovered chunks get a score boost
            # These were found through semantic graph relationships,
            # so they're likely more relevant than pure vector similarity suggests
            graph_boost = 1.5  # 50% boost for graph-discovered chunks
            boosted_score = min(cosine_score * graph_boost, 1.0)  # Cap at 1.0
            
            retrieved.append({
                "chunk_id": hit.get("chunk_id"),
                "content": hit.get("content"),
                "score": boosted_score,
                "metadata": {
                    "doc_id": hit.get("doc_id"),
                    "source": "graph",
                    "original_score": cosine_score,
                    "boosted": True
                }
            })
            
        retrieved.sort(key=lambda x: x["score"], reverse=True)
        return retrieved[:top_k]

    def _cosine_similarity(self, vec1, vec2) -> float:
        v1 = np.array(vec1)
        v2 = np.array(vec2)
        norm1 = np.linalg.norm(v1)
        norm2 = np.linalg.norm(v2)
        if norm1 == 0 or norm2 == 0:
            return 0.0
        return float(np.dot(v1, v2) / (norm1 * norm2))
