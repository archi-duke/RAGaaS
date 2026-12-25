"""
Ingest API Router
"""
from fastapi import APIRouter, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field, field_validator
from typing import Optional, Dict, Any, List
from enum import Enum
import uuid
from datetime import datetime

from app.core.pipeline import (
    ingest_pipeline,
    ChunkingStrategy,
    GraphExtractorType,
)
from app.core.milvus_connector import milvus_connector
from app.core.neo4j_connector import neo4j_connector
from app.core.fuseki_connector import fuseki_connector



router = APIRouter()


# In-memory job storage (In production, use Redis or a Database)
jobs: Dict[str, Dict[str, Any]] = {}

# Preview cache: stores extraction results before user confirms
preview_cache: Dict[str, Dict[str, Any]] = {}



class JobStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def _format_model_error_message(error_text: str) -> str:
    if "not configured" in error_text.lower():
        return f"모델 지정이 안되었습니다: {error_text}"
    return error_text


def _is_model_configured(config: Optional[Dict[str, Any]]) -> bool:
    if not config:
        return False
    return any(config.get(k) for k in ("provider", "provider_id", "model", "api_key", "base_url"))


def _is_structured_file(file_path: str) -> bool:
    """True for .json/.yaml/.yml files -> routes to the deterministic
    StructuredExtractor path instead of the text pipeline (see
    docs/design/schema/design-structured-json-yaml-ontology.md, Phase 1)."""
    if not file_path:
        return False
    lower = file_path.lower()
    return lower.endswith(".json") or lower.endswith(".yaml") or lower.endswith(".yml")


async def _apply_entity_resolution(result: Dict[str, Any], kb_id: str, graph_store: str, log_prefix: str) -> int:
    """구조화 문서의 새 엔티티를 기존 KB 인스턴스와 label로 병합(C안 엔티티 동일성).
    실패해도 인제스트를 막지 않는다."""
    try:
        from app.core.entity_resolver import entity_resolver
        idx = await entity_resolver.existing_label_index(kb_id, graph_store)
        merged = entity_resolver.apply_resolution(result["triples"], idx)
        if merged:
            print(f"[{log_prefix}] Entity resolution: merged {merged} entities into existing KB instances")
        return merged
    except Exception as e:
        print(f"[{log_prefix}] Entity resolution skipped: {e}")
        return 0


class ChunkingConfig(BaseModel):
    """Chunking Configuration"""
    strategy: ChunkingStrategy = ChunkingStrategy.FIXED_SIZE
    chunk_size: int = Field(default=1024, ge=100, le=10000)
    chunk_overlap: int = Field(default=20, ge=0, le=1000)
    window_size: int = Field(default=3, ge=1, le=10)
    chunk_sizes: List[int] = Field(default=[2048, 512, 128])
    buffer_size: int = Field(default=1, ge=1, le=5)
    breakpoint_threshold: int = Field(default=95, ge=50, le=99)


class GraphConfig(BaseModel):
    """Graph Extraction Configuration"""
    extractor_type: GraphExtractorType = GraphExtractorType.NONE
    max_paths_per_chunk: int = Field(default=10, ge=0, le=50)  # ge=0으로 변경
    max_triplets_per_chunk: int = Field(default=20, ge=0, le=100)  # ge=0으로 변경
    num_workers: int = Field(default=4, ge=1, le=16)
    allowed_entity_types: Optional[List[str]] = None
    allowed_relation_types: Optional[List[str]] = None
    generate_inverse_relations: bool = True
    
    @field_validator('max_paths_per_chunk', 'max_triplets_per_chunk')
    @classmethod
    def validate_graph_limits(cls, v, info):
        """extractor_type이 NONE이 아닐 때는 최소값 1 이상 요구"""
        # info.data에서 extractor_type 확인
        extractor_type = info.data.get('extractor_type')
        if extractor_type and extractor_type != GraphExtractorType.NONE and v < 1:
            raise ValueError(f'must be at least 1 when extractor_type is not NONE')
        return v


class IngestRequest(BaseModel):
    """Ingestion Request"""
    kb_id: str
    doc_id: str
    file_path: str
    chunking: ChunkingConfig = ChunkingConfig()
    graph: GraphConfig = GraphConfig()
    graph_store: str = "neo4j"  # "neo4j" or "fuseki"
    enable_text_cleaning: bool = False  # Remove bullets, numbers, etc.
    enable_subject_restoration: bool = True  # Restore omitted subjects in Korean text
    enable_inference: bool = False  # Rule-based relationship inference
    extraction_examples_yaml: Optional[str] = None
    custom_prompt: Optional[str] = None
    enable_entity_normalization: bool = False  # Merge similar entities
    normalization_algorithm: str = "embedding"  # embedding | string | llm
    normalization_threshold: float = 0.85
    enable_normalization_confirmation: bool = False  # User review before applying
    enable_entity_typing: bool = False  # Opt-in ingestion-time entity type classification (rdf:type)
    callback_url: Optional[str] = None
    sampling_size: Optional[int] = None # For Doc2Graph Dictionary (Phase 1)
    entity_dictionary: Optional[Dict[str, Any]] = None # Pre-computed dictionary
    # Model configurations
    ingest_llm: Optional[Dict[str, Any]] = None
    chunk_grouping_llm: Optional[Dict[str, Any]] = None
    subject_restoration_llm: Optional[Dict[str, Any]] = None
    noun_extraction_llm: Optional[Dict[str, Any]] = None
    embedding_model: Optional[Dict[str, Any]] = None
    # KB 스키마 매핑 (docs/design/schema/design-schema-mismatch.md §5) — backend 가 규칙·어휘를 실어 보낸다
    schema_rules: Optional[List[Dict[str, Any]]] = None
    schema_vocab: Optional[Dict[str, Any]] = None
    replace_existing: bool = False  # 재정규화·다시 올리기: 추출 성공 후 같은 doc_id 의 기존 데이터를 지우고 삽입


async def _delete_doc_data(kb_id: str, doc_id: str, graph_store: str, has_graph: bool = True) -> None:
    """같은 문서의 이전 청크·트리플을 지운다. 벡터 전용 KB(has_graph=False)는 그래프 DB 를 부르지 않는다."""
    print(f"[Ingest] replace_existing: deleting previous data for doc {doc_id}")
    await milvus_connector.delete_by_doc_id(kb_id, doc_id)
    if not has_graph:
        return
    if graph_store == "fuseki":
        await fuseki_connector.delete_by_doc_id(kb_id, doc_id)
    else:
        await neo4j_connector.delete_by_doc_id(kb_id, doc_id)


async def _delete_existing_doc_data(request: "IngestRequest") -> None:
    await _delete_doc_data(request.kb_id, request.doc_id, request.graph_store,
                           has_graph=request.graph.extractor_type != GraphExtractorType.NONE)


def _cancel_active_jobs(kb_id: str, doc_id: str) -> None:
    """같은 문서를 다시 올리면 아직 저장 전인 이전 작업을 멈춘다 — 늦게 끝난 옛 작업이 옛 청크를 다시 넣지 않게."""
    for jid, job in jobs.items():
        if (job.get("kb_id") == kb_id and job.get("doc_id") == doc_id
                and job["status"] in (JobStatus.PENDING, JobStatus.PROCESSING)):
            job["status"] = JobStatus.CANCELLED
            job["updated_at"] = datetime.utcnow().isoformat()
            print(f"[Ingest] Job {jid} superseded by re-upload of doc {doc_id}")


class IngestResponse(BaseModel):
    """Ingestion Response"""
    job_id: str
    status: JobStatus
    message: str


class JobStatusResponse(BaseModel):
    """Job Status Response"""
    job_id: str
    status: JobStatus
    kb_id: str
    doc_id: str
    created_at: str
    updated_at: str
    progress: Optional[int] = None
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None


async def send_pipeline_status(callback_url: str, job_id: str, doc_id: str, kb_id: str, status: str,
                               progress: Optional[int] = None, error: Optional[str] = None):
    """Helper to send granular pipeline status to backend"""
    if not callback_url: return
    import asyncio
    import httpx
    from app.core.platform_auth import service_headers

    # ✅ COMPLETED/FAILED 상태에 따라 overall status 결정
    overall_status = {"COMPLETED": "completed", "FAILED": "failed"}.get(status, "processing")
    payload = {"job_id": job_id, "doc_id": doc_id, "kb_id": kb_id, "status": overall_status,
               "pipeline_status": status, "progress": progress, "error": error}
    # 최종 상태(COMPLETED/FAILED)는 놓치면 문서가 '처리 중'으로 영구히 남는다 (2026-11-15: 백엔드가 잠시 바쁠 때
    # httpx 기본 타임아웃 5초에 걸려 유실). 타임아웃을 늘리고 최종 상태만 재시도한다.
    attempts = 4 if status in ("COMPLETED", "FAILED") else 1
    for i in range(attempts):
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                r = await client.post(callback_url, headers=service_headers(), json=payload)
            if r.status_code < 500:
                return
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = repr(e)
        if i + 1 < attempts:
            await asyncio.sleep(2 ** i * 3)
    print(f"[Callback] Failed to send status {status} after {attempts} attempt(s): {last}")


async def process_ingest_job(job_id: str, request: IngestRequest):
    """Process ingestion job in background"""
    try:
        if jobs[job_id]["status"] == JobStatus.CANCELLED:      # 시작 전에 취소됨 (다시 올리기 등)
            return
        print(f"[IngestJob] Starting job {job_id} for doc {request.doc_id}")
        jobs[job_id]["status"] = JobStatus.PROCESSING
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()
        
        if _is_structured_file(request.file_path):
            # ---- Structured path (Phase 1 MVP): deterministic field->triple mapping ----
            # See docs/design/schema/design-structured-json-yaml-ontology.md SS3/4/5/8/11/12.
            # Skips read_text_file/restore_subjects/ingest_pipeline.process entirely.
            # StructuredExtractor.extract() returns the SAME result shape
            # ({nodes, embeddings, triples, node_count, triple_count, stats}) so the
            # persistence code below (Milvus insert_chunks + Fuseki/Neo4j insert_triples)
            # is reused unchanged for both text and structured documents.
            if not _is_model_configured(request.embedding_model):
                raise ValueError("Embedding model is not configured.")

            print(f"[IngestJob] Structured file detected: {request.file_path}")
            from app.core.structured_extractor import StructuredExtractor

            embed_model = ingest_pipeline._get_embedding_model(request.embedding_model)
            result = await StructuredExtractor().extract(
                file_path=request.file_path,
                kb_id=request.kb_id,
                doc_id=request.doc_id,
                embed_model=embed_model,
                schema_rules=request.schema_rules,
                schema_vocab=request.schema_vocab,
            )
            print(f"[IngestJob] Structured extraction: {result['node_count']} chunks, {result['triple_count']} triples")
            if request.replace_existing:
                # 재정규화: 추출 성공 후, 엔티티 해석 전에 기존 데이터를 지운다
                # (해석이 같은 문서의 이전 데이터와 매칭해 identity 를 바꾸는 것 방지)
                await _delete_existing_doc_data(request)
            await _apply_entity_resolution(result, request.kb_id, request.graph_store, "IngestJob")
            jobs[job_id]["progress"] = 10
        else:
            # ---- Text path (unchanged) ----
            # 1. Read file (PDF or Text)
            from app.utils.file_utils import read_text_file
            text = await read_text_file(request.file_path)

            if not text:
                raise ValueError(f"Could not read content from {request.file_path}")

            print(f"[IngestJob] Read file: {len(text)} chars")

            # Validate required model settings before running pipeline steps.
            if not _is_model_configured(request.embedding_model):
                raise ValueError("Embedding model is not configured.")
            if request.chunking.strategy == ChunkingStrategy.CONTEXT_AWARE and not _is_model_configured(request.chunk_grouping_llm):
                raise ValueError("Chunk Grouping model is not configured for context-aware chunking.")
            if request.graph.extractor_type != GraphExtractorType.NONE and not _is_model_configured(request.ingest_llm):
                raise ValueError("Graph Triple Extraction model is not configured.")
            if request.enable_subject_restoration and not _is_model_configured(request.subject_restoration_llm):
                raise ValueError("Subject Restoration model is not configured.")
            if request.enable_entity_normalization and request.graph.extractor_type != GraphExtractorType.NONE and not _is_model_configured(request.noun_extraction_llm):
                raise ValueError("Noun Extraction model is not configured.")

            # 1.5 Subject Restoration (Optional)
            if request.enable_subject_restoration:
                from app.core.subject_restoration import restore_subjects
                text = await restore_subjects(text, llm_config=request.subject_restoration_llm)
                print(f"[IngestJob] Subject restoration applied: {len(text)} chars")

            jobs[job_id]["progress"] = 10


            # 2. Prepare configs
            chunking_config = {
                "chunk_size": request.chunking.chunk_size,
                "chunk_overlap": request.chunking.chunk_overlap,
                "window_size": request.chunking.window_size,
                "chunk_sizes": request.chunking.chunk_sizes,
                "buffer_size": request.chunking.buffer_size,
                "breakpoint_threshold": request.chunking.breakpoint_threshold,
            }

            graph_config = {
                "max_paths_per_chunk": request.graph.max_paths_per_chunk,
                "max_triplets_per_chunk": request.graph.max_triplets_per_chunk,
                "num_workers": request.graph.num_workers,
                "allowed_entity_types": request.graph.allowed_entity_types,
                "allowed_relation_types": request.graph.allowed_relation_types,
            }

            # 3. Process with IngestPipeline (Now handles dictionary + chunks + triples in order)
            async def pipeline_callback(status):
                await send_pipeline_status(request.callback_url, job_id, request.doc_id, request.kb_id, status,
                                           progress=jobs[job_id].get("progress"))

            result = await ingest_pipeline.process(
                text=text,
                chunking_strategy=request.chunking.strategy,
                chunking_config=chunking_config,
                graph_extractor_type=request.graph.extractor_type,
                graph_config=graph_config,
                enable_text_cleaning=request.enable_text_cleaning,
                extraction_examples_yaml=request.extraction_examples_yaml,
                custom_prompt=request.custom_prompt,
                enable_entity_normalization=request.enable_entity_normalization,
                normalization_algorithm=request.normalization_algorithm,
                normalization_threshold=request.normalization_threshold,
                enable_entity_typing=request.enable_entity_typing,
                entity_dictionary=request.entity_dictionary,
                sampling_size=request.sampling_size,
                kb_id=request.kb_id,  # ✅ 추가
                doc_id=request.doc_id,  # ✅ 추가
                job_id=job_id,
                status_callback=pipeline_callback,
                # Model configurations
                ingest_llm=request.ingest_llm,
                chunk_grouping_llm=request.chunk_grouping_llm,
                noun_extraction_llm=request.noun_extraction_llm,
                embedding_model=request.embedding_model
            )

        if not result or jobs.get(job_id, {}).get("status") == JobStatus.CANCELLED:
            return
        
        # ✅ 임시 파일 저장: 메타데이터 (통계 정보)
        from app.utils.temp_storage import temp_storage
        await temp_storage.save_metadata(request.kb_id, request.doc_id, {
            "node_count": result["node_count"],
            "triple_count": result["triple_count"],
            "stats": result.get("stats", [])
        })
        
        jobs[job_id]["progress"] = 80
        if jobs[job_id]["status"] == JobStatus.CANCELLED:
             print(f"[IngestJob] Job {job_id} cancelled before saving.")
             return
        
        # ✅ STORING 상태 전송 (DB 저장 시작)
        await send_pipeline_status(request.callback_url, job_id, request.doc_id, request.kb_id, "STORING",
                                   progress=jobs[job_id].get("progress"))
        
        # 4.9 텍스트 문서: 단일 세그먼트 key 규칙을 predicate 에 적용
        if request.schema_rules and not _is_structured_file(request.file_path) and result.get("triples"):
            from app.core.schema_normalizer import apply_to_triples
            n_pred = apply_to_triples(result["triples"], request.schema_rules)
            if n_pred:
                result.setdefault("schema_report", {"applied": [], "auto": [], "merged": []})["applied"].append(
                    {"rule_id": None, "count": n_pred, "source": "predicate", "target": "rules"})

        # 4.91 텍스트 문서: 값에 붙은 연도를 진술 연도로 분리 (D4 Y1, 결정적 — 규칙 유무와 무관)
        if not _is_structured_file(request.file_path) and result.get("triples"):
            from app.core.schema_normalizer import apply_year_split
            n_year = sum(1 for t in result["triples"] if apply_year_split(t))
            if n_year:
                print(f"[IngestJob] 연도 분리 {n_year}건")

        # 4.95 재정규화(텍스트 문서): 추출이 성공한 뒤에 기존 데이터를 지운다 (실패 시 기존 데이터 유지)
        if request.replace_existing and not _is_structured_file(request.file_path):
            await _delete_existing_doc_data(request)

        # 5. Save (Milvus, Neo4j/Fuseki)
        print(f"[IngestJob] Saving to databases for doc {request.doc_id}...")
        
        # Milvus: 벡터 저장
        print(f"[IngestJob] Calling Milvus connector.insert_chunks...")


        
        # Milvus: 벡터 저장
        print(f"[IngestJob] Calling Milvus connector.insert_chunks...")
        # node_id를 포함하여 Fuseki의 source_node_id와 일치시킴
        chunks_data = [{
            "content": node.get_content(), 
            "metadata": node.metadata,
            "node_id": node.node_id  # LlamaIndex node_id 포함
        } for node in result["nodes"]]
        print(f"[IngestJob] Prepared {len(chunks_data)} chunks for Milvus")


        await milvus_connector.insert_chunks(
            request.kb_id,
            request.doc_id,
            chunks_data,
            result["embeddings"]
        )
        
        jobs[job_id]["progress"] = 90
        
        # Graph: Save triples (Neo4j or Fuseki) - Optional storage
        if result["triples"]:
            # ✅ Save to File System for Frontend / Backend access
            from app.utils.temp_storage import temp_storage
            await temp_storage.save_triples(request.kb_id, request.doc_id, result["triples"])
            print(f"[IngestJob] Saved {len(result['triples'])} triples to file system.")

            # 구조화(JSON/YAML) 문서는 필드 방향이 의미를 가지므로 auto-inverse를 끈다.
            # (데이터 속성 리터럴에까지 역관계가 생겨 '456 --inverse_number--> p456'
            #  같은 잡음 트리플이 만들어지는 것을 방지)
            effective_generate_inverse = (
                request.graph.generate_inverse_relations
                and not _is_structured_file(request.file_path)
            )

            if request.graph_store == "fuseki":
                print(f"[IngestJob] Saving to Fuseki for doc {request.doc_id}...")
                await fuseki_connector.insert_triples(
                    request.kb_id,
                    request.doc_id,
                    result["triples"],
                    generate_inverse=effective_generate_inverse
                )
            else:
                # Default to Neo4j
                print(f"[IngestJob] Saving to Neo4j for doc {request.doc_id}...")
                await neo4j_connector.insert_triples(
                    request.kb_id,
                    request.doc_id,
                    result["triples"],
                    generate_inverse=effective_generate_inverse
                )
        
        jobs[job_id]["progress"] = 100
        jobs[job_id]["status"] = JobStatus.COMPLETED
        
        # Generate inferred relations (Post-loading)
        inference_count = 0
        if request.enable_inference and result["triples"]:
            if request.graph_store == "neo4j":
                print(f"[IngestJob] Running Neo4j inference engine for KB {request.kb_id}...")
                try:
                    from app.core.inference_engine import inference_engine
                    inference_count = await inference_engine.run_inference(
                        kb_id=request.kb_id,
                        doc_id=request.doc_id
                    )
                    print(f"[IngestJob] Neo4j Inference created {inference_count} new relations")
                except Exception as e:
                    print(f"[IngestJob] Neo4j Inference error: {e}")
            elif request.graph_store == "fuseki":
                print(f"[IngestJob] Running Fuseki inference engine for KB {request.kb_id}...")
                try:
                    from app.core.fuseki_inference_engine import fuseki_inference_engine
                    inference_count = await fuseki_inference_engine.run_inference(
                        kb_id=request.kb_id,
                        doc_id=request.doc_id
                    )
                    print(f"[IngestJob] Fuseki Inference applied {inference_count} rules")
                except Exception as e:
                    print(f"[IngestJob] Fuseki Inference error: {e}")

        
        jobs[job_id]["result"] = {
            "node_count": result["node_count"],
            "triple_count": result["triple_count"],
            "inference_count": inference_count,
            "schema_report": result.get("schema_report"),
        }
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()
        print(f"[IngestJob] ✅ Job {job_id} COMPLETED for doc {request.doc_id}")
        
        # ✅ COMPLETED 상태 전송 (완료)
        await send_pipeline_status(request.callback_url, job_id, request.doc_id, request.kb_id, "COMPLETED",
                                   progress=jobs[job_id].get("progress"))


        
        # 6. Call callback (Optional)
        # 잡은 이미 COMPLETED 이고 데이터도 저장 완료됨. 콜백 POST 실패가
        # 전체 except 로 전파돼 성공한 잡을 FAILED 로 뒤집지 않도록 개별 보호한다.
        if request.callback_url:
            try:
                import httpx
                from app.core.platform_auth import service_headers
                async with httpx.AsyncClient() as client:
                    await client.post(request.callback_url, headers=service_headers(), json={
                        "job_id": job_id,
                        "doc_id": request.doc_id,
                        "kb_id": request.kb_id,
                        "status": "completed",
                        "result": jobs[job_id]["result"],
                    })
            except Exception as cb_err:
                print(f"[IngestJob] ⚠️ 완료 콜백 전송 실패(잡은 COMPLETED 유지): {cb_err}", flush=True)

    except Exception as e:
        import traceback
        print(f"[IngestJob] ❌ Job {job_id} FAILED: {e}")
        traceback.print_exc()
        jobs[job_id]["status"] = JobStatus.FAILED
        jobs[job_id]["error"] = _format_model_error_message(str(e))
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()
        try:
            await send_pipeline_status(request.callback_url, job_id, request.doc_id, request.kb_id, "FAILED",
                                       progress=jobs[job_id].get("progress"), error=jobs[job_id]["error"])
        except Exception as _cb_e:
            print(f"[IngestJob] 실패 콜백 전송 실패: {_cb_e}")



@router.post("/ingest", response_model=IngestResponse)
async def create_ingest_job(
    request: IngestRequest,
    background_tasks: BackgroundTasks
):
    """Create an ingestion job"""
    if request.replace_existing:
        _cancel_active_jobs(request.kb_id, request.doc_id)
    job_id = str(uuid.uuid4())
    
    # Register job
    jobs[job_id] = {
        "job_id": job_id,
        "status": JobStatus.PENDING,
        "kb_id": request.kb_id,
        "doc_id": request.doc_id,
        "created_at": datetime.utcnow().isoformat(),
        "updated_at": datetime.utcnow().isoformat(),
        "progress": 0,
        "result": None,
        "error": None,
    }
    
    # Add background task
    background_tasks.add_task(process_ingest_job, job_id, request)
    
    return IngestResponse(
        job_id=job_id,
        status=jobs[job_id]["status"],
        message="Ingest job created successfully",
    )


class ReplayRequest(BaseModel):
    """트리플 리플레이: 저장된 추출 트리플(raw 사본)에 KB 규칙을 적용해 문서 그래프만 교체.
    LLM 재호출·재청킹·재임베딩 없음 → 청크 근거(source_node_id) 유지, 멱등.
    (docs/design/schema/design-graph-promotion.md §3(c) L1)"""
    kb_id: str
    doc_id: str
    graph_store: str = "fuseki"
    schema_rules: Optional[List[Dict[str, Any]]] = None
    generate_inverse: bool = False


@router.post("/replay")
async def replay_triples(request: ReplayRequest):
    import json as _json
    import os as _os
    import shutil as _shutil
    from app.utils.temp_storage import temp_storage
    from app.core.schema_normalizer import apply_rules_to_triples

    cur_path = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.json")
    raw_path = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.raw.json")
    if not _os.path.exists(raw_path):
        if not _os.path.exists(cur_path):
            raise HTTPException(status_code=404, detail=f"저장된 트리플이 없음: {request.doc_id}")
        _shutil.copyfile(cur_path, raw_path)   # 최초 1회 불변 사본
    with open(raw_path, encoding="utf-8") as f:
        raw = _json.load(f)
    triples, report = apply_rules_to_triples(raw, request.schema_rules, request.doc_id)

    if request.graph_store == "fuseki":
        await fuseki_connector.delete_by_doc_id(request.kb_id, request.doc_id)
        inserted = await fuseki_connector.insert_triples(
            request.kb_id, request.doc_id, triples, generate_inverse=request.generate_inverse)
    else:
        await neo4j_connector.delete_by_doc_id(request.kb_id, request.doc_id)
        inserted = await neo4j_connector.insert_triples(
            request.kb_id, request.doc_id, triples, generate_inverse=request.generate_inverse)
    await temp_storage.save_triples(request.kb_id, request.doc_id, triples)
    print(f"[Replay] doc {request.doc_id}: {report}")
    return {"doc_id": request.doc_id, "inserted": inserted, **report}


class ReextractRequest(BaseModel):
    """스키마 기준 재추출 (승격 L2): 저장된 청크를 확정 스키마 프롬프트로 다시 추출해 그래프 교체.
    직전 raw 트리플은 _triples.raw.prev.json 으로 백업 (되돌리기용)."""
    kb_id: str
    doc_id: str
    graph_store: str = "fuseki"
    schema_spec: Dict[str, Any]
    llm: Dict[str, Any]
    schema_rules: Optional[List[Dict[str, Any]]] = None


@router.post("/reextract")
async def reextract(request: ReextractRequest):
    import json as _json
    import os as _os
    import shutil as _shutil
    from app.utils.temp_storage import temp_storage
    from app.core.schema_reextract import reextract_chunks
    from app.core.schema_normalizer import apply_rules_to_triples

    chunks_path = temp_storage._get_file_path(request.kb_id, request.doc_id, "_chunks.json")
    if not _os.path.exists(chunks_path):
        raise HTTPException(status_code=404, detail=f"저장된 청크가 없음: {request.doc_id}")
    with open(chunks_path, encoding="utf-8") as f:
        chunks = _json.load(f)
    triples, stats = await reextract_chunks(chunks, request.schema_spec, request.llm, request.schema_rules)
    if not triples:
        raise HTTPException(status_code=422, detail=f"재추출 결과가 비어 있음 (기존 그래프 유지): {stats}")

    cur = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.json")
    raw = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.raw.json")
    prev = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.raw.prev.json")
    if not _os.path.exists(raw) and _os.path.exists(cur):
        _shutil.copyfile(cur, raw)
    if _os.path.exists(raw):
        _shutil.copyfile(raw, prev)          # 되돌리기용 직전 원본
    with open(raw, "w", encoding="utf-8") as f:
        _json.dump(triples, f, ensure_ascii=False)
    from app.core.grounding import save_ungrounded
    save_ungrounded(request.kb_id, request.doc_id, stats.get("ungrounded") or [])

    applied, report = apply_rules_to_triples(triples, request.schema_rules, request.doc_id)
    if request.graph_store == "fuseki":
        await fuseki_connector.delete_by_doc_id(request.kb_id, request.doc_id)
        await fuseki_connector.insert_triples(request.kb_id, request.doc_id, applied, generate_inverse=False)
    else:
        await neo4j_connector.delete_by_doc_id(request.kb_id, request.doc_id)
        await neo4j_connector.insert_triples(request.kb_id, request.doc_id, applied, generate_inverse=False)
    await temp_storage.save_triples(request.kb_id, request.doc_id, applied)
    print(f"[Reextract] doc {request.doc_id}: {stats} → {report}")
    return {"doc_id": request.doc_id, **stats, "after_rules": report["output"]}


class ReextractPreviewRequest(BaseModel):
    """재추출 미리보기: 지정한 청크만 (편집 중인) 스키마로 다시 추출해 결과만 돌려준다 — 저장·그래프 변경 없음."""
    kb_id: str
    doc_id: str
    node_ids: List[str]
    schema_spec: Dict[str, Any]
    llm: Dict[str, Any]
    schema_rules: Optional[List[Dict[str, Any]]] = None


@router.post("/reextract/preview")
async def reextract_preview(request: ReextractPreviewRequest):
    import json as _json
    import os as _os
    from app.utils.temp_storage import temp_storage
    from app.core.schema_reextract import reextract_chunks
    from app.core.schema_normalizer import apply_rules_to_triples

    chunks_path = temp_storage._get_file_path(request.kb_id, request.doc_id, "_chunks.json")
    if not _os.path.exists(chunks_path):
        raise HTTPException(status_code=404, detail=f"저장된 청크가 없음: {request.doc_id}")
    with open(chunks_path, encoding="utf-8") as f:
        chunks = _json.load(f)
    want = set(request.node_ids)
    chunks = [c for c in chunks if c.get("node_id") in want][:10]
    if not chunks:
        raise HTTPException(status_code=404, detail="해당 청크를 찾지 못했습니다")
    triples, stats = await reextract_chunks(chunks, request.schema_spec, request.llm, request.schema_rules)
    applied, report = apply_rules_to_triples(triples, request.schema_rules, request.doc_id)
    return {"doc_id": request.doc_id, "chunks": [c.get("node_id") for c in chunks], "triples": applied,
            "stats": stats, "after_rules": report}


class ReextractRevertRequest(BaseModel):
    kb_id: str
    doc_id: str
    graph_store: str = "fuseki"
    schema_rules: Optional[List[Dict[str, Any]]] = None


@router.post("/reextract/revert")
async def reextract_revert(request: ReextractRevertRequest):
    """재추출 되돌리기: 직전 raw 를 복원하고 리플레이."""
    import os as _os
    import shutil as _shutil
    from app.utils.temp_storage import temp_storage
    raw = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.raw.json")
    prev = temp_storage._get_file_path(request.kb_id, request.doc_id, "_triples.raw.prev.json")
    if not _os.path.exists(prev):
        raise HTTPException(status_code=404, detail="되돌릴 이전 추출 결과가 없음")
    _shutil.move(prev, raw)
    return await replay_triples(ReplayRequest(kb_id=request.kb_id, doc_id=request.doc_id,
                                              graph_store=request.graph_store, schema_rules=request.schema_rules))


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job_status(job_id: str):
    """Get job status"""
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = jobs[job_id]
    return JobStatusResponse(**job)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str):
    """Cancel job. Supports both official job_id and doc_id (for cleanup flows)."""
    target_job_id = None
    
    if job_id in jobs:
        target_job_id = job_id
    else:
        # Try to find by doc_id
        for jid, job in jobs.items():
            if job.get("doc_id") == job_id:
                target_job_id = jid
                break
    
    if not target_job_id:
        raise HTTPException(status_code=404, detail="Job not found")
    
    job = jobs[target_job_id]
    
    if job["status"] in [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED]:
         # Already finished, just return ok
         return {"message": f"Job already in state: {job['status']}", "job_id": target_job_id}
    
    jobs[target_job_id]["status"] = JobStatus.CANCELLED
    jobs[target_job_id]["updated_at"] = datetime.utcnow().isoformat()
    print(f"[Ingest] Job {target_job_id} (doc {job.get('doc_id')}) marked as CANCELLED")
    
    return {"message": "Job cancelled", "job_id": target_job_id}


@router.get("/jobs")
async def list_jobs(
    kb_id: Optional[str] = None,
    status: Optional[JobStatus] = None,
    limit: int = 50
):
    """List jobs"""
    result = []
    
    for job in jobs.values():
        if kb_id and job["kb_id"] != kb_id:
            continue
        if status and job["status"] != status:
            continue
        result.append(job)
        
        if len(result) >= limit:
            break
    
    return {"jobs": result, "total": len(result)}


# ============================================================
# Preview Endpoints (Two-Stage Ingestion)
# ============================================================

class PreviewRequest(BaseModel):
    """Preview Request - Extract only, no persistence"""
    kb_id: str
    doc_id: str
    file_path: str
    chunking: ChunkingConfig = ChunkingConfig()
    graph: GraphConfig = GraphConfig()
    graph_store: str = "neo4j"
    enable_text_cleaning: bool = False
    enable_subject_restoration: bool = True  # Restore omitted subjects in Korean text
    extraction_examples_yaml: Optional[str] = None
    custom_prompt: Optional[str] = None
    enable_entity_normalization: bool = False
    normalization_algorithm: str = "embedding"
    normalization_threshold: float = 0.85
    enable_normalization_confirmation: bool = False
    enable_entity_typing: bool = False  # Opt-in ingestion-time entity type classification (rdf:type)
    sampling_size: Optional[int] = None  # For Doc2Graph Dictionary (Phase 1)
    entity_dictionary: Optional[Dict[str, Any]] = None # Pre-computed dictionary
    callback_url: Optional[str] = None # For granular status updates
    replace_existing: bool = False  # 다시 올리기: 확정할 때 같은 doc_id 의 기존 데이터를 지우고 삽입
    # Model configurations
    ingest_llm: Optional[Dict[str, Any]] = None
    chunk_grouping_llm: Optional[Dict[str, Any]] = None
    subject_restoration_llm: Optional[Dict[str, Any]] = None
    noun_extraction_llm: Optional[Dict[str, Any]] = None
    embedding_model: Optional[Dict[str, Any]] = None


class PreviewResponse(BaseModel):
    """Preview Response"""
    preview_id: str
    kb_id: str
    doc_id: str
    node_count: int
    triples: List[Dict[str, Any]]
    stats: Optional[List[Dict[str, Any]]] = None
    message: str
    # [C안 Phase 2] 구조화 문서 + 승격된 KB일 때 정렬 제안(불일치 검토 UI 데이터 소스).
    # null이면 정렬 불필요(미승격/비구조화). has_mismatch=False면 검토 없이 확정 가능.
    alignment: Optional[Dict[str, Any]] = None


class ConfirmRequest(BaseModel):
    """Confirm Request - Save previewed data"""
    enable_inference: bool = False
    callback_url: Optional[str] = None
    # For crash recovery:
    kb_id: Optional[str] = None
    doc_id: Optional[str] = None
    # [C안 Phase 2] 정렬 검토 결정(항목별 merge/map/create). 미지정이면 matched만 자동 치환.
    alignment_decisions: Optional[Dict[str, Any]] = None


@router.post("/preview", response_model=PreviewResponse)
async def create_preview(request: PreviewRequest):
    """Extract triples from document without saving to database.
    Returns preview_id and extracted triples for user review.
    """
    preview_id = str(uuid.uuid4())
    alignment = None  # [C안 Phase 2] 구조화+승격 KB일 때만 채워짐

    try:
        print(f"[Preview] Starting preview {preview_id} for doc {request.doc_id}")

        if _is_structured_file(request.file_path):
            # ---- Structured path (Phase 1 MVP) ----
            # Same StructuredExtractor used by process_ingest_job; produces the same
            # result shape so the preview-cache/temp-storage code below (which reads
            # result["nodes"]/["embeddings"]/["triples"]/etc.) works unchanged.
            # NOTE (Phase 1 TODO): no alignment proposal is computed here (design SS10
            # `alignment` preview field is Phase 2 only) -- the preview is just the
            # deterministic extraction result, confirmed via the existing confirm flow.
            if not _is_model_configured(request.embedding_model):
                raise ValueError("Embedding model is not configured.")

            print(f"[Preview] Structured file detected: {request.file_path}")
            from app.core.structured_extractor import StructuredExtractor

            embed_model = ingest_pipeline._get_embedding_model(request.embedding_model)
            result = await StructuredExtractor().extract(
                file_path=request.file_path,
                kb_id=request.kb_id,
                doc_id=request.doc_id,
                embed_model=embed_model,
            )
            print(f"[Preview] Structured extraction: {result['node_count']} chunks, {result['triple_count']} triples")
            await _apply_entity_resolution(result, request.kb_id, request.graph_store, "Preview")

            # [C안 Phase 2] 승격된 KB면 기존 TBox와 정렬 제안 생성(불일치 검토용).
            from app.core.ontology_aligner import ontology_aligner
            tbox = ontology_aligner.load_existing_tbox(request.kb_id)
            if tbox["classes"] or tbox["properties"]:  # 비어있지 않으면 승격됨
                cand = ontology_aligner.candidates_from_triples(result["triples"])
                alignment = ontology_aligner.align(
                    cand["classes"], cand["properties"], tbox["classes"], tbox["properties"]
                )
                print(f"[Preview] Alignment: mismatch={alignment['has_mismatch']} "
                      f"disjoint={alignment['disjoint']} "
                      f"(classes new={len(alignment['classes']['new'])} similar={len(alignment['classes']['similar'])})")
        else:
            # ---- Text path (unchanged) ----
            # 1. Read file
            from app.utils.file_utils import read_text_file
            text = await read_text_file(request.file_path)

            if not text:
                raise ValueError(f"Original file not found at {request.file_path}")

            print(f"[Preview] Read file: {len(text)} chars")

            # 1.5 Subject Restoration (Optional)
            if request.enable_subject_restoration:
                from app.core.subject_restoration import restore_subjects
                text = await restore_subjects(text, llm_config=request.subject_restoration_llm)
                print(f"[Preview] Subject restoration applied: {len(text)} chars")

            # 2. Prepare configs
            chunking_config = {
                "chunk_size": request.chunking.chunk_size,
                "chunk_overlap": request.chunking.chunk_overlap,
                "window_size": request.chunking.window_size,
                "chunk_sizes": request.chunking.chunk_sizes,
                "buffer_size": request.chunking.buffer_size,
                "breakpoint_threshold": request.chunking.breakpoint_threshold,
            }

            graph_config = {
                "max_paths_per_chunk": request.graph.max_paths_per_chunk,
                "max_triplets_per_chunk": request.graph.max_triplets_per_chunk,
                "num_workers": request.graph.num_workers,
                "allowed_entity_types": request.graph.allowed_entity_types,
                "allowed_relation_types": request.graph.allowed_relation_types,
            }

            # 3. Process with IngestPipeline (Multi-phase: Dictionary -> Chunks -> Triples)
            async def pipeline_callback(status):
                await send_pipeline_status(request.callback_url, preview_id, request.doc_id, request.kb_id, status)

            result = await ingest_pipeline.process(
                text=text,
                chunking_strategy=request.chunking.strategy,
                chunking_config=chunking_config,
                graph_extractor_type=request.graph.extractor_type,
                graph_config=graph_config,
                enable_text_cleaning=request.enable_text_cleaning,
                extraction_examples_yaml=request.extraction_examples_yaml,
                custom_prompt=request.custom_prompt,
                enable_entity_normalization=request.enable_entity_normalization,
                normalization_algorithm=request.normalization_algorithm,
                normalization_threshold=request.normalization_threshold,
                enable_entity_typing=request.enable_entity_typing,
                entity_dictionary=request.entity_dictionary,
                sampling_size=request.sampling_size,
                kb_id=request.kb_id,  # ✅ 추가
                doc_id=request.doc_id,  # ✅ 추가
                status_callback=pipeline_callback,
                # Model configurations
                ingest_llm=request.ingest_llm,
                chunk_grouping_llm=request.chunk_grouping_llm,
                noun_extraction_llm=request.noun_extraction_llm,
                embedding_model=request.embedding_model
            )

        print(f"[Preview] Extracted {len(result['triples'])} triples, {result['node_count']} nodes")
        
        # 구조화 문서는 필드 방향이 의미를 가지므로 auto-inverse 억제(confirm 경로 포함).
        effective_generate_inverse = (
            request.graph.generate_inverse_relations
            and not _is_structured_file(request.file_path)
        )

        # 4. Cache result (NO persistence yet)
        preview_cache[preview_id] = {
            "preview_id": preview_id,
            "kb_id": request.kb_id,
            "doc_id": request.doc_id,
            "graph_store": request.graph_store,
            "replace_existing": request.replace_existing,
            "generate_inverse_relations": effective_generate_inverse,
            "nodes": result["nodes"],
            "embeddings": result["embeddings"],
            "triples": result["triples"],
            "node_count": result["node_count"],
            "triple_count": result["triple_count"],
            "created_at": datetime.utcnow().isoformat(),
            "normalization_suggestions": result.get("normalization_suggestions"),
            "enable_entity_normalization": request.enable_entity_normalization,
            "enable_normalization_confirmation": request.enable_normalization_confirmation,
            "alignment": alignment,  # [C안 Phase 2] confirm 시 decisions 적용에 사용
            "stats": result.get("stats"),
        }
        
        # ✅ Save to Temp Storage (Persistence for Recovery)
        from app.utils.temp_storage import temp_storage
        
        # Convert nodes to dicts for saving
        chunks_dict = [
            {
                "content": node.get_content(),
                "metadata": node.metadata, 
                "node_id": node.node_id
            } 
            for node in result["nodes"]
        ]
        
        await temp_storage.save_chunks(request.kb_id, request.doc_id, chunks_dict)
        await temp_storage.save_triples(request.kb_id, request.doc_id, result["triples"])
        await temp_storage.save_embeddings(request.kb_id, request.doc_id, result["embeddings"])
        # Save metadata including preview_id and graph_store settings for recovery
        await temp_storage.save_metadata(request.kb_id, request.doc_id, {
             "preview_id": preview_id,
             "node_count": result["node_count"],
             "triple_count": result["triple_count"],
             "graph_store": request.graph_store,
             "replace_existing": request.replace_existing,
             "generate_inverse_relations": request.graph.generate_inverse_relations
        })
        
        return PreviewResponse(
            preview_id=preview_id,
            kb_id=request.kb_id,
            doc_id=request.doc_id,
            node_count=result["node_count"],
            triples=result["triples"],
            stats=result.get("stats"),
            message=f"Preview generated. {result['node_count']} nodes, {len(result['triples'])} triples extracted.",
            alignment=alignment,
        )
        
    except Exception as e:
        import traceback
        print(f"[Preview] ❌ Preview failed: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=_format_model_error_message(str(e)))


@router.post("/confirm/{preview_id}")
async def confirm_preview(
    preview_id: str,
    request: ConfirmRequest,
    background_tasks: BackgroundTasks
):
    """Confirm and save previewed data to database."""
    
    # [Recovery Logic] If cache missed (e.g. restart), try to load from temp storage
    if preview_id not in preview_cache:
        if request.kb_id and request.doc_id:
            print(f"[Confirm] Cache miss for {preview_id}. Attempting recovery from disk for doc {request.doc_id}...")
            try:
                from app.utils.temp_storage import temp_storage
                from llama_index.core.schema import TextNode
                
                # Check if files exist
                triples_path = temp_storage.get_file_path(request.kb_id, request.doc_id, "triples.json")
                chunks_path = temp_storage.get_file_path(request.kb_id, request.doc_id, "chunks.json")
                embeddings_path = temp_storage.get_file_path(request.kb_id, request.doc_id, "embeddings.json")
                
                if triples_path.exists() and chunks_path.exists():
                    # Load all data using new methods
                    triples_data = await temp_storage.load_triples(request.kb_id, request.doc_id)
                    chunks_raw = await temp_storage.load_chunks(request.kb_id, request.doc_id)
                    embeddings_data = await temp_storage.load_embeddings(request.kb_id, request.doc_id)
                    metadata = await temp_storage.load_metadata(request.kb_id, request.doc_id)
                    
                    if not triples_data or not chunks_raw:
                        raise ValueError("Failed to load triples or chunks")
                    
                    # Reconstruct nodes
                    nodes = []
                    embeddings = embeddings_data or {}
                    
                    for c in chunks_raw:
                        # Reconstruct TextNode
                        node = TextNode(
                            text=c.get("content", ""),
                            id_=c.get("node_id") or c.get("id"),
                            metadata=c.get("metadata", {})
                        )
                        # Attach embedding if available
                        if node.node_id in embeddings:
                            node.embedding = embeddings[node.node_id]
                        nodes.append(node)
                    
                    # Get graph_store settings from metadata (with fallback)
                    graph_store = metadata.get("graph_store", "neo4j") if metadata else "neo4j"
                    generate_inverse = metadata.get("generate_inverse_relations", True) if metadata else True
                            
                    # Reconstruct Cache
                    preview_cache[preview_id] = {
                        "preview_id": preview_id,
                        "kb_id": request.kb_id,
                        "doc_id": request.doc_id,
                        "graph_store": graph_store,
                        "replace_existing": bool((metadata or {}).get("replace_existing")),
                        "generate_inverse_relations": generate_inverse,
                        "nodes": nodes,
                        "embeddings": embeddings, 
                        "triples": triples_data,
                        "node_count": len(nodes),
                        "triple_count": len(triples_data),
                        "created_at": datetime.utcnow().isoformat(),
                        "normalization_suggestions": None,
                        "enable_entity_normalization": False,
                        "enable_normalization_confirmation": False,
                        "stats": None
                    }
                    print(f"[Confirm] ✅ Successfully recovered preview data from disk ({len(nodes)} nodes, {len(triples_data)} triples, {len(embeddings)} embeddings).")
                else:
                    print(f"[Confirm] ❌ Recovery failed: Temp files not found (triples: {triples_path.exists()}, chunks: {chunks_path.exists()}).")
            except Exception as e:
                import traceback
                print(f"[Confirm] ❌ Recovery error: {e}")
                traceback.print_exc()
        
    if preview_id not in preview_cache:
        raise HTTPException(status_code=404, detail="Preview not found or expired (Logic: Server Restarted?)")
    
    cached = preview_cache[preview_id]
    
    # Create job for tracking
    job_id = str(uuid.uuid4())
    jobs[job_id] = {
        "job_id": job_id,
        "status": JobStatus.PENDING,
        "kb_id": cached["kb_id"],
        "doc_id": cached["doc_id"],
        "created_at": datetime.utcnow().isoformat(),
        "updated_at": datetime.utcnow().isoformat(),
        "progress": 0,
        "result": None,
        "error": None,
    }
    
    # Run save in background
    background_tasks.add_task(
        _save_preview_data,
        job_id,
        preview_id,
        request.enable_inference,
        request.callback_url,
        request.alignment_decisions,
    )
    
    return {
        "job_id": job_id,
        "preview_id": preview_id,
        "status": "saving",
        "message": "Preview data is being saved to database.",
    }


async def _save_preview_data(
    job_id: str,
    preview_id: str,
    enable_inference: bool,
    callback_url: Optional[str],
    alignment_decisions: Optional[Dict[str, Any]] = None,
):
    """Background task to save preview data"""
    try:
        jobs[job_id]["status"] = JobStatus.PROCESSING
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()

        cached = preview_cache.get(preview_id)
        if not cached:
            raise ValueError("Preview data not found")

        kb_id = cached["kb_id"]
        doc_id = cached["doc_id"]

        # [C안 Phase 2] 정렬 결정 적용: 후보 클래스/속성을 기존 TBox 이름으로 치환.
        # matched(정확 일치)는 자동 치환, decisions로 merge/map/create 오버라이드.
        # (파편화 방지 — 승격된 온톨로지에 새 문서를 정렬해 등록)
        alignment = cached.get("alignment")
        if alignment:
            from app.core.ontology_aligner import ontology_aligner
            rename_maps = ontology_aligner.build_rename_maps(alignment, alignment_decisions)
            n = ontology_aligner.apply_rename(cached["triples"], rename_maps)
            print(f"[Confirm] Applied alignment: {n} class/property renames "
                  f"(classes={rename_maps['classes']}, properties={rename_maps['properties']})")
        
        # [New] Send STORING status
        await send_pipeline_status(callback_url, job_id, doc_id, kb_id, "STORING",
                                   progress=jobs[job_id].get("progress"))
        
        if cached.get("replace_existing"):
            await _delete_doc_data(kb_id, doc_id, cached["graph_store"])

        # 1. Save to Milvus
        print(f"[Confirm] Saving {cached['node_count']} chunks to Milvus...")
        # [FIX] node_id 를 포함해야 Milvus chunk_id 가 그래프 reification 의 source_node_id 와
        # 일치한다. 누락하면 milvus_connector 가 {doc_id}_{i} 폴백 ID 를 써서 그래프-벡터
        # 조인이 깨진다(직접 인제스트 경로는 이미 node_id 포함).
        chunks_data = [{
            "content": node.get_content(),
            "metadata": node.metadata,
            "node_id": node.node_id,
        } for node in cached["nodes"]]
        await milvus_connector.insert_chunks(
            kb_id,
            doc_id,
            chunks_data,
            cached["embeddings"]
        )
        jobs[job_id]["progress"] = 50
        
        # 2. Save to Graph Store
        if cached["triples"]:
            if cached["graph_store"] == "fuseki":
                print(f"[Confirm] Saving {len(cached['triples'])} triples to Fuseki...")
                await fuseki_connector.insert_triples(
                    kb_id,
                    doc_id,
                    cached["triples"],
                    generate_inverse=cached["generate_inverse_relations"]
                )
            else:
                print(f"[Confirm] Saving {len(cached['triples'])} triples to Neo4j...")
                await neo4j_connector.insert_triples(
                    kb_id,
                    doc_id,
                    cached["triples"],
                    generate_inverse=cached["generate_inverse_relations"]
                )
        
        jobs[job_id]["progress"] = 90
        
        # 3. Run inference if enabled
        inference_count = 0
        if enable_inference and cached["triples"]:
            if cached["graph_store"] == "neo4j":
                from app.core.inference_engine import inference_engine
                inference_count = await inference_engine.run_inference(kb_id, doc_id)
            elif cached["graph_store"] == "fuseki":
                from app.core.fuseki_inference_engine import fuseki_inference_engine
                inference_count = await fuseki_inference_engine.run_inference(kb_id, doc_id)
        
        jobs[job_id]["progress"] = 100
        jobs[job_id]["status"] = JobStatus.COMPLETED
        jobs[job_id]["result"] = {
            "node_count": cached["node_count"],
            "triple_count": cached["triple_count"],
            "inference_count": inference_count,
        }
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()
        
        # Cleanup preview cache
        del preview_cache[preview_id]
        
        print(f"[Confirm] ✅ Preview {preview_id} saved successfully")
        
        # ✅ COMPLETED 상태 전송 (완료)
        await send_pipeline_status(callback_url, job_id, doc_id, kb_id, "COMPLETED",
                                   progress=jobs[job_id].get("progress"))
        
        # Callback
        if callback_url:
            import httpx
            from app.core.platform_auth import service_headers
            async with httpx.AsyncClient() as client:
                await client.post(callback_url, headers=service_headers(), json={
                    "job_id": job_id,
                    "doc_id": doc_id,
                    "kb_id": kb_id,
                    "status": "completed",
                    "result": jobs[job_id]["result"],
                })
        
    except Exception as e:
        import traceback
        print(f"[Confirm] ❌ Save failed: {e}")
        traceback.print_exc()
        jobs[job_id]["status"] = JobStatus.FAILED
        jobs[job_id]["error"] = _format_model_error_message(str(e))
        jobs[job_id]["updated_at"] = datetime.utcnow().isoformat()
        try:
            await send_pipeline_status(callback_url, job_id, jobs[job_id].get("doc_id"), jobs[job_id].get("kb_id"),
                                       "FAILED", progress=jobs[job_id].get("progress"), error=jobs[job_id]["error"])
        except Exception as _cb_e:
            print(f"[Confirm] 실패 콜백 전송 실패: {_cb_e}")


@router.delete("/preview/{preview_id}")
async def discard_preview(preview_id: str):
    """Discard preview data without saving."""
    if preview_id not in preview_cache:
        raise HTTPException(status_code=404, detail="Preview not found or already discarded")
    
    cached = preview_cache[preview_id]
    del preview_cache[preview_id]
    
    print(f"[Discard] Preview {preview_id} discarded")
    
    return {
        "preview_id": preview_id,
        "kb_id": cached["kb_id"],
        "doc_id": cached["doc_id"],
        "message": "Preview discarded successfully.",
    }



# ============================================================
# Chunk Extract Endpoint (Extract Test Feature)
# ============================================================

class ChunkExtractRequest(BaseModel):
    """Chunk Extract Request - Extract triples from chunk text directly"""
    chunk_text: str
    extractor_type: str = "simple"  # simple | dynamic | schema
    max_paths_per_chunk: int = Field(default=10, ge=1, le=50)
    max_triplets_per_chunk: int = Field(default=20, ge=1, le=100)
    num_workers: int = Field(default=4, ge=1, le=16)
    generate_inverse_relations: bool = True
    extraction_examples_yaml: Optional[str] = None
    custom_prompt: Optional[str] = None


class ChunkExtractResponse(BaseModel):
    """Chunk Extract Response"""
    triples: List[Dict[str, Any]]
    triple_count: int
    message: str


@router.post("/extract-chunk", response_model=ChunkExtractResponse)
async def extract_from_chunk(request: ChunkExtractRequest):
    """Extract triples from a single chunk text without saving.
    
    This endpoint is used for testing extraction settings on a single chunk
    before applying them to full document ingestion.
    """
    try:
        print(f"[ExtractChunk] Starting extraction for chunk ({len(request.chunk_text)} chars)")
        
        # Map string extractor_type to enum
        extractor_type_map = {
            "simple": GraphExtractorType.SIMPLE,
            "dynamic": GraphExtractorType.DYNAMIC,
            "schema": GraphExtractorType.SCHEMA,
            "none": GraphExtractorType.NONE,
        }
        extractor_type = extractor_type_map.get(request.extractor_type, GraphExtractorType.SIMPLE)
        
        if extractor_type == GraphExtractorType.NONE:
            return ChunkExtractResponse(
                triples=[],
                triple_count=0,
                message="Extractor type is 'none', no extraction performed."
            )
        
        # Create a temporary node from chunk text
        from llama_index.core.schema import TextNode
        temp_node = TextNode(text=request.chunk_text, id_="temp_chunk")
        
        # Prepare graph config
        graph_config = {
            "max_paths_per_chunk": request.max_paths_per_chunk,
            "max_triplets_per_chunk": request.max_triplets_per_chunk,
            "num_workers": request.num_workers,
        }
        
        # Extract triples using pipeline
        triples = await ingest_pipeline.extract_graph(
            nodes=[temp_node],
            extractor_type=extractor_type,
            config=graph_config,
            extraction_examples_yaml=request.extraction_examples_yaml,
            custom_prompt=request.custom_prompt
        )
        
        # Generate inverse relations if requested
        if request.generate_inverse_relations and triples:
            inverse_triples = []
            inverse_mapping = {
                "스승": "제자", "제자": "스승",
                "부모": "자녀", "자녀": "부모",
                "선생": "학생", "학생": "선생",
                "상사": "부하", "부하": "상사",
            }
            for t in triples:
                pred = t.get("predicate", "")
                if pred in inverse_mapping:
                    inverse_triples.append({
                        "subject": t["object"],
                        "predicate": inverse_mapping[pred],
                        "object": t["subject"],
                        "source_node_id": t.get("source_node_id"),
                        "confidence": t.get("confidence", 0.7),
                        "is_inverse": True,
                    })
            triples.extend(inverse_triples)
        
        print(f"[ExtractChunk] Extracted {len(triples)} triples")
        
        return ChunkExtractResponse(
            triples=triples,
            triple_count=len(triples),
            message=f"Successfully extracted {len(triples)} triples from chunk."
        )
        
    except Exception as e:
        import traceback
        print(f"[ExtractChunk] ❌ Extraction failed: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=_format_model_error_message(str(e)))


# ============================================================
# Save Chunk Triples Endpoint
# ============================================================

class SaveChunkTriplesRequest(BaseModel):
    """Save Chunk Triples Request"""
    kb_id: str
    chunk_id: str
    triples: List[Dict[str, Any]]


class SaveChunkTriplesResponse(BaseModel):
    """Save Chunk Triples Response"""
    kb_id: str
    chunk_id: str
    triple_count: int
    message: str


@router.post("/save-chunk-triples", response_model=SaveChunkTriplesResponse)
async def save_chunk_triples(request: SaveChunkTriplesRequest):
    """Save selected triples from chunk extraction to the triple store.
    
    This endpoint allows users to selectively save triples that were extracted
    from a single chunk during the Extract Test feature.
    """
    try:
        print(f"[SaveChunkTriples] Saving {len(request.triples)} triples for chunk {request.chunk_id} in KB {request.kb_id}")
        
        # Format triples with chunk_id as source_node_id
        formatted_triples = []
        for triple in request.triples:
            formatted_triple = {
                "subject": triple.get("subject"),
                "predicate": triple.get("predicate"),
                "object": triple.get("object"),
                "source_node_id": request.chunk_id,  # Link triple to chunk
                "confidence": triple.get("confidence", 0.8),
            }
            formatted_triples.append(formatted_triple)
        
        # Try to save to Fuseki (default)
        try:
            # We need to query which graph backend the KB uses
            # For now, we'll try Fuseki first, then fall back to Neo4j
            print(f"[SaveChunkTriples] Attempting to save to Fuseki...")
            await fuseki_connector.insert_triples(
                kb_id=request.kb_id,
                doc_id=f"manual_{request.chunk_id}",  # Create a pseudo doc_id
                triples=formatted_triples,
                generate_inverse=False  # User already selected the triples they want
            )
            print(f"[SaveChunkTriples] ✅ Saved {len(formatted_triples)} triples to Fuseki")
            
        except Exception as fuseki_error:
            print(f"[SaveChunkTriples] Fuseki failed: {fuseki_error}, trying Neo4j...")
            try:
                await neo4j_connector.insert_triples(
                    kb_id=request.kb_id,
                    doc_id=f"manual_{request.chunk_id}",
                    triples=formatted_triples,
                    generate_inverse=False
                )
                print(f"[SaveChunkTriples] ✅ Saved {len(formatted_triples)} triples to Neo4j")
            except Exception as neo4j_error:
                print(f"[SaveChunkTriples] Both Fuseki and Neo4j failed")
                raise Exception(f"Failed to save to both backends. Fuseki: {fuseki_error}, Neo4j: {neo4j_error}")
        
        return SaveChunkTriplesResponse(
            kb_id=request.kb_id,
            chunk_id=request.chunk_id,
            triple_count=len(formatted_triples),
            message=f"Successfully saved {len(formatted_triples)} triples for chunk {request.chunk_id}"
        )
        
    except Exception as e:
        import traceback
        print(f"[SaveChunkTriples] ❌ Save failed: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=_format_model_error_message(str(e)))
