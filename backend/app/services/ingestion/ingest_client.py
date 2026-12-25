"""
Ingest Service Client

메인 백엔드에서 Ingest Service API를 호출하기 위한 클라이언트.
"""
import httpx
from typing import List, Dict, Any, Optional
import os

# Ingest Service URL (docker-compose 환경변수 또는 기본값)
INGEST_SERVICE_URL = os.getenv("INGEST_SERVICE_URL", "http://127.0.0.1:8001")


def service_headers(user_id: str = "") -> Dict[str, str]:
    """서비스간 호출 헤더 (플랫폼 계약 05 §3) — X-Service-Token + act-as X-User-Id."""
    headers: Dict[str, str] = {}
    token = os.getenv("SERVICE_TOKEN", "")
    if token:
        headers["X-Service-Token"] = token
    if user_id:
        headers["X-User-Id"] = user_id
    return headers


class IngestServiceClient:
    """Ingest Service API 클라이언트"""

    def __init__(self, base_url: str = INGEST_SERVICE_URL):
        self.base_url = base_url.rstrip("/")
    
    async def create_ingest_job(
        self,
        kb_id: str,
        doc_id: str,
        file_path: str,
        chunking_config: Dict[str, Any],
        graph_config: Dict[str, Any],
        graph_store: str = "neo4j",
        enable_text_cleaning: bool = False,
        enable_subject_restoration: bool = True,
        extraction_examples_yaml: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        enable_entity_normalization: bool = False,
        normalization_algorithm: str = "embedding",
        normalization_threshold: float = 0.85,
        enable_normalization_confirmation: bool = False,
        enable_entity_typing: bool = False,
        callback_url: Optional[str] = None,
        entity_dictionary: Optional[Dict[str, Any]] = None,
        sampling_size: Optional[int] = None,
        ingest_llm: Optional[Dict[str, Any]] = None,
        chunk_grouping_llm: Optional[Dict[str, Any]] = None,
        subject_restoration_llm: Optional[Dict[str, Any]] = None,
        noun_extraction_llm: Optional[Dict[str, Any]] = None,
        embedding_model: Optional[Dict[str, Any]] = None,
        schema_rules: Optional[List[Dict[str, Any]]] = None,
        schema_vocab: Optional[Dict[str, Any]] = None,
        replace_existing: bool = False,
    ) -> Dict[str, Any]:
        """인제스션 작업 생성"""
        payload = {
            "kb_id": kb_id,
            "doc_id": doc_id,
            "file_path": file_path,
            "chunking": chunking_config,
            "graph": graph_config,
            "graph_store": graph_store,
            "enable_text_cleaning": enable_text_cleaning,
            "enable_subject_restoration": enable_subject_restoration,
            "extraction_examples_yaml": extraction_examples_yaml,
            "custom_prompt": custom_prompt,
            "enable_entity_normalization": enable_entity_normalization,
            "normalization_algorithm": normalization_algorithm,
            "normalization_threshold": normalization_threshold,
            "enable_normalization_confirmation": enable_normalization_confirmation,
            "enable_entity_typing": enable_entity_typing,
            "callback_url": callback_url,
            "entity_dictionary": entity_dictionary,
            "sampling_size": sampling_size,
            "ingest_llm": ingest_llm,
            "chunk_grouping_llm": chunk_grouping_llm,
            "subject_restoration_llm": subject_restoration_llm,
            "noun_extraction_llm": noun_extraction_llm,
            "embedding_model": embedding_model,
            # KB 스키마 매핑 (docs/design/schema/design-schema-mismatch.md §5)
            "schema_rules": schema_rules,
            "schema_vocab": schema_vocab,
            "replace_existing": replace_existing,
        }

        
        async with httpx.AsyncClient(timeout=3600.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/ingest",
                json=payload,
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def replay_triples(
        self,
        kb_id: str,
        doc_id: str,
        graph_store: str = "fuseki",
        schema_rules: Optional[List[Dict[str, Any]]] = None,
        generate_inverse: bool = False,
    ) -> Dict[str, Any]:
        """저장된 추출 트리플에 KB 규칙을 적용해 문서 그래프만 교체 (docs/design/schema/design-graph-promotion.md)."""
        async with httpx.AsyncClient(timeout=600.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/replay",
                json={"kb_id": kb_id, "doc_id": doc_id, "graph_store": graph_store,
                      "schema_rules": schema_rules, "generate_inverse": generate_inverse},
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def reextract(self, kb_id: str, doc_id: str, graph_store: str, schema_spec: Dict[str, Any],
                        llm: Dict[str, Any], schema_rules: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """스키마 기준 재추출 (승격 L2)."""
        async with httpx.AsyncClient(timeout=1800.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/reextract",
                json={"kb_id": kb_id, "doc_id": doc_id, "graph_store": graph_store,
                      "schema_spec": schema_spec, "llm": llm, "schema_rules": schema_rules},
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def reextract_preview(self, kb_id: str, doc_id: str, node_ids: List[str], schema_spec: Dict[str, Any],
                                llm: Dict[str, Any], schema_rules: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """청크 몇 개만 스키마로 재추출해 결과만 받는다 (저장 없음)."""
        async with httpx.AsyncClient(timeout=600.0) as client:
            resp = await client.post(
                f"{self.base_url}/api/v2/reextract/preview",
                json={"kb_id": kb_id, "doc_id": doc_id, "node_ids": node_ids, "schema_spec": schema_spec,
                      "llm": llm, "schema_rules": schema_rules},
            )
            resp.raise_for_status()
            return resp.json()

    async def reextract_revert(self, kb_id: str, doc_id: str, graph_store: str,
                               schema_rules: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        async with httpx.AsyncClient(timeout=600.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/reextract/revert",
                json={"kb_id": kb_id, "doc_id": doc_id, "graph_store": graph_store, "schema_rules": schema_rules},
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def create_preview(
        self,
        kb_id: str,
        doc_id: str,
        file_path: str,
        chunking_config: Dict[str, Any],
        graph_config: Dict[str, Any],
        graph_store: str = "neo4j",
        enable_text_cleaning: bool = False,
        enable_subject_restoration: bool = True,
        extraction_examples_yaml: Optional[str] = None,
        custom_prompt: Optional[str] = None,
        enable_entity_normalization: bool = False,
        normalization_algorithm: str = "embedding",
        normalization_threshold: float = 0.85,
        enable_normalization_confirmation: bool = False,
        enable_entity_typing: bool = False,
        callback_url: Optional[str] = None,
        entity_dictionary: Optional[Dict[str, Any]] = None,
        sampling_size: Optional[int] = None,
        ingest_llm: Optional[Dict[str, Any]] = None,
        chunk_grouping_llm: Optional[Dict[str, Any]] = None,
        subject_restoration_llm: Optional[Dict[str, Any]] = None,
        noun_extraction_llm: Optional[Dict[str, Any]] = None,
        embedding_model: Optional[Dict[str, Any]] = None,
        replace_existing: bool = False,
    ) -> Dict[str, Any]:
        """구조화 문서(온톨로지 승격 KB) 인제스트 프리뷰 생성.

        payload 형태는 create_ingest_job과 동일 — ingest_service가
        정렬(alignment) 제안이 필요한지 판단해 preview 응답에 포함시킨다.
        """
        payload = {
            "kb_id": kb_id,
            "doc_id": doc_id,
            "file_path": file_path,
            "chunking": chunking_config,
            "graph": graph_config,
            "graph_store": graph_store,
            "enable_text_cleaning": enable_text_cleaning,
            "enable_subject_restoration": enable_subject_restoration,
            "extraction_examples_yaml": extraction_examples_yaml,
            "custom_prompt": custom_prompt,
            "enable_entity_normalization": enable_entity_normalization,
            "normalization_algorithm": normalization_algorithm,
            "normalization_threshold": normalization_threshold,
            "enable_normalization_confirmation": enable_normalization_confirmation,
            "enable_entity_typing": enable_entity_typing,
            "callback_url": callback_url,
            "entity_dictionary": entity_dictionary,
            "sampling_size": sampling_size,
            "ingest_llm": ingest_llm,
            "chunk_grouping_llm": chunk_grouping_llm,
            "subject_restoration_llm": subject_restoration_llm,
            "noun_extraction_llm": noun_extraction_llm,
            "embedding_model": embedding_model,
            "replace_existing": replace_existing,
        }

        async with httpx.AsyncClient(timeout=3600.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/preview",
                json=payload,
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def confirm_preview(
        self,
        preview_id: str,
        alignment_decisions: Optional[Dict[str, Any]] = None,
        callback_url: Optional[str] = None,
        enable_inference: bool = False,
        kb_id: Optional[str] = None,
        doc_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """프리뷰를 확정하여 실제 인제스트 작업을 시작.

        alignment_decisions가 None이면 정확 일치 항목만 서버 측에서 자동 적용된다.
        """
        payload = {
            "enable_inference": enable_inference,
            "callback_url": callback_url,
            "kb_id": kb_id,
            "doc_id": doc_id,
            "alignment_decisions": alignment_decisions,
        }

        async with httpx.AsyncClient(timeout=3600.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/confirm/{preview_id}",
                json=payload,
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()

    async def get_job_status(self, job_id: str) -> Dict[str, Any]:
        """작업 상태 조회"""
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{self.base_url}/api/v2/jobs/{job_id}",
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()
    
    async def cancel_job(self, job_id: str) -> Dict[str, Any]:
        """작업 취소"""
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"{self.base_url}/api/v2/jobs/{job_id}/cancel",
                headers=service_headers(),
            )
            response.raise_for_status()
            return response.json()
    
    async def health_check(self) -> bool:
        """Health check"""
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/health")
                return response.status_code == 200
        except Exception:
            return False


# Singleton instance
ingest_client = IngestServiceClient()
