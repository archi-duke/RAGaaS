import requests
from requests.auth import HTTPBasicAuth
from SPARQLWrapper import SPARQLWrapper, JSON, POST
from app.core import infra
from app.core.config import settings
import logging

logger = logging.getLogger(__name__)

class FusekiClient:
    def __init__(self):
        self.base_url = settings.FUSEKI_URL
        # Default credentials for Fuseki (admin/admin)
        self.auth = HTTPBasicAuth("admin", "admin")
        
    def _get_dataset_url(self, kb_id: str) -> str:
        """Get the dataset URL for a specific knowledge base."""
        # Sanitize kb_id to be URL safe for Fuseki dataset name
        safe_name = f"kb_{kb_id.replace('-', '_')}"
        return f"{self.base_url}/{safe_name}"

    def create_dataset(self, kb_id: str) -> bool:
        """Create a new dataset in Fuseki for the knowledge base."""
        safe_name = f"kb_{kb_id.replace('-', '_')}"
        
        # Check if dataset exists
        try:
            check_url = f"{self.base_url}/$/datasets/{safe_name}"
            response = requests.get(check_url, auth=self.auth, timeout=5)
            if response.status_code == 200:
                logger.info(f"Dataset {safe_name} already exists.")
                return True
        except Exception as e:
            logger.warning(f"Failed to check dataset existence: {e}")

        # Create dataset
        create_url = f"{self.base_url}/$/datasets"
        payload = {
            "dbName": safe_name,
            "dbType": "tdb2"
        }
        
        try:
            response = requests.post(create_url, data=payload, auth=self.auth, timeout=10)
            if response.status_code == 200:
                logger.info(f"Created Fuseki dataset: {safe_name}")
                return True
            else:
                logger.error(f"Failed to create dataset {safe_name}: {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error creating Fuseki dataset: {e}")
            return False

    def delete_dataset(self, kb_id: str) -> bool:
        """Delete the dataset for the knowledge base."""
        safe_name = f"kb_{kb_id.replace('-', '_')}"
        delete_url = f"{self.base_url}/$/datasets/{safe_name}"
        
        try:
            response = requests.delete(delete_url, auth=self.auth, timeout=10)
            if response.status_code == 200:
                logger.info(f"Deleted Fuseki dataset: {safe_name}")
                return True
            elif response.status_code == 404:
                return True # Already gone
            else:
                logger.error(f"Failed to delete dataset {safe_name}: {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error deleting Fuseki dataset: {e}")
            return False

    def insert_triples(self, kb_id: str, triples: list[str]) -> bool:
        """
        Insert N-Triples formatted strings into the dataset.
        triples: List of strings like '<http://ex/s> <http://ex/p> <http://ex/o> .'
        """
        if not triples:
            return True
            
        dataset_url = self._get_dataset_url(kb_id)
        update_url = f"{dataset_url}/update"
        
        # Construct SPARQL INSERT DATA query
        # Breaking into chunks to avoid massive requests
        chunk_size = 100
        for i in range(0, len(triples), chunk_size):
            chunk = triples[i:i + chunk_size]
            triples_str = "\n".join(chunk)
            
            sparql_query = f"""
            INSERT DATA {{
                {triples_str}
            }}
            """
            
            try:
                # Use SPARQLWrapper for cleaner query execution
                sparql = SPARQLWrapper(update_url)
                sparql.setCredentials("admin", "admin")
                sparql.setMethod(POST)
                sparql.setQuery(sparql_query)
                sparql.query()
            except Exception as e:
                logger.error(f"Error inserting triples into {kb_id}: {e}")
                return False
                
        return True

    QUERY_TIMEOUT = 60  # 초

    def query_sparql(self, kb_id: str, query: str) -> dict:
        """Execute a SPARQL SELECT query."""
        dataset_url = self._get_dataset_url(kb_id)
        query_url = f"{dataset_url}/query"

        if infra.is_down("fuseki"):
            return {}   # 이 요청에서 이미 응답 없음 — 조회마다 시간 한도까지 기다리지 않는다

        try:
            sparql = SPARQLWrapper(query_url)
            sparql.setCredentials("admin", "admin")
            sparql.setQuery(query)
            sparql.setReturnFormat(JSON)
            # 타임아웃 필수: 이 호출은 async 경로에서도 동기로 쓰인다. Fuseki 가 응답하지 않으면
            # 이벤트 루프 전체가 멈춘다 (2026-11-15 .115 장애 때 재추출 요청 하나로 백엔드 전체가 멈춤).
            sparql.setTimeout(self.QUERY_TIMEOUT)
            results = sparql.query().convert()
            return results
        except Exception as e:
            logger.error(f"Error executing SPARQL query on {kb_id}: {e}")
            kind = infra.network_kind(e)
            if kind:
                infra.note("fuseki", kind)   # 빈 결과로 바뀌어도 응답 없음은 사용자에게 알린다
            return {}

    def query_sparql_strict(self, kb_id: str, query: str, timeout: int = 20) -> dict:
        """query_sparql 과 같지만 실패·시간 초과를 예외로 올린다 (빈 결과로 숨기지 않음).

        외부 에이전트용 query_plan 처럼 '조건을 만족하는 엔티티 없음'과 '조회 실패'를 구분해야 하는 곳에서 쓴다.
        (2026-11-16: 근거 질의 하나가 간헐적으로 36~60초 걸려 시간 초과 → 빈 결과로 조용히 처리되던 문제)
        """
        dataset_url = self._get_dataset_url(kb_id)
        sparql = SPARQLWrapper(f"{dataset_url}/query")
        sparql.setCredentials("admin", "admin")
        sparql.setQuery(query)
        sparql.setReturnFormat(JSON)
        sparql.setTimeout(timeout)
        try:
            return sparql.query().convert()
        except Exception as e:
            kind = infra.network_kind(e)
            if kind:
                infra.note("fuseki", kind)
            raise

    def upload_file(self, kb_id: str, file_path: str, graph_uri: str, content_type: str = "text/turtle") -> bool:
        """Upload an RDF file to a specific named graph (replaces existing data)."""
        dataset_url = self._get_dataset_url(kb_id)
        # Use GSP endpoint with PUT to replace existing graph
        url = f"{dataset_url}/data?graph={graph_uri}"
        
        try:
            with open(file_path, "rb") as f:
                data = f.read()
            
            # Use PUT to replace existing graph data (not POST which appends)
            response = requests.put(
                url, 
                data=data, 
                headers={"Content-Type": content_type},
                auth=self.auth,
                timeout=60
            )
            
            if response.status_code in [200, 201, 204]:
                logger.info(f"Replaced {graph_uri} with {file_path}")
                return True
            else:
                logger.error(f"Failed to upload file: {response.status_code} {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error uploading file: {e}")
            return False

    def update_sparql(self, kb_id: str, update_query: str) -> bool:
        """Execute a SPARQL UPDATE query (INSERT/DELETE)."""
        dataset_url = self._get_dataset_url(kb_id)
        update_url = f"{dataset_url}/update"
        
        try:
            sparql = SPARQLWrapper(update_url)
            sparql.setCredentials("admin", "admin")
            sparql.setMethod(POST)
            sparql.setQuery(update_query)
            sparql.query()
            return True
        except Exception as e:
            logger.error(f"Error executing SPARQL update on {kb_id}: {e}")
            return False

    def drop_graph(self, kb_id: str, graph_uri: str) -> bool:
        """Drop a named graph (DELETE all triples in it)."""
        dataset_url = self._get_dataset_url(kb_id)
        update_url = f"{dataset_url}/update"
        
        try:
            drop_query = f"DROP SILENT GRAPH <{graph_uri}>"
            response = requests.post(
                update_url,
                data={'update': drop_query},
                auth=self.auth,
                timeout=30
            )
            
            if response.status_code == 200:
                logger.info(f"Dropped graph: {graph_uri}")
                return True
            else:
                logger.warning(f"Drop graph returned {response.status_code}: {response.text}")
                return False
        except Exception as e:
            logger.error(f"Error dropping graph {graph_uri}: {e}")
            return False

fuseki_client = FusekiClient()
