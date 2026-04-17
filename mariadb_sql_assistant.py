import os
import re
import json
import time
import pandas as pd
import streamlit as st
import sqlalchemy
from sqlalchemy import create_engine, text
import requests
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv(dotenv_path='.env')

# --- Config ---
DB_URL = os.getenv(
    "DATABASE_URL",
    f"mysql+pymysql://{os.getenv('DB_USER')}@{os.getenv('DB_HOST')}:{os.getenv('DB_PORT', '3306')}/{os.getenv('DB_NAME')}"
)

OPENROUTER_API_KEY = os.getenv('OPENROUTER_API_KEY')
OPENROUTER_API_URL = os.getenv("OPENROUTER_API_URL", "https://openrouter.ai/api/v1/chat/completions")

# --- DB ENGINE (cache_resource is designed for non-hashable objects) ---
@st.cache_resource
def get_engine():
    """Create and cache the SQLAlchemy engine (not hashable)."""
    return sqlalchemy.create_engine(DB_URL, pool_pre_ping=True)

# --- SCHEMA LOADER (cache_data only depends on text output, not engine) ---
@st.cache_data(ttl=300)
def get_schema():
    """Load schema text safely (engine is created inside, so no unhashable args)."""
    engine = get_engine()
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT table_name, column_name, data_type 
            FROM information_schema.columns 
            WHERE table_schema = DATABASE()
            ORDER BY table_name, ordinal_position
        """)).fetchall()
    schema = {}
    for table, col, dtype in rows:
        schema.setdefault(table, []).append(f"{col} ({dtype})")
    return "\n".join(f"{t}: {', '.join(cols)}" for t, cols in schema.items())


# --- LLM Callers ---
def call_openrouter(prompt, system="You are a SQL generator for MariaDB."):
    headers = {"Authorization": f"Bearer {OPENROUTER_API_KEY}", "Content-Type": "application/json"}
    data = {
        "model": os.getenv("OPENROUTER_MODEL", "openai/gpt-oss-20b:free"),
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "temperature": 0,
    }
    r = requests.post(OPENROUTER_API_URL, headers=headers, json=data, timeout=30, verify=False)
    r.raise_for_status()
    resp = r.json()
    return resp["choices"][0]["message"]["content"]

def get_sqlalchemy_engine():
    uri = DB_URL
    engine = create_engine(uri, pool_size=20, max_overflow=10)
    return engine

def execute_readonly(query, engine):
    """Execute a SELECT query safely."""
    with engine.connect() as conn:
        result = conn.execute(text(query))
        rows = [dict(r._mapping) for r in result]
    return rows

def is_sql_safe(query):
    """Basic check to block destructive SQL."""
    unsafe_keywords = ["INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "TRUNCATE"]
    return not any(word in query.upper() for word in unsafe_keywords)

def call_llm(prompt):
    if OPENROUTER_API_KEY:
        return call_openrouter(prompt)
    raise RuntimeError("No LLM API key set (OPENROUTER_API_KEY required).")

# --- Prompt Template ---
PROMPT_TEMPLATE = """
Convert the user question into a **safe SELECT SQL query** for MariaDB.
Rules:
- Only SELECT queries.
- No UPDATE/DELETE/DROP.
- Include LIMIT 100 if missing.
- Return JSON: {{ "sql": "...", "explanation": "..." }}

Schema:
{schema}

User question:
{question}
"""

# --- Safety ---
def safe_sql(sql):
    return not re.search(r"\b(drop|delete|update|insert|alter|truncate|create)\b", sql, re.I)

# --- Streamlit UI ---
st.set_page_config(page_title="SQL Assistant - VEERAPANDI", layout="wide")
st.title("🧠 Smart SQL Assistant")

engine = get_engine()
schema_text = get_schema()

question = st.text_area("Ask a question about your data:", placeholder="e.g. Show top 10 customers by total order value")

if st.button("Generate SQL") and question.strip():
    with st.spinner("Generating SQL..."):
        prompt = PROMPT_TEMPLATE.format(schema=schema_text, question=question)
        result = call_llm(prompt)

    try:
        obj = json.loads(result)
        sql = obj.get("sql", "")
        explanation = obj.get("explanation", "")
    except:
        sql_match = re.search(r"SELECT[\s\S]*?;", result)
        sql = sql_match.group(0) if sql_match else result
        explanation = "The LLM resport with AI models. developed by VEERAPANDI."

    st.subheader("Generated SQL")
    st.code(sql, language="sql")
    st.write(explanation)

    if safe_sql(sql):        
        try:
            with engine.connect() as conn:
                start = time.time()
                data = conn.execute(text(sql)).fetchall()
                elapsed = time.time() - start
                df = pd.DataFrame(data, columns=conn.execute(text(sql)).keys())
                st.success(f"Executed in {elapsed:.2f}s, rows: {len(df)}")
                st.dataframe(df)
                st.download_button("Download CSV", df.to_csv(index=False), "results.csv")
        except Exception as e:
            st.error(f"Execution error: {e}")
    else:
        st.error("⚠️ Dangerous SQL detected — blocked.")