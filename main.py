"""Kronbot 1.0 - chat with your own documents (RAG).

FastAPI + SQLite + Jinja + Gemini API.
Run locally:  pip install -r requirements.txt   then   python main.py
"""
import io
import json
import math
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from pypdf import PdfReader

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
# If you set GEMINI_API_KEY as an environment variable (Vercel > Settings >
# Environment Variables) it is used instead of the value below.
GEMINI_API_KEY = os.environ.get(
    "GEMINI_API_KEY", "AQ.Ab8RN6KgEcZpxtTFpCz5Ok7JAJjBPiMgTzjzK2593RRwAKfGxg"
)

APP_NAME = "Kronbot"
APP_VERSION = "1.0"
CHAT_MODEL = "gemini-2.5-flash"
EMBED_MODEL = "gemini-embedding-001"
EMBED_DIM = 768
API_BASE = "https://generativelanguage.googleapis.com/v1beta"

CHUNK_SIZE = 1000      # characters per passage
CHUNK_OVERLAP = 150
MAX_CHUNKS = 300       # per document
MAX_DOCS = 10          # per browser session
MAX_FILE_MB = 4        # Vercel rejects request bodies above ~4.5 MB
TOP_K = 6              # passages sent to Gemini per question
HISTORY_TURNS = 4      # earlier Q&A pairs sent for follow-up questions

BASE_DIR = Path(__file__).resolve().parent
# Vercel's disk is read-only except /tmp (and /tmp is temporary).
DB_PATH = Path("/tmp/kronbot.db") if os.environ.get("VERCEL") else BASE_DIR / "kronbot.db"

SYSTEM_PROMPT = (
    "You are Kronbot, an assistant that answers strictly from the user's uploaded documents. "
    "Use only the numbered excerpts in the latest message. After every claim, cite the excerpt "
    "number in square brackets, like [1] or [2][3]. If the excerpts do not contain the answer, "
    "say you could not find it in the sources and do not use outside knowledge. "
    "Reply in the language of the question. Be clear and direct, use short paragraphs or "
    "bullet points, and skip any preamble."
)

GENERAL_PROMPT = (
    "You are Kronbot, a helpful assistant. No documents are being used for this question, "
    "so answer from your general knowledge. Reply in the language of the question. "
    "Be clear and direct, and skip any preamble. If the user seems to be asking about "
    "their own file, tell them to add it under Sources and tick it."
)

# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
@contextmanager
def conn():
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def init_db():
    with conn() as con:
        con.executescript(
            """
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session TEXT NOT NULL,
                name TEXT NOT NULL,
                n_chunks INTEGER NOT NULL,
                created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                session TEXT NOT NULL,
                idx INTEGER NOT NULL,
                page INTEGER,
                text TEXT NOT NULL,
                embedding TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                sources TEXT,
                created REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_docs_session ON documents(session);
            CREATE INDEX IF NOT EXISTS idx_chunks_session ON chunks(session);
            CREATE INDEX IF NOT EXISTS idx_msgs_session ON messages(session);
            """
        )


init_db()

# ----------------------------------------------------------------------------
# Gemini helpers
# ----------------------------------------------------------------------------
def gemini(path: str, body: dict) -> dict:
    try:
        r = httpx.post(
            f"{API_BASE}/{path}",
            headers={"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"},
            json=body,
            timeout=90,
        )
    except httpx.HTTPError as e:
        raise HTTPException(502, f"Could not reach Gemini: {e}")
    if r.status_code != 200:
        try:
            msg = r.json()["error"]["message"]
        except Exception:
            msg = r.text[:200]
        raise HTTPException(502, f"Gemini error: {msg}")
    return r.json()


def normalize(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [round(x / n, 5) for x in v]


def dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def embed(texts: list[str], task: str) -> list[list[float]]:
    vectors: list[list[float]] = []
    for i in range(0, len(texts), 100):
        batch = texts[i : i + 100]
        data = gemini(
            f"models/{EMBED_MODEL}:batchEmbedContents",
            {
                "requests": [
                    {
                        "model": f"models/{EMBED_MODEL}",
                        "content": {"parts": [{"text": t}]},
                        "taskType": task,
                        "outputDimensionality": EMBED_DIM,
                    }
                    for t in batch
                ]
            },
        )
        vectors += [e["values"] for e in data["embeddings"]]
    return vectors


def reply_text(data: dict) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "no response")
        return f"Gemini could not answer this question ({reason})."
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts).strip() or "Gemini returned an empty answer. Try rephrasing."


# ----------------------------------------------------------------------------
# Document parsing
# ----------------------------------------------------------------------------
def extract_segments(name: str, data: bytes) -> list[tuple[int | None, str]]:
    """Returns [(page_number_or_None, text)]."""
    ext = name.lower().rsplit(".", 1)[-1] if "." in name else ""
    try:
        if ext == "pdf":
            reader = PdfReader(io.BytesIO(data))
            return [(i + 1, p.extract_text() or "") for i, p in enumerate(reader.pages)]
        if ext == "docx":
            from docx import Document

            doc = Document(io.BytesIO(data))
            return [(None, "\n".join(p.text for p in doc.paragraphs))]
        if ext in ("txt", "md", "csv"):
            return [(None, data.decode("utf-8", errors="ignore"))]
    except Exception as e:
        raise HTTPException(422, f"Could not read this file: {e}")
    raise HTTPException(400, "Unsupported file type. Use PDF, DOCX, TXT, MD or CSV.")


def chunk_text(text: str) -> list[str]:
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    chunks, start, n = [], 0, len(text)
    while start < n:
        end = min(start + CHUNK_SIZE, n)
        if end < n:
            cut = max(text.rfind("\n\n", start, end), text.rfind(". ", start, end))
            if cut > start + CHUNK_SIZE // 2:
                end = cut + 1
        piece = text[start:end].strip()
        if len(piece) >= 20:
            chunks.append(piece)
        if end >= n:
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return chunks


# ----------------------------------------------------------------------------
# App
# ----------------------------------------------------------------------------
app = FastAPI(title=APP_NAME)
app.mount(
    "/static",
    StaticFiles(directory=BASE_DIR / "public" / "static", check_dir=False),
    name="static",
)
templates = Jinja2Templates(directory=BASE_DIR / "templates")


def session_id(x_session: str | None) -> str:
    if not x_session or not re.fullmatch(r"[A-Za-z0-9-]{16,64}", x_session):
        raise HTTPException(400, "Missing or invalid session.")
    return x_session


class ChatIn(BaseModel):
    question: str
    doc_ids: list[int] | None = None


@app.get("/")
def home(request: Request):
    return templates.TemplateResponse(
        request,
        "index.html",
        {"app_name": APP_NAME, "version": APP_VERSION, "max_mb": MAX_FILE_MB},
    )


@app.get("/api/documents")
def list_documents(x_session: str = Header(None)):
    sid = session_id(x_session)
    with conn() as con:
        rows = con.execute(
            "SELECT id, name, n_chunks FROM documents WHERE session=? ORDER BY id", (sid,)
        ).fetchall()
    return [{"id": r["id"], "name": r["name"], "chunks": r["n_chunks"]} for r in rows]


@app.post("/api/upload")
def upload(file: UploadFile = File(...), x_session: str = Header(None)):
    sid = session_id(x_session)
    name = Path(file.filename or "document").name[:120]
    data = file.file.read()
    if len(data) > MAX_FILE_MB * 1024 * 1024:
        raise HTTPException(413, f"File is larger than {MAX_FILE_MB} MB.")

    with conn() as con:
        count = con.execute("SELECT COUNT(*) FROM documents WHERE session=?", (sid,)).fetchone()[0]
    if count >= MAX_DOCS:
        raise HTTPException(400, f"You can add up to {MAX_DOCS} documents. Remove one first.")

    pieces: list[tuple[int | None, str]] = []
    for page, text in extract_segments(name, data):
        pieces += [(page, c) for c in chunk_text(text)]
    if not pieces:
        raise HTTPException(422, "No readable text found. Scanned PDFs need OCR first.")
    pieces = pieces[:MAX_CHUNKS]

    vectors = embed([t for _, t in pieces], "RETRIEVAL_DOCUMENT")

    with conn() as con:
        cur = con.execute(
            "INSERT INTO documents(session, name, n_chunks, created) VALUES (?,?,?,?)",
            (sid, name, len(pieces), time.time()),
        )
        doc_id = cur.lastrowid
        con.executemany(
            "INSERT INTO chunks(doc_id, session, idx, page, text, embedding) VALUES (?,?,?,?,?,?)",
            [
                (doc_id, sid, i, page, text, json.dumps(normalize(vec)))
                for i, ((page, text), vec) in enumerate(zip(pieces, vectors))
            ],
        )
    return {"id": doc_id, "name": name, "chunks": len(pieces)}


@app.delete("/api/documents/{doc_id}")
def delete_document(doc_id: int, x_session: str = Header(None)):
    sid = session_id(x_session)
    with conn() as con:
        con.execute("DELETE FROM chunks WHERE doc_id=? AND session=?", (doc_id, sid))
        con.execute("DELETE FROM documents WHERE id=? AND session=?", (doc_id, sid))
    return {"ok": True}


@app.get("/api/history")
def history(x_session: str = Header(None)):
    sid = session_id(x_session)
    with conn() as con:
        rows = con.execute(
            "SELECT role, content, sources FROM messages WHERE session=? ORDER BY id", (sid,)
        ).fetchall()
    return [
        {"role": r["role"], "content": r["content"], "sources": json.loads(r["sources"] or "[]")}
        for r in rows
    ]


@app.delete("/api/history")
def clear_history(x_session: str = Header(None)):
    sid = session_id(x_session)
    with conn() as con:
        con.execute("DELETE FROM messages WHERE session=?", (sid,))
    return {"ok": True}


@app.post("/api/chat")
def chat(body: ChatIn, x_session: str = Header(None)):
    sid = session_id(x_session)
    question = body.question.strip()
    if not question:
        raise HTTPException(400, "Type a question first.")
    if len(question) > 2000:
        raise HTTPException(400, "Question is too long (max 2000 characters).")

    # doc_ids == []  -> no source ticked: general answer
    # doc_ids == None -> use all documents
    general = body.doc_ids is not None and len(body.doc_ids) == 0

    rows = []
    with conn() as con:
        if not general:
            sql = (
                "SELECT c.text, c.page, c.embedding, d.name FROM chunks c "
                "JOIN documents d ON d.id = c.doc_id WHERE c.session=?"
            )
            params: list = [sid]
            if body.doc_ids:
                sql += f" AND c.doc_id IN ({','.join('?' * len(body.doc_ids))})"
                params += body.doc_ids
            rows = con.execute(sql, params).fetchall()
        past = con.execute(
            "SELECT role, content FROM messages WHERE session=? ORDER BY id DESC LIMIT ?",
            (sid, HISTORY_TURNS * 2),
        ).fetchall()[::-1]

    if not rows:
        general = True  # no documents at all: fall back to a normal answer

    contents = []
    past = list(past)
    while past and past[0]["role"] != "user":
        past.pop(0)
    for m in past:
        contents.append(
            {"role": "user" if m["role"] == "user" else "model", "parts": [{"text": m["content"]}]}
        )

    sources: list[dict] = []
    if general:
        system = GENERAL_PROMPT
        contents.append({"role": "user", "parts": [{"text": question}]})
    else:
        system = SYSTEM_PROMPT
        query_vec = normalize(embed([question], "RETRIEVAL_QUERY")[0])
        top = sorted(rows, key=lambda r: dot(query_vec, json.loads(r["embedding"])), reverse=True)[:TOP_K]
        sources = [
            {"n": i, "doc": r["name"], "page": r["page"], "text": r["text"][:900]}
            for i, r in enumerate(top, 1)
        ]
        context = "\n\n".join(
            f"[{s['n']}] (source: {s['doc']}{', page ' + str(s['page']) if s['page'] else ''})\n{r['text']}"
            for s, r in zip(sources, top)
        )
        contents.append(
            {"role": "user", "parts": [{"text": f"Excerpts:\n\n{context}\n\nQuestion: {question}"}]}
        )

    data = gemini(
        f"models/{CHAT_MODEL}:generateContent",
        {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": {"temperature": 0.2 if not general else 0.7},
        },
    )
    answer = reply_text(data)

    with conn() as con:
        now = time.time()
        con.execute(
            "INSERT INTO messages(session, role, content, sources, created) VALUES (?,?,?,?,?)",
            (sid, "user", question, None, now),
        )
        con.execute(
            "INSERT INTO messages(session, role, content, sources, created) VALUES (?,?,?,?,?)",
            (sid, "assistant", answer, json.dumps(sources), now + 0.001),
        )
    return {"answer": answer, "sources": sources}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
