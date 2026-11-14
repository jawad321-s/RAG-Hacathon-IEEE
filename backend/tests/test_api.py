import json

from fastapi.testclient import TestClient


def _client():
    from app.main import app

    return TestClient(app)


def _admin_token(c):
    from app.config import get_settings

    s = get_settings()
    r = c.post("/api/auth/login", json={"email": s.admin_email, "password": s.admin_password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def test_health_and_public_config(indexed_store):
    with _client() as c:
        assert c.get("/api/health").json()["status"] == "ok"
        cfg = c.get("/api/config/public").json()
        assert cfg["product_name"]


def test_chat_non_stream_with_citations(indexed_store, fake_llm):
    with _client() as c:
        r = c.post("/api/chat", json={"question": "كم ساعة تطوع مطلوبة للتخرج؟", "stream": False})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["cited"] == [1] and data["sources"] and data["message_id"]


def test_chat_stream_sse(indexed_store, fake_llm):
    with _client() as c:
        with c.stream("POST", "/api/chat", json={"question": "متى تفتح المكتبة؟"}) as r:
            events = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
    types = [e["type"] for e in events]
    assert types[0] == "sources" and types[-1] == "done" and "token" in types


def test_admin_routes_require_auth(indexed_store):
    with _client() as c:
        assert c.get("/api/analytics").status_code == 401
        token = _admin_token(c)
        r = c.get("/api/analytics", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200 and "kpis" in r.json()


def test_upload_and_delete(indexed_store):
    with _client() as c:
        h = {"Authorization": f"Bearer {_admin_token(c)}"}
        files = {"file": ("note.txt", "سياسة الإجازات: يحق للموظف 14 يوم إجازة سنوية.".encode(), "text/plain")}
        r = c.post("/api/documents/upload", files=files, data={"category": "hr"}, headers=h)
        assert r.status_code == 200 and r.json()["chunks"] >= 1
        assert any(d["source"] == "note.txt" for d in c.get("/api/documents").json()["documents"])
        assert c.delete("/api/documents/note.txt", headers=h).status_code == 200


def test_pii_redaction():
    from app.core.security import redact_pii

    out = redact_pii("رقمي 0599123456 وايميلي a.b@gmail.com")
    assert "0599123456" not in out and "gmail" not in out


def test_answer_language_follows_question():
    """auto: Arabic (incl. dialect) -> Arabic, English -> English; 'ar' forces Arabic."""
    from app.config import get_domain
    from app.generation.generator import build_messages
    from app.generation.prompts import system_prompt

    d = get_domain()
    old = d.answer_language
    try:
        d.answer_language = "auto"
        assert d.answer_lang("How many credit hours is Computer Science?") == "en"
        assert d.answer_lang("قديش ساعة لازم اخلص؟") == "ar"
        assert d.answer_lang("كم ساعة مساق T1111؟") == "ar"
        assert "English only" in system_prompt("en") and d.refusal_message_en in system_prompt("en")
        assert "أجب بالعربية" in system_prompt("ar")
        assert build_messages("How many hours?", [], lang="en")[-1]["content"].endswith("Answer in English.")
        assert d.refusal_for("en") == d.refusal_message_en
        d.answer_language = "ar"
        assert d.answer_lang("How many hours?") == "ar"
        assert "أجب دائماً باللغة العربية" in system_prompt("ar")
    finally:
        d.answer_language = old


def test_utility_calls_use_separate_provider(monkeypatch):
    """Answers go to the main provider; rewrite/translate/judge go to the utility provider."""
    from types import SimpleNamespace

    from app.config import get_settings
    from app.generation.llm import LLM

    s = get_settings()
    monkeypatch.setattr(s, "utility_base_url", "https://utility.example/v1")
    monkeypatch.setattr(s, "llm_mock", False)
    llm = LLM()
    seen = []

    def fake_client(name):
        def create(**kw):
            seen.append((name, kw["model"]))
            msg = SimpleNamespace(content="ok")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)], model=kw["model"], usage=None)

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    llm.client, llm.utility_client = fake_client("main"), fake_client("utility")
    llm.complete([{"role": "user", "content": "x"}])
    llm.complete([{"role": "user", "content": "x"}], utility=True, model="cheap-model")
    assert seen == [("main", s.llm_model), ("utility", "cheap-model")]


def test_free_only_blocks_paid_openrouter_models():
    from app.config import get_settings

    s = get_settings()
    url = "https://openrouter.ai/api/v1"
    assert s.free_only is True
    assert s.paid_model_reason("openai/gpt-4.1-mini", url)
    assert s.paid_model_reason("meta-llama/llama-3.3-70b-instruct:free", url) is None
    assert s.paid_model_reason("gemini-2.5-flash", "https://generativelanguage.googleapis.com/v1beta/openai/") is None


def test_create_drops_rejected_optional_params():
    from types import SimpleNamespace

    from app.generation.llm import LLM

    calls = []

    class BadParam(Exception):
        status_code = 400

    def create(**kw):
        calls.append(sorted(k for k in kw if k not in ("model", "messages")))
        if "reasoning_effort" in kw:
            raise BadParam("unknown parameter")
        return "ok"

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    assert LLM._create(client, {"model": "m", "messages": []}, {"reasoning_effort": "low"}) == "ok"
    assert calls == [["reasoning_effort"], []]


def test_rate_limited_model_cools_down_and_second_provider_answers(monkeypatch):
    from types import SimpleNamespace

    from app.config import get_settings
    from app.generation.llm import LLM

    s = get_settings()
    monkeypatch.setattr(s, "llm_mock", False)
    monkeypatch.setattr(s, "utility_base_url", "https://api.groq.com/openai/v1")
    llm = LLM()
    calls = []

    class Quota(Exception):
        status_code = 429

    def client(name, fail):
        def create(**kw):
            calls.append((name, kw["model"]))
            if fail:
                raise Quota("quota")
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))], model=kw["model"], usage=None)

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    llm.client, llm.utility_client = client("gemini", True), client("groq", False)
    assert llm.complete([{"role": "user", "content": "x"}]).text == "ok"
    assert calls[-1][0] == "groq"
    n = len(calls)
    llm.complete([{"role": "user", "content": "x"}])
    gemini_retries = [c for c in calls[n:] if c[0] == "gemini"]
    assert len(gemini_retries) == 1  # cooling models skipped, only the last one is still tried


def test_answer_cache_serves_repeated_first_turn_question(indexed_store, fake_llm, monkeypatch):
    calls = {"n": 0}
    orig = fake_llm.complete

    def counting(messages, **kw):
        calls["n"] += 1
        return orig(messages, **kw)

    monkeypatch.setattr(fake_llm, "complete", counting)
    q = {"question": "كم ساعة تطوع مطلوبة للتخرج من الجامعة؟", "stream": False}
    with _client() as c:
        first = c.post("/api/chat", json=q).json()
        second = c.post("/api/chat", json={**q, "question": "كم ساعه تطوع مطلوبه للتخرج من الجامعه"}).json()  # same after normalization
        assert first["cached"] is False and second["cached"] is True
        assert second["answer"] == first["answer"] and second["sources"] and calls["n"] == 1
        # a follow-up inside a conversation is never served from the cache
        third = c.post("/api/chat", json={**q, "conversation_id": first["conversation_id"], "conversation_token": first["conversation_token"]}).json()
        assert third["cached"] is False


def test_anonymous_conversation_needs_its_token(indexed_store, fake_llm):
    with _client() as c:
        first = c.post("/api/chat", json={"question": "متى تفتح المكتبة يوم السبت؟", "stream": False}).json()
        cid = first["conversation_id"]
        assert c.post("/api/chat", json={"question": "وبعدين؟", "conversation_id": cid, "stream": False}).status_code == 404
        assert c.post("/api/chat", json={"question": "وبعدين؟", "conversation_id": cid, "conversation_token": "x" * 32, "stream": False}).status_code == 404
        ok = c.post("/api/chat", json={"question": "وبعدين؟", "conversation_id": cid, "conversation_token": first["conversation_token"], "stream": False})
        assert ok.status_code == 200


def test_unverified_numbers_flags_only_numbers_missing_from_sources():
    from app.generation.generator import Source, unverified_numbers

    src = [Source(index=1, id="a", source="plan.md", page=None, section="خطة 2022", text="مجموع ساعات الخطة: 135 ساعة، الصيدلة 155.", score=1, scores={})]
    assert unverified_numbers("الخطة 135 ساعة [1] وخطة الصيدلة ١٥٥ ساعة [1].", src) == []
    assert unverified_numbers("الفرق بينهما 20 ساعة [1]، والمساق T1111.\n1. بند\n2. بند", src) == ["20"]
    assert unverified_numbers("خطة 2017 فيها 135 [1]", src, question="كم ساعة خطة 2017؟") == []


def test_advisor_answer_becomes_a_citable_source(indexed_store, fake_llm):
    with _client() as c:
        h = {"Authorization": f"Bearer {_admin_token(c)}"}
        assert c.post("/api/documents/answers", json={"question": "x?", "answer": "y"}).status_code == 401
        r = c.post("/api/documents/answers", json={"question": "ماذا يحدث إذا رسبت في امتحان المستوى؟", "answer": "يسجل الطالب مساقاً استدراكياً قبل مساق اللغة."}, headers=h)
        assert r.status_code == 200 and r.json()["chunks"] >= 1
        hits = c.post("/api/documents/search", json={"query": "رسبت في امتحان المستوى استدراكي"}, headers=h).json()["hits"]
        assert hits[0]["metadata"]["source"] == "advisor-answers.json" and hits[0]["metadata"]["category"] == "faq"
        assert c.delete("/api/documents/advisor-answers.json", headers=h).status_code == 200
