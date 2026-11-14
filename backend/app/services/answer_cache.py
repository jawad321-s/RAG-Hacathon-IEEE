"""Answer cache for repeated first-turn questions.

Students ask the same things over and over ("كم ساعة علم الحاسوب؟"). A cached answer is
returned instantly and spends no LLM quota. Safety rules:
- exact match on the *normalized* question (Arabic variants unified), never "similar" questions:
  "خطة 2017" and "خطة 2022" must not share an answer;
- only first-turn questions (no conversation history), only grounded answers (cited, not refused);
- the key includes filters, answer language and LLM model;
- the whole cache is cleared whenever the knowledge base changes.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta

from sqlalchemy import delete

from app.config import get_settings
from app.core.db import AnswerCache, init_db, new_session, utcnow
from app.ingestion.arabic import normalize_for_search

_ready = False


def _session():
    global _ready
    if not _ready:  # scripts (make reset) may run before the API ever created the tables
        init_db()
        _ready = True
    return new_session()


def make_key(question: str, filters: dict | None, lang: str) -> str:
    s = get_settings()
    q = re.sub(r"[^\w\s]", " ", normalize_for_search(question))
    q = " ".join(q.split())
    raw = json.dumps([q, sorted((filters or {}).items(), key=str), lang, s.llm_model], ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def get(key: str) -> dict | None:
    s = get_settings()
    if not s.answer_cache:
        return None
    db = _session()
    try:
        row = db.get(AnswerCache, key)
        if not row:
            return None
        created = row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=utcnow().tzinfo)
        if utcnow() - created > timedelta(hours=s.answer_cache_ttl_hours):
            db.delete(row)
            db.commit()
            return None
        row.hits += 1
        db.commit()
        return dict(row.payload)
    finally:
        db.close()


def put(key: str, question: str, payload: dict) -> None:
    if not get_settings().answer_cache:
        return
    db = _session()
    try:
        db.merge(AnswerCache(key=key, question=question[:500], payload=payload, hits=0, created_at=utcnow()))
        db.commit()
    finally:
        db.close()


def clear() -> None:
    db = _session()
    try:
        db.execute(delete(AnswerCache))
        db.commit()
    finally:
        db.close()
