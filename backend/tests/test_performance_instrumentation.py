"""
Tests for OmniQuest v1.0 Phase 2: Backend Performance Instrumentation & Low-Risk Wins.

Covers:
1. Thread-safe singleton genai.Client reuse and API key change handling.
2. Cold-start flag tracking (is_first_generate_request) and structured perf.* timing logs.
3. Gemini usage_metadata extraction (prompt, candidates, thoughts tokens).
4. Strict privacy guardrails: API keys, document text, filenames, topics, answers,
   hints, explanations, and session_ids must never appear in logs.
5. Lazy document_parser imports and CPU deduplication (source_lower hoisting, sanitize_document_text).
"""

from __future__ import annotations

import ast
import concurrent.futures
import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

import gemini_service
import main
from game_logic import (
    GauntletPayload,
    GenerateGameRequest,
    Question,
    sanitize_document_text,
)

client = TestClient(main.app)


def _make_secret_gauntlet(topic: str, count: int = 5) -> GauntletPayload:
    questions = [
        Question(
            stage=i,
            tier=1,
            question=f"Question {i} about {topic}?",
            options=[
                f"SECRET-ANSWER-991-{i}",
                f"Distractor-B-{i}",
                f"Distractor-C-{i}",
                f"Distractor-D-{i}",
            ],
            correct_answer=f"SECRET-ANSWER-991-{i}",
            explanation=f"SECRET-EXPLANATION-991-{i} explains why this option is right.",
            hint=(
                f"SECRET-ANSWER-991-{i} is leaked here."
                if i == 1
                else f"SECRET-HINT-991-{i} guides reasoning safely about biology concepts."
            ),
        )
        for i in range(1, count + 1)
    ]
    return GauntletPayload(is_valid=True, topic=topic, gauntlet=questions)


# ---------------------------------------------------------------------------
# 1. Thread-Safe Singleton genai.Client Reuse
# ---------------------------------------------------------------------------


def test_create_gemini_client_reuses_singleton_and_refreshes_on_key_change(monkeypatch):
    gemini_service.reset_gemini_client_cache()
    try:
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        assert gemini_service.create_gemini_client() is None

        monkeypatch.setenv("GEMINI_API_KEY", "test-key-alpha")
        with patch("gemini_service.genai.Client", side_effect=lambda **kw: MagicMock(key=kw["api_key"])) as mock_ctor:
            c1 = gemini_service.create_gemini_client()
            c2 = gemini_service.create_gemini_client()
            assert c1 is not None
            assert c1 is c2
            assert mock_ctor.call_count == 1

            # Key rotation refreshes singleton
            monkeypatch.setenv("GEMINI_API_KEY", "test-key-beta")
            c3 = gemini_service.create_gemini_client()
            assert c3 is not None
            assert c3 is not c1
            assert mock_ctor.call_count == 2
    finally:
        gemini_service.reset_gemini_client_cache()


def test_create_gemini_client_thread_safe_under_concurrent_init(monkeypatch):
    gemini_service.reset_gemini_client_cache()
    try:
        monkeypatch.setenv("GEMINI_API_KEY", "concurrent-key")
        with patch("gemini_service.genai.Client", side_effect=lambda **kw: MagicMock()) as mock_ctor:
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
                clients = list(
                    executor.map(lambda _: gemini_service.create_gemini_client(), range(16))
                )

            assert mock_ctor.call_count == 1
            first = clients[0]
            assert first is not None
            assert all(c is first for c in clients)
    finally:
        gemini_service.reset_gemini_client_cache()


# ---------------------------------------------------------------------------
# 2. Performance Instrumentation, Cold-Start Flag, and Usage Metadata
# ---------------------------------------------------------------------------


def test_generate_game_logs_cold_start_timings_and_usage_safely(monkeypatch, caplog):
    main.reset_cold_start_tracking()
    gemini_service.reset_gemini_client_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET-GEMINI-KEY-XYZ")

    mock_gemini_client = MagicMock()

    rel_resp = MagicMock()
    rel_resp.parsed = gemini_service.TopicRelevanceResult(
        is_relevant=True, is_ambiguous=False, reason="Covered in document."
    )
    rel_resp.usage_metadata = MagicMock(
        prompt_token_count=120, candidates_token_count=18, thoughts_token_count=0
    )

    gen_resp = MagicMock()
    gen_resp.parsed = _make_secret_gauntlet("SECRET-TOPIC-991", count=5)
    gen_resp.usage_metadata = MagicMock(
        prompt_token_count=450, candidates_token_count=620, thoughts_token_count=32
    )

    mock_gemini_client.models.generate_content.side_effect = [rel_resp, gen_resp]

    caplog.set_level(logging.INFO)
    try:
        with patch("gemini_service.genai.Client", return_value=mock_gemini_client):
            resp1 = client.post(
                "/generate-game",
                json={
                    "topic": "SECRET-TOPIC-991",
                    "question_count": 5,
                    "difficulty": "Medium",
                    "source_text": "SECRET-DOC-CONTENT-991 biology concepts in chloroplasts.",
                    "generation_mode": "Strict Material Only",
                },
            )
            assert resp1.status_code == 200
            session_id_1 = resp1.json()["session_id"]

            # Second request (warm) with new side_effect
            gen_resp_2 = MagicMock()
            gen_resp_2.parsed = _make_secret_gauntlet("Topic Two", count=5)
            gen_resp_2.usage_metadata = MagicMock(
                prompt_token_count=90, candidates_token_count=310, thoughts_token_count=0
            )
            mock_gemini_client.models.generate_content.side_effect = [gen_resp_2]

            resp2 = client.post(
                "/generate-game",
                json={"topic": "Topic Two", "question_count": 5, "difficulty": "Easy"},
            )
            assert resp2.status_code == 200
            session_id_2 = resp2.json()["session_id"]
    finally:
        gemini_service.reset_gemini_client_cache()

    perf_records = [
        json.loads(rec.getMessage().split("perf.generate_game ", 1)[1])
        for rec in caplog.records
        if rec.getMessage().startswith("perf.generate_game ")
    ]
    assert len(perf_records) == 2

    first_evt, second_evt = perf_records
    assert first_evt["is_first_generate_request"] is True
    assert second_evt["is_first_generate_request"] is False
    assert first_evt["outcome"] == "ok"
    assert first_evt["has_topic"] is True
    assert first_evt["has_source"] is True
    assert first_evt["source_char_len"] > 0
    assert isinstance(first_evt["validation_ms"], float)
    assert isinstance(first_evt["relevance_ms"], float)
    assert isinstance(first_evt["gemini_gen_ms"], float)
    assert isinstance(first_evt["postprocess_ms"], float)
    assert isinstance(first_evt["serialization_ms"], float)
    assert isinstance(first_evt["total_ms"], float)
    assert first_evt["usage"]["relevance"] == {
        "prompt_token_count": 120,
        "candidates_token_count": 18,
        "thoughts_token_count": 0,
    }
    assert first_evt["usage"]["generation"] == {
        "prompt_token_count": 450,
        "candidates_token_count": 620,
        "thoughts_token_count": 32,
    }

    # Strict Privacy Guardrail: none of the sensitive values may appear in ANY log record
    all_logs_text = "\n".join(rec.getMessage() for rec in caplog.records)
    for forbidden in (
        "SECRET-GEMINI-KEY-XYZ",
        "SECRET-DOC-CONTENT-991",
        "SECRET-TOPIC-991",
        "SECRET-ANSWER-991",
        "SECRET-HINT-991",
        "SECRET-EXPLANATION-991",
        session_id_1,
        session_id_2,
    ):
        assert forbidden not in all_logs_text


def test_upload_document_logs_timings_without_filename_or_content(caplog):
    caplog.set_level(logging.INFO)
    resp = client.post(
        "/upload-document",
        files={
            "file": (
                "secret-filename-report.txt",
                b"SECRET-DOC-BODY-12345 photosynthesis material.",
                "text/plain",
            )
        },
    )
    assert resp.status_code == 200

    upload_events = [
        json.loads(rec.getMessage().split("perf.upload_document ", 1)[1])
        for rec in caplog.records
        if rec.getMessage().startswith("perf.upload_document ")
    ]
    assert len(upload_events) == 1
    evt = upload_events[0]
    assert evt["file_ext"] == ".txt"
    assert evt["outcome"] == "ok"
    assert evt["byte_size"] > 0
    assert evt["char_count"] > 0
    assert evt["word_count"] == 3
    assert isinstance(evt["read_ms"], float)
    assert isinstance(evt["parse_ms"], float)
    assert isinstance(evt["total_ms"], float)

    all_logs_text = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "secret-filename-report" not in all_logs_text
    assert "SECRET-DOC-BODY-12345" not in all_logs_text


# ---------------------------------------------------------------------------
# 3. Lazy Imports & CPU Deduplication
# ---------------------------------------------------------------------------


def test_document_parser_has_no_eager_top_level_heavy_imports():
    parser_path = Path(__file__).resolve().parents[1] / "document_parser.py"
    tree = ast.parse(parser_path.read_text(encoding="utf-8"))
    top_level_imports: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            top_level_imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            top_level_imports.add(node.module.split(".")[0])

    assert "pypdf" not in top_level_imports
    assert "docx" not in top_level_imports
    assert "pptx" not in top_level_imports


def test_sanitize_document_text_and_precomputed_hint_grounding():
    raw = "Line 1   \r\nLine 2\t  \r\n\r\n\r\n\tIndented line\x00\ufeff\n"
    sanitized = sanitize_document_text(raw)
    assert sanitized == "Line 1\nLine 2\n\n\tIndented line"

    q = Question(
        stage=1,
        tier=1,
        question="Where do light reactions occur?",
        options=["Thylakoid", "Stroma", "Cytosol", "Matrix"],
        correct_answer="Thylakoid",
        explanation="Across the thylakoid membrane.",
    )
    doc = "Chloroplasts contain chlorophyll inside disc-shaped membranes."
    valid_with_text, _ = gemini_service.validate_pregenerated_hint(
        "Focus on chlorophyll inside the chloroplasts.",
        q,
        source_text=doc,
        generation_mode="Strict Material Only",
    )
    valid_with_prelower, _ = gemini_service.validate_pregenerated_hint(
        "Focus on chlorophyll inside the chloroplasts.",
        q,
        source_text=doc,
        generation_mode="Strict Material Only",
        source_lower=doc.lower(),
    )
    assert valid_with_text is True
    assert valid_with_prelower is True
