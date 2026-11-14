"""Chat endpoints: streaming (SSE) + non-streaming, conversation history, feedback."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_domain, get_settings
from app.core.db import Conversation, Feedback, Message, QueryLog, User, get_db, new_session
from app.core.security import chat_user, check_conversation_token, conversation_token, current_user, rate_limit, redact_pii
from app.generation.generator import answer, answer_stream
from app.generation.llm import LLMError
from app.services import answer_cache

from .schemas import ChatRequest, FeedbackRequest

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["chat"])


def _get_or_create_conversation(db: Session, conv_id: int | None, user: User | None, question: str, token: str | None = None) -> Conversation:
    if conv_id:
        conv = db.get(Conversation, conv_id)
        if not conv:
            raise HTTPException(404, "Conversation not found")
        owned = conv.user_id is not None and user is not None and conv.user_id == user.id
        if not owned and not (conv.user_id is None and check_conversation_token(conv.id, token)):
            raise HTTPException(404, "Conversation not found")
        return conv
    conv = Conversation(user_id=user.id if user else None, title=question[:60])
    db.add(conv)
    db.commit()
    return conv


def _scoped_filters(user: User | None, filters: dict | None) -> dict | None:
    """Apply RBAC from domain.yaml: users only retrieve chunks from categories they may see.
    Filtering happens inside the vector search, so forbidden text never reaches the LLM."""
    allowed = get_domain().allowed_categories(user.role if user else None)
    if allowed is None:
        return filters
    f = dict(filters or {})
    wanted = f.get("category")
    f["category"] = [wanted] if wanted in allowed else allowed
    return f


def _history(conv: Conversation) -> list[dict]:
    return [{"role": m.role, "content": m.content} for m in conv.messages][-6:]


def _log(user: User | None, conv_id: int, msg_id: int, question: str, done: dict, sources: list[dict]) -> None:
    s = get_settings()
    db = new_session()
    try:
        db.add(
            QueryLog(
                user_id=user.id if user else None,
                conversation_id=conv_id,
                message_id=msg_id,
                question=redact_pii(question),
                rewritten=redact_pii(done.get("rewritten_query", "")),
                refused=bool(done.get("refused")),
                n_sources=len(sources),
                top_score=float(sources[0]["score"]) if sources else 0.0,
                top_source=sources[0]["source"] if sources else "",
                model=done.get("model", ""),
                prompt_tokens=done.get("prompt_tokens", 0),
                completion_tokens=done.get("completion_tokens", 0),
                cost_usd=s.cost_usd(done.get("prompt_tokens", 0), done.get("completion_tokens", 0)),
                latency_ms=done.get("timings_ms", {}).get("total", 0),
            )
        )
        db.commit()
    finally:
        db.close()


def _cacheable(payload: dict) -> bool:
    return bool(payload.get("cited")) and not payload.get("refused")


def _save_assistant(conv_id: int, text: str, sources: list[dict]) -> int:
    db = new_session()
    try:
        msg = Message(conversation_id=conv_id, role="assistant", content=text, sources=sources)
        db.add(msg)
        db.commit()
        return msg.id
    finally:
        db.close()


@router.post("/chat", dependencies=[Depends(rate_limit)])
def chat(body: ChatRequest, user: User | None = Depends(chat_user), db: Session = Depends(get_db)):
    conv = _get_or_create_conversation(db, body.conversation_id, user, body.question, body.conversation_token)
    history = _history(conv)
    filters = _scoped_filters(user, body.filters)
    db.add(Message(conversation_id=conv.id, role="user", content=body.question))
    db.commit()
    conv_id, token = conv.id, conversation_token(conv.id)
    d = get_domain()
    lang = d.answer_lang(body.question)
    # Cache only first-turn questions: a follow-up ("وكم سعرها؟") means different things per conversation.
    key = answer_cache.make_key(body.question, filters, lang) if not history else None
    cached = answer_cache.get(key) if key else None

    if not body.stream:
        if cached:
            msg_id = _save_assistant(conv_id, cached["answer"], cached["sources"])
            done = {**cached, "cached": True, "model": "cache", "prompt_tokens": 0, "completion_tokens": 0, "timings_ms": {"total": 0}}
            _log(user, conv_id, msg_id, body.question, done, cached["sources"])
            return {**done, "conversation_id": conv_id, "conversation_token": token, "message_id": msg_id}
        try:
            a = answer(body.question, history, filters)
        except LLMError as exc:
            raise HTTPException(503, str(exc))
        sources = [s.__dict__ for s in a.sources]
        msg_id = _save_assistant(conv_id, a.answer, sources)
        payload = {**a.to_dict(), "rewritten_query": a.rewritten_query}
        _log(user, conv_id, msg_id, body.question, payload, sources)
        if key and _cacheable(payload):
            answer_cache.put(key, body.question, {k: payload[k] for k in ("answer", "sources", "cited", "refused", "rewritten_query", "unverified_numbers")})
        return {**a.to_dict(), "cached": False, "conversation_id": conv_id, "conversation_token": token, "message_id": msg_id}

    def replay_cached():
        """Same event sequence as a live answer, served from the cache."""
        yield {"type": "sources", "sources": cached["sources"], "rewritten_query": cached.get("rewritten_query", "")}
        yield {"type": "token", "text": cached["answer"]}
        if d.disclaimer_for(lang):
            yield {"type": "token", "text": f"\n\n> {d.disclaimer_for(lang)}"}
        yield {
            "type": "done", "answer": cached["answer"], "cited": cached["cited"], "refused": False, "cached": True,
            "unverified_numbers": cached.get("unverified_numbers", []), "model": "cache",
            "prompt_tokens": 0, "completion_tokens": 0, "timings_ms": {"total": 0},
        }  # fmt: skip

    def event_stream():
        sources: list[dict] = []
        rewritten = ""
        try:
            for ev in replay_cached() if cached else answer_stream(body.question, history, filters):
                if ev["type"] == "sources":
                    sources, rewritten = ev["sources"], ev.get("rewritten_query", "")
                    ev = {**ev, "conversation_id": conv_id, "conversation_token": token}
                if ev["type"] == "done":
                    ev["message_id"] = _save_assistant(conv_id, ev["answer"], sources)
                    _log(user, conv_id, ev["message_id"], body.question, {**ev, "rewritten_query": rewritten}, sources)
                    if key and not cached and _cacheable(ev):
                        answer_cache.put(key, body.question, {
                            "answer": ev["answer"], "sources": sources, "cited": ev["cited"], "refused": False,
                            "rewritten_query": rewritten, "unverified_numbers": ev.get("unverified_numbers", []),
                        })  # fmt: skip
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
        except Exception as exc:
            log.exception("chat stream failed")
            yield f"data: {json.dumps({'type': 'error', 'message': str(exc)}, ensure_ascii=False)}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/conversations")
def list_conversations(user: User = Depends(current_user), db: Session = Depends(get_db)):
    convs = db.scalars(select(Conversation).where(Conversation.user_id == user.id).order_by(Conversation.updated_at.desc()).limit(50))
    return [{"id": c.id, "title": c.title, "updated_at": c.updated_at.isoformat()} for c in convs]


@router.get("/conversations/{conv_id}")
def get_conversation(conv_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Conversation, conv_id)
    if not c or c.user_id != user.id:
        raise HTTPException(404, "Not found")
    return {
        "id": c.id,
        "title": c.title,
        "messages": [{"id": m.id, "role": m.role, "content": m.content, "sources": m.sources or []} for m in c.messages],
    }


@router.delete("/conversations/{conv_id}")
def delete_conversation(conv_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = db.get(Conversation, conv_id)
    if not c or c.user_id != user.id:
        raise HTTPException(404, "Not found")
    db.delete(c)
    db.commit()
    return {"ok": True}


@router.post("/feedback")
def feedback(body: FeedbackRequest, db: Session = Depends(get_db)):
    db.add(Feedback(message_id=body.message_id, rating=body.rating, comment=body.comment[:1000]))
    db.commit()
    return {"ok": True}
