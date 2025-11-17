from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Dict, Any, Optional
import uvicorn
import os
import json
import pandas as pd
from tabulate import tabulate
from dotenv import load_dotenv

# LangChain / LLMs
from langchain_core.prompts import ChatPromptTemplate
from langchain_community.utilities import SQLDatabase
from langchain_core.output_parsers import StrOutputParser
from langchain_core.runnables import RunnablePassthrough
from langchain_openai import ChatOpenAI
from langchain_huggingface import ChatHuggingFace, HuggingFaceEndpoint

# Elasticsearch
from elasticsearch import Elasticsearch
from sqlalchemy import text


load_dotenv()

app = FastAPI(
    title="Hackathon Chatbot API",
    description="Natural Language Query Tool for Elasticsearch & PostgreSQL",
    version="2.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------- Data connections ----------

# PostgreSQL via SQLDatabase
DB_URI = os.getenv(
    "POSTGRES_URI",
    "postgresql+psycopg2://postgres:postgres@localhost:5432/birthregn"
)
db = SQLDatabase.from_uri(DB_URI)

# Elasticsearch client (compatible with 6.x+)
ES_URL = os.getenv("ELASTIC_URL", "http://localhost:9200")
es = Elasticsearch(
    hosts=[ES_URL],
    http_auth=None,
    verify_certs=False,
    ssl_show_warn=False,
    request_timeout=30,
    max_retries=3,
    retry_on_timeout=True,
)


# ---------- Helper functions (PostgreSQL) ----------

def get_schema(_: Any) -> str:
    return db.get_table_info()


def run_query(query: str) -> str:
    return db.run(query)


def format_query_results(query_result: str) -> str:
    try:
        lines = query_result.strip().split("\n")
        if len(lines) < 2:
            return query_result
        headers = [col.strip() for col in lines[0].split('|')]
        data_rows = []
        for line in lines[1:]:
            if line.strip() and '|' in line:
                row = [cell.strip() for cell in line.split('|')]
                if len(row) == len(headers):
                    data_rows.append(row)
        if data_rows:
            df = pd.DataFrame(data_rows, columns=headers)
            return tabulate(df, headers='keys', tablefmt='simple', showindex=False)
        return query_result
    except Exception:
        return query_result


def parse_query_results_to_records(query_result: str):
    """Parse SQLDatabase.run string output into columns, rows, and list of dict records."""
    try:
        lines = query_result.strip().split("\n")
        if len(lines) < 2:
            return [], [], []
        columns = [col.strip() for col in lines[0].split('|')]
        rows = []
        for line in lines[1:]:
            if line.strip() and '|' in line:
                row = [cell.strip() for cell in line.split('|')]
                if len(row) == len(columns):
                    rows.append(row)
        records = [dict(zip(columns, row)) for row in rows]
        return columns, rows, records
    except Exception:
        return [], [], []


def get_llm(load_from_hugging_face: bool = False):
    if load_from_hugging_face:
        hf = HuggingFaceEndpoint(
            repo_id="Qwen/Qwen2.5-VL-7B-Instruct",
            task="text-generation",
            provider="hyperbolic",
        )
        return ChatHuggingFace(llm=hf)
    return ChatOpenAI(model=os.getenv("OPENAI_MODEL", "gpt-4"), temperature=0.0)


def write_PostgreSQL_query(llm):
    template = (
        """Based on the table schema below, write a PostgreSQL query that would answer the user's question:\n"
        "{schema}\n\n\n"
        "Question: {question}\n"
        "PostgreSQL Query:"""
    )
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "Given an input question, convert it to a PostgreSQL query. No pre-amble. "
                "Please do not return anything else apart from the PostgreSQL query, no prefix aur suffix quotes, no PostgreSQL keyword, nothing please",
            ),
            ("human", template),
        ]
    )
    return (
        RunnablePassthrough.assign(schema=get_schema)
        | prompt
        | llm
        | StrOutputParser()
    )


def answer_user_query_with_table(query: str, llm) -> str:
    sql_query = write_PostgreSQL_query(llm).invoke({"question": query})
    query_result = run_query(sql_query)
    formatted_result = format_query_results(query_result)
    return formatted_result


def fetch_postgres_records(question: str, llm):
    """Return raw columns and records from PostgreSQL for the given question."""
    sql_query = write_PostgreSQL_query(llm).invoke({"question": question})
    # Execute using SQLAlchemy directly to get proper columns and rows
    try:
        with db._engine.connect() as conn:  # type: ignore[attr-defined]
            result = conn.execute(text(sql_query))
            rows = result.fetchall()
            columns = list(result.keys())
            records = [dict(zip(columns, row)) for row in rows]
            return {"columns": columns, "rows": [list(r) for r in rows], "records": records, "sql": sql_query}
    except Exception:
        # Fallback to parsing string output if direct execution fails
        raw = run_query(sql_query)
        columns, rows, records = parse_query_results_to_records(raw)
        return {"columns": columns, "rows": rows, "records": records, "sql": sql_query}


# ---------- Helper functions (Elasticsearch) ----------

def get_elasticsearch_indices(es_client: Optional[Elasticsearch] = None):
    try:
        client = es_client or es
        indices = client.cat.indices(format='json')
        return [index['index'] for index in indices if not index['index'].startswith('.')]
    except Exception:
        return []


def get_elasticsearch_mapping(index_name: str) -> str:
    try:
        mapping = es.indices.get_mapping(index=index_name)
        return json.dumps(mapping, indent=2)
    except Exception:
        return ""


def write_elasticsearch_query(llm, index_name: str):
    template = (
        """Based on the Elasticsearch index mapping below, write an Elasticsearch query BODY that would answer the user's question.\n"
        "Index: {index_name}\n"
        "Mapping: {mapping}\n\n\n"
        "Question: {question}\n\n"
        "CRITICAL INSTRUCTIONS:\n"
        "- Return ONLY the Elasticsearch request BODY JSON (do NOT include the index path).\n"
        "- You MAY include 'size' and 'sort' inside the body if relevant.\n"
        "- ALWAYS prefix every field path with 'Data.' (e.g., Data.@timestamp, Data.address).\n"
        "- Use appropriate query types (match, term, range, bool, etc.).\n"
        "- If the user asks for the latest,most or some fields based add a sort on Data.@timestamp desc.\n"
        "Elasticsearch Body JSON (return only valid JSON):"""
    )
    prompt = ChatPromptTemplate.from_messages(
        [
            (
                "system",
                "Given an input question, convert it to an Elasticsearch REQUEST BODY in JSON format. "
                "Return only the body JSON (do not include the index URL). You may include size and sort. "
                "MANDATORY: Prefix all field names with 'Data.' everywhere in the body (queries, filters, sort, aggregations). "
                "Use appropriate Elasticsearch query types like match, term, range, bool, etc.",
            ),
            ("human", template),
        ]
    )
    return (
        RunnablePassthrough.assign(
            index_name=lambda x: index_name,
            mapping=lambda x: get_elasticsearch_mapping(index_name),
        )
        | prompt
        | llm
        | StrOutputParser()
    )


def run_elasticsearch_query(index_name: str, query_json: str):
    try:
        query_dict = json.loads(query_json)
        response = es.search(index=index_name, body=query_dict)
        return response
    except Exception as e:
        return {"error": str(e)}


def format_elasticsearch_results(es_response: Dict[str, Any]) -> str:
    try:
        if "error" in es_response:
            return f"Error: {es_response['error']}"
        hits = es_response.get('hits', {}).get('hits', [])
        if not hits:
            return "No results found."
        data_rows = []
        for hit in hits:
            source = hit.get('_source', {})
            data_rows.append(source)
        if data_rows:
            df = pd.DataFrame(data_rows)
            return tabulate(df, headers='keys', tablefmt='simple', showindex=False)
        return "No data to display."
    except Exception:
        return str(es_response)


def extract_elasticsearch_records(es_response: Dict[str, Any]):
    try:
        if "error" in es_response:
            return []
        hits = es_response.get('hits', {}).get('hits', [])
        return [hit.get('_source', {}) for hit in hits]
    except Exception:
        return []


def select_best_elasticsearch_index(query: str, llm) -> Optional[str]:
    try:
        indices = get_elasticsearch_indices()
        if not indices:
            return None
        normalized_query = query.lower()
        keyword_groups = {
            "property": ["property", "assessment", "pt", "unit", "ward"],
            "payment": ["payment", "receipt", "collection", "bill"],
            "water": ["water", "ws", "meter"],
            "sewerage": ["sewer", "sewerage", "sw"],
            "trade": ["trade", "tl", "license"],
            "finance": ["finance", "voucher", "bill"],
            "application": ["application", "apply", "workflow", "wf"],
            "chatbot": ["chatbot", "conversation", "message"],
        }
        penalty_tokens = ["backup", "_backup", "test", "-test", "_test", "demo", "tmp", "temp", "old", "bak"]
        def name_score(index_name: str) -> int:
            name_l = index_name.lower()
            score = 0
            for weight, (group, tokens) in enumerate(keyword_groups.items(), start=1):
                if any(tok in normalized_query for tok in tokens):
                    if any(tok in name_l for tok in tokens):
                        score += 10 * weight
            for token in set(normalized_query.replace("-", " ").replace("_", " ").split()):
                if token and token in name_l:
                    score += 2
            if any(p in name_l for p in penalty_tokens):
                score -= 8
            if len(index_name) < 26:
                score += 1
            return score
        scored = [(idx, name_score(idx)) for idx in indices]
        scored.sort(key=lambda x: x[1], reverse=True)
        if scored and (len(scored) == 1 or scored[0][1] - scored[1][1] >= 8):
            return scored[0][0]
        top_candidates = [idx for idx, _ in scored[:8]]
        def mapping_boost(index_name: str) -> int:
            try:
                raw = es.indices.get_mapping(index=index_name)
                raw_str = json.dumps(raw).lower()
                boost = 0
                for weight, (group, tokens) in enumerate(keyword_groups.items(), start=1):
                    if any(tok in normalized_query for tok in tokens):
                        if any(tok in raw_str for tok in tokens):
                            boost += 6 * weight
                return boost
            except Exception:
                return 0
        rescored = []
        for idx, base in scored:
            extra = mapping_boost(idx) if idx in top_candidates else 0
            rescored.append((idx, base + extra))
        rescored.sort(key=lambda x: x[1], reverse=True)
        if len(rescored) >= 2 and abs(rescored[0][1] - rescored[1][1]) <= 3:
            try:
                candidates = [i for i, _ in rescored[:5]]
                index_selection_template = (
                    "User Query: {query}\n\n"
                    "Candidates: {candidates}\n\n"
                    "Pick the single best index name from candidates only. Return the exact name."
                )
                prompt = ChatPromptTemplate.from_messages([
                    ("system", "Select the most relevant Elasticsearch index from the given candidates. Return only the exact name from the list."),
                    ("human", index_selection_template),
                ])
                chain = (
                    RunnablePassthrough.assign(candidates=lambda x: ", ".join(candidates))
                    | prompt
                    | llm
                    | StrOutputParser()
                )
                selected = chain.invoke({"query": query}).strip()
                if selected in candidates:
                    return selected
            except Exception:
                pass
        return rescored[0][0]
    except Exception:
        fallback = get_elasticsearch_indices()
        return fallback[0] if fallback else None


def answer_user_query_elasticsearch(query: str, llm, index_name: str) -> str:
    try:
        query_generator = write_elasticsearch_query(llm, index_name)
        es_query_json = query_generator.invoke({"question": query})
        es_response = run_elasticsearch_query(index_name, es_query_json)
        formatted_result = format_elasticsearch_results(es_response)
        return formatted_result
    except Exception as e:
        return f"Error querying Elasticsearch: {str(e)}"


def answer_user_query_unified(query: str, llm, data_source: str = "postgresql", index_name: Optional[str] = None) -> str:
    if data_source.lower() == "elasticsearch":
        if not index_name:
            index_name = select_best_elasticsearch_index(query, llm)
            if not index_name:
                return "No Elasticsearch indices found. Please specify an index name."
        return answer_user_query_elasticsearch(query, llm, index_name)
    return answer_user_query_with_table(query, llm)


# ---------- API models and endpoints ----------

class UnifiedQueryRequest(BaseModel):
    question: str
    data_source: Optional[str] = "postgresql"  # "postgresql" or "elasticsearch"
    index_name: Optional[str] = None
    use_hf: Optional[bool] = False


@app.get("/")
async def root():
    return {"message": "Hackathon Chatbot API is running!"}


@app.get("/health")
async def health_check():
    es_ok = False
    pg_ok = False
    try:
        info = es.info()
        es_ok = bool(info.get('version'))
    except Exception:
        es_ok = False
    try:
        _ = db.get_table_info()
        pg_ok = True
    except Exception:
        pg_ok = False
    return {
        "status": "healthy" if es_ok and pg_ok else "degraded",
        "elasticsearch": es_ok,
        "postgresql": pg_ok,
    }


@app.post("/unified/query")
async def unified_query(request: UnifiedQueryRequest) -> Dict[str, Any]:
    try:
        llm = get_llm(load_from_hugging_face=request.use_hf)
        answer = answer_user_query_unified(
            request.question,
            llm=llm,
            data_source=request.data_source,
            index_name=request.index_name,
        )
        # Build raw data payload from actual source
        if request.data_source.lower() == "elasticsearch":
            idx = request.index_name or select_best_elasticsearch_index(request.question, llm)
            data_payload: Dict[str, Any] = {"source": "elasticsearch", "index": idx, "records": []}
            if idx:
                es_query_json = write_elasticsearch_query(llm, idx).invoke({"question": request.question})
                es_response = run_elasticsearch_query(idx, es_query_json)
                try:
                    data_payload["query_body"] = json.loads(es_query_json) if isinstance(es_query_json, str) else es_query_json
                except Exception:
                    data_payload["query_body"] = es_query_json
                data_payload["records"] = extract_elasticsearch_records(es_response)
        else:
            pg = fetch_postgres_records(request.question, llm)
            data_payload = {"source": "postgresql", "columns": pg["columns"], "rows": pg["rows"], "records": pg["records"], "sql": pg["sql"]}
        return {"answer": answer, "data": data_payload}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Unified query error: {str(e)}")


if __name__ == "__main__":
    uvicorn.run(
        app, 
        host=os.getenv("API_HOST", "0.0.0.0"), 
        port=int(os.getenv("API_PORT", 8000)),
    )