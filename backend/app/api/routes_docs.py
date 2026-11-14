"""Knowledge base management (admin): upload, list, delete, re-index, debug search."""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import date

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_domain, get_settings
from app.core.db import Document, User, get_db
from app.core.security import require_admin
from app.ingestion.loaders import SUPPORTED_EXTENSIONS
from app.ingestion.pipeline import ingest_directory, ingest_file
from app.retrieval.retriever import retrieve
from app.retrieval.vectorstore import get_store
from app.services import answer_cache

from .schemas import AdvisorAnswerRequest, SearchRequest

router = APIRouter(prefix="/api/documents", tags=["documents"])


def _safe_name(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1]
    name = re.sub(r"[^\w؀-ۿ.\- ]", "_", name).strip()
    if not name or name.startswith("."):
        raise HTTPException(400, "Invalid file name")
    return name


@router.get("")
def list_documents():
    store = get_store()
    return {"total_chunks": store.count(), "documents": store.list_sources()}


@router.get("/facets")
def facets():
    store = get_store()
    return {key: store.facet_values(key) for key in get_domain().metadata_filters}


@router.post("/upload")
async def upload(
    file: UploadFile = File(...),
    category: str = Form(""),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    s = get_settings()
    name = _safe_name(file.filename or "")
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(400, f"Unsupported type {ext}. Allowed: {sorted(SUPPORTED_EXTENSIONS)}")
    data = await file.read()
    if len(data) > s.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"File larger than {s.max_upload_mb}MB")
    dest = s.uploads_dir / name
    dest.write_bytes(data)
    meta = {"category": category} if category else None
    stats = await run_in_threadpool(ingest_file, dest, meta)
    doc = db.scalar(select(Document).where(Document.source == name)) or Document(source=name)
    doc.category, doc.pages, doc.chunks, doc.uploaded_by = category, stats["pages"], stats["chunks"], admin.id
    db.add(doc)
    db.commit()
    return stats


@router.delete("/{source}")
def delete(source: str, _: User = Depends(require_admin), db: Session = Depends(get_db)):
    get_store().delete_source(source)
    answer_cache.clear()
    doc = db.scalar(select(Document).where(Document.source == source))
    if doc:
        db.delete(doc)
        db.commit()
    return {"ok": True}


@router.post("/reindex")
async def reindex(_: User = Depends(require_admin)):
    """Wipe the collection and re-ingest data/raw + data/uploads."""
    s = get_settings()
    get_store().reset()
    res = await run_in_threadpool(ingest_directory, s.raw_docs_dir)
    res += await run_in_threadpool(ingest_directory, s.uploads_dir)
    return {"results": res, "total_chunks": get_store().count()}


ADVISOR_ANSWERS_FILE = "advisor-answers.json"


@router.get("/answers")
def list_advisor_answers(_: User = Depends(require_admin)):
    path = get_settings().uploads_dir / ADVISOR_ANSWERS_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


@router.post("/answers")
async def add_advisor_answer(body: AdvisorAnswerRequest, _: User = Depends(require_admin)):
    """Human-in-the-loop: an advisor answers a question the system refused, and the answer
    becomes a citable passage in the knowledge base (category "faq"). Stored as a JSON file in
    uploads/, so a full re-index restores it."""
    path = get_settings().uploads_dir / ADVISOR_ANSWERS_FILE
    items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    q, a = body.question.strip(), body.answer.strip()
    items = [i for i in items if i.get("title") != q]  # answering again replaces the old answer
    items.append({
        "title": q,
        "text": f"السؤال: {q}\nالجواب: {a}\n(إجابة مرشد أكاديمي، أضيفت بتاريخ {date.today().isoformat()})",
        "kind": "advisor_answer",
    })  # fmt: skip
    path.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
    stats = await run_in_threadpool(ingest_file, path, {"category": "faq"})
    return {"ok": True, "answers": len(items), **stats}


@router.post("/search")
def search(body: SearchRequest, _: User = Depends(require_admin)):
    """Debug endpoint: see exactly what the retriever returns (great for the demo)."""
    r = retrieve(body.query, filters=body.filters, top_k=body.top_k, use_rewrite=body.rewrite)
    return {
        "query": r.query,
        "rewritten": r.rewritten,
        "keywords": r.keywords,
        "confident": r.confident,
        "timings_ms": r.timings_ms,
        "hits": [asdict(h) for h in r.hits],
    }
