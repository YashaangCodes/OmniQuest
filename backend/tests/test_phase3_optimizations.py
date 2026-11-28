"""
Automated tests for OmniQuest v1.0 Phase 3: Gemini Generation Pipeline Optimization.

Verifies:
1. Conditional AI Hint pre-generation & validation (enabled for Easy/Medium, skipped for Hard/Expert).
2. Hintless Gemini schema enforcement (GauntletPayloadWithoutHint omits 'hint').
3. Operation-specific ThinkingConfig & bounded HttpOptions timeouts / single retry attempt.
4. Combined single-call Document-only flow (no sequential identify_document_topic pre-call).
5. Isolated sequential Topic + Document relevance validation (Option 1) with clean upstream error handling.
6. Timeout, 503/429 APIError, network failure, and malformed JSON error / fallback paths.
7. Privacy-safe perf.generate_game telemetry including hints_enabled and topic_id_ms=None.
"""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from google.genai import errors as genai_errors
from google.genai import types
from pydantic import ValidationError

import gemini_service
from game_logic import (
    MAX_INPUT_LENGTH,
    GauntletPayload,
    GauntletPayloadWithoutHint,
    GenerateGameRequest,
    Question,
    QuestionWithoutHint,
    expected_tier_for_stage,
    should_pregenerate_hints,
)
from gemini_service import (
    CLASSIFICATION_THINKING_LEVEL,
    CLASSIFICATION_TIMEOUT_MS,
    DEFAULT_RETRY_OPTIONS,
    GENERATION_THINKING_LEVEL,
    GENERATION_TIMEOUT_MS,
    AmbiguousDocumentError,
    InsufficientMaterialError,
    TopicDocumentMismatchError,
    TopicRelevanceResult,
    _finalize_identified_topic,
    build_generation_prompt,
    create_gemini_client,
    generate_gauntlet_with_gemini,
    generate_hint_with_gemini,
    identify_document_topic,
    reset_gemini_client_cache,
    validate_topic_document_relevance,
)
from main import app, sessions

client = TestClient(app)

SAMPLE_DOC = (
    "Photosynthesis converts light energy into chemical energy inside plant chloroplasts. "
    "Chlorophyll pigments inside thylakoid membranes absorb solar photons during light reactions, "
    "while carbon dioxide fixation proceeds within the surrounding stroma fluid matrix. "
    "Oxygen gas is released as a metabolic byproduct when water molecules split under light. "
    "Glucose synthesized by these enzymatic pathways fuels cellular respiration across organisms."
)


def _make_questions(
    count: int = 5,
    *,
    with_hints: bool = True,
) -> list[Question] | list[QuestionWithoutHint]:
    questions = []
    for i in range(1, count + 1):
        tier = expected_tier_for_stage(i, count)
        kwargs = dict(
            stage=i,
            tier=tier,
            question=f"Stage {i}: Which chloroplast compartment absorbs solar photons during photosynthesis?",
            options=[
                f"Thylakoid option {i}",
                f"Distractor Alpha {i}",
                f"Distractor Beta {i}",
                f"Distractor Gamma {i}",
            ],
            correct_answer=f"Thylakoid option {i}",
            explanation=(
                "Photosynthesis converts light energy via chlorophyll inside plant chloroplasts, "
                "releasing oxygen from split water molecules."
            ),
        )
        if with_hints:
            questions.append(
                Question(
                    **kwargs,
                    hint="Focus on the chlorophyll pigment structures inside plant chloroplasts where photons are absorbed.",
                )
            )
        else:
            questions.append(QuestionWithoutHint(**kwargs))
    return questions


# ---------------------------------------------------------------------------
# 1. Conditional Pre-Generated Hint Logic & Difficulty Parity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("difficulty", "expected"),
    [
        ("Easy", True),
        ("easy", True),
        ("Medium", True),
        ("  medium ", True),
        ("Hard", False),
        ("hard", False),
        ("Expert", False),
        ("EXPERT", False),
    ],
)
def test_should_pregenerate_hints_matches_difficulty_quotas(difficulty: str, expected: bool):
    """should_pregenerate_hints enables hints strictly when POWER_UP_LIMITS grants hint > 0."""
    assert should_pregenerate_hints(difficulty) is expected


def test_hintless_schema_omits_hint_field():
    """GauntletPayloadWithoutHint schema must omit the hint property from generated JSON schema."""
    full_props = GauntletPayload.model_json_schema()["$defs"]["Question"]["properties"]
    hintless_props = GauntletPayloadWithoutHint.model_json_schema()["$defs"][
        "QuestionWithoutHint"
    ]["properties"]
    assert "hint" in full_props
    assert "hint" not in hintless_props


@pytest.mark.parametrize("difficulty", ["Easy", "Medium"])
def test_prompt_includes_hint_rules_for_easy_and_medium(difficulty: str):
    """Prompts for Easy/Medium include mandatory AI Hint pre-generation instructions."""
    req = GenerateGameRequest(topic="Photosynthesis", difficulty=difficulty, question_count=5)
    prompt = build_generation_prompt(req)
    assert "AI Hint Pre-Generation (Mandatory for every question):" in prompt


@pytest.mark.parametrize("difficulty", ["Hard", "Expert"])
def test_prompt_omits_hint_rules_for_hard_and_expert(difficulty: str):
    """Prompts for Hard/Expert omit AI Hint pre-generation rules completely."""
    req = GenerateGameRequest(topic="Photosynthesis", difficulty=difficulty, question_count=5)
    prompt = build_generation_prompt(req)
    assert "AI Hint Pre-Generation" not in prompt


@pytest.mark.parametrize("difficulty", ["Hard", "Expert"])
@pytest.mark.parametrize("use_document", [False, True])
def test_hard_and_expert_skip_hint_schema_and_validation(
    difficulty: str, use_document: bool
):
    """
    For Hard & Expert (both topic-only and document-based):
    - response_schema is GauntletPayloadWithoutHint
    - validate_pregenerated_hint is never called
    - all stored hints are None
    """
    hintless_payload = GauntletPayloadWithoutHint(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=_make_questions(5, with_hints=False),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=hintless_payload)

    req = GenerateGameRequest(
        topic=None if use_document else "Photosynthesis",
        source_text=SAMPLE_DOC if use_document else None,
        generation_mode="Strict Material Only" if use_document else "AI Enhanced",
        difficulty=difficulty,
        question_count=5,
    )

    with patch("gemini_service.validate_pregenerated_hint") as mock_val:
        payload = generate_gauntlet_with_gemini(req, client=mock_client)

    assert mock_val.call_count == 0
    assert mock_client.models.generate_content.call_count == 1
    config = mock_client.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema is GauntletPayloadWithoutHint
    assert len(payload.gauntlet) == 5
    assert all(q.hint is None for q in payload.gauntlet)


def test_hard_mode_strips_unrequested_hint_even_if_json_includes_it():
    """Even if a response JSON includes 'hint' on Hard/Expert, output hints remain None and unvalidated."""
    raw_json = json.dumps(
        {
            "is_valid": True,
            "rejection_reason": None,
            "topic_identifiable": True,
            "topic": "Photosynthesis",
            "gauntlet": [
                {
                    "stage": q.stage,
                    "tier": q.tier,
                    "question": q.question,
                    "options": q.options,
                    "correct_answer": q.correct_answer,
                    "explanation": q.explanation,
                    "hint": "Unrequested hint text that should not be kept.",
                }
                for q in _make_questions(5, with_hints=False)
            ],
        }
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=None, text=raw_json)

    req = GenerateGameRequest(topic="Photosynthesis", difficulty="Hard", question_count=5)
    with patch("gemini_service.validate_pregenerated_hint") as mock_val:
        payload = generate_gauntlet_with_gemini(req, client=mock_client)

    assert mock_val.call_count == 0
    assert all(q.hint is None for q in payload.gauntlet)


@pytest.mark.parametrize("difficulty", ["Easy", "Medium"])
def test_easy_and_medium_pregenerate_and_serve_hints_end_to_end(difficulty: str):
    """Easy and Medium still pre-generate hints, strip them publicly, and serve via /use-hint."""
    hinted_payload = GauntletPayload(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=_make_questions(5, with_hints=True),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=hinted_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={"topic": "Photosynthesis", "difficulty": difficulty, "question_count": 5},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert mock_client.models.generate_content.call_count == 1
    config = mock_client.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema is GauntletPayload

    # Public payload never exposes hint, correct_answer, or explanation
    for q in data["gauntlet"]:
        assert "hint" not in q
        assert "correct_answer" not in q
        assert "explanation" not in q

    sid = data["session_id"]
    client.post("/start-stage", json={"session_id": sid, "stage_number": 1})
    hint_resp = client.post("/use-hint", json={"session_id": sid, "stage_number": 1})
    assert hint_resp.status_code == 200
    hint_data = hint_resp.json()
    assert hint_data["is_available"] is True
    assert "chloroplasts" in hint_data["hint"]


@pytest.mark.parametrize("difficulty", ["Hard", "Expert"])
def test_hard_and_expert_use_hint_rejected_with_http_400(difficulty: str):
    """Hard and Expert keep hint quota=0 enforcement cleanly via /use-hint."""
    hintless_payload = GauntletPayloadWithoutHint(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=_make_questions(5, with_hints=False),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=hintless_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={"topic": "Photosynthesis", "difficulty": difficulty, "question_count": 5},
        )
    assert resp.status_code == 200
    sid = resp.json()["session_id"]
    client.post("/start-stage", json={"session_id": sid, "stage_number": 1})
    hint_resp = client.post("/use-hint", json={"session_id": sid, "stage_number": 1})
    assert hint_resp.status_code == 400
    assert f"AI Hint is not available on {difficulty} difficulty." in hint_resp.json()["detail"]


# ---------------------------------------------------------------------------
# 2. Gemini ThinkingConfig & Bounded HttpOptions Timeouts / Retries
# ---------------------------------------------------------------------------


def test_create_gemini_client_sets_bounded_timeout_and_single_attempt(monkeypatch):
    """Singleton genai.Client is configured with bounded 60s timeout and attempts=1."""
    reset_gemini_client_cache()
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-phase3")
    with patch("gemini_service.genai.Client") as mock_ctor:
        create_gemini_client()
        http_opts = mock_ctor.call_args.kwargs["http_options"]
        assert http_opts.timeout == GENERATION_TIMEOUT_MS == 60_000
        assert http_opts.retry_options.attempts == 1
    reset_gemini_client_cache()


def test_thinking_config_and_http_options_applied_per_operation():
    """Verify exact ThinkingLevel and HttpOptions timeout/retry on every Gemini operation."""
    # 1. Classification: identify_document_topic & validate_topic_document_relevance -> MINIMAL, 30s, attempts=1
    mock_id_client = MagicMock()
    mock_id_client.models.generate_content.return_value = MagicMock(
        parsed=gemini_service.TopicIdentificationResult(
            is_identifiable=True, topic="Photosynthesis"
        )
    )
    assert identify_document_topic(SAMPLE_DOC, client=mock_id_client) == "Photosynthesis"
    id_cfg = mock_id_client.models.generate_content.call_args.kwargs["config"]
    assert id_cfg.thinking_config.thinking_level == CLASSIFICATION_THINKING_LEVEL == types.ThinkingLevel.MINIMAL
    assert id_cfg.http_options.timeout == CLASSIFICATION_TIMEOUT_MS == 30_000
    assert id_cfg.http_options.retry_options == DEFAULT_RETRY_OPTIONS

    mock_rel_client = MagicMock()
    mock_rel_client.models.generate_content.return_value = MagicMock(
        parsed=TopicRelevanceResult(is_relevant=True, is_ambiguous=False, reason="Matches doc.")
    )
    assert validate_topic_document_relevance("Photosynthesis", SAMPLE_DOC, client=mock_rel_client)[0] is True
    rel_cfg = mock_rel_client.models.generate_content.call_args.kwargs["config"]
    assert rel_cfg.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert rel_cfg.http_options.timeout == 30_000
    assert rel_cfg.http_options.retry_options.attempts == 1

    # 2. Generation: generate_gauntlet_with_gemini -> LOW, 60s, attempts=1
    mock_gen_client = MagicMock()
    mock_gen_client.models.generate_content.return_value = MagicMock(
        parsed=GauntletPayload(
            is_valid=True,
            topic_identifiable=True,
            topic="Photosynthesis",
            gauntlet=_make_questions(5, with_hints=True),
        )
    )
    generate_gauntlet_with_gemini(
        GenerateGameRequest(topic="Photosynthesis", difficulty="Medium", question_count=5),
        client=mock_gen_client,
    )
    gen_cfg = mock_gen_client.models.generate_content.call_args.kwargs["config"]
    assert gen_cfg.thinking_config.thinking_level == GENERATION_THINKING_LEVEL == types.ThinkingLevel.LOW
    assert gen_cfg.http_options.timeout == GENERATION_TIMEOUT_MS == 60_000
    assert gen_cfg.http_options.retry_options.attempts == 1

    # 3. On-demand fallback hint: generate_hint_with_gemini -> LOW, 30s, attempts=1
    mock_hint_client = MagicMock()
    mock_hint_client.models.generate_content.return_value = MagicMock(
        text="Look at which organelle houses thylakoid pigments."
    )
    generate_hint_with_gemini(
        topic="Photosynthesis",
        question="Where are chlorophyll pigments located?",
        options=["Chloroplasts", "Mitochondria", "Ribosomes", "Nucleus"],
        correct_answer="Chloroplasts",
        explanation="Chlorophyll is located inside chloroplasts.",
        client=mock_hint_client,
    )
    hint_cfg = mock_hint_client.models.generate_content.call_args.kwargs["config"]
    assert hint_cfg.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert hint_cfg.http_options.timeout == CLASSIFICATION_TIMEOUT_MS == 30_000
    assert hint_cfg.http_options.retry_options.attempts == 1


# ---------------------------------------------------------------------------
# 3. Combined Single-Call Document-Only Pipeline & Generic/Ambiguous Guardrails
# ---------------------------------------------------------------------------


def test_document_only_uses_single_gemini_call_and_never_precalls_topic_identifier():
    """
    Empty Topic + Document must execute strictly 1 Gemini generate_content call
    across both Strict Material Only and AI Enhanced without calling identify_document_topic.
    """
    for mode in ("Strict Material Only", "AI Enhanced"):
        sessions_before = len(sessions)
        mock_payload = GauntletPayloadWithoutHint(
            is_valid=True,
            topic_identifiable=True,
            topic="Plant Photosynthesis",
            gauntlet=_make_questions(5, with_hints=False),
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

        with (
            patch("gemini_service.create_gemini_client", return_value=mock_client),
            patch("gemini_service.identify_document_topic") as mock_pre_id,
        ):
            resp = client.post(
                "/generate-game",
                json={
                    "topic": None,
                    "source_text": SAMPLE_DOC,
                    "difficulty": "Hard",
                    "question_count": 5,
                    "generation_mode": mode,
                },
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["topic"] == "Plant Photosynthesis"
        assert data["is_fallback"] is None
        assert mock_pre_id.call_count == 0
        assert mock_client.models.generate_content.call_count == 1
        assert len(sessions) == sessions_before + 1

        prompt_sent = mock_client.models.generate_content.call_args.kwargs["contents"]
        assert "Task 0: Automatic Topic Identification" in prompt_sent
        assert "set 'topic' to 'the uploaded document'" not in prompt_sent


@pytest.mark.parametrize(
    "bad_topic",
    ["", "   ", "the uploaded document", "Document", "source material", "notes", "unknown"],
)
def test_document_only_rejects_blank_or_generic_topic_from_gemini_without_creating_session(
    bad_topic: str,
):
    """Generic/empty auto-identified topics raise AmbiguousDocumentError (HTTP 400), never creating a session."""
    sessions_before = len(sessions)
    mock_payload = GauntletPayloadWithoutHint(
        is_valid=True,
        topic_identifiable=True,
        topic=bad_topic,
        gauntlet=_make_questions(5, with_hints=False),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": "",
                "source_text": SAMPLE_DOC,
                "difficulty": "Hard",
                "question_count": 5,
                "generation_mode": "Strict Material Only",
            },
        )

    assert resp.status_code == 400
    assert "enter a topic manually" in resp.json()["detail"].lower()
    assert mock_client.models.generate_content.call_count == 1
    assert len(sessions) == sessions_before


def test_document_only_strict_insufficient_material_still_returns_400_no_session():
    """Combined single call in Strict Material Only rejects insufficient material with HTTP 400 and no session."""
    sessions_before = len(sessions)
    mock_payload = GauntletPayload(
        is_valid=False,
        topic_identifiable=True,
        topic="Photosynthesis",
        rejection_reason="Source material lacks sufficient factual substance for 20 questions.",
        gauntlet=[],
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": None,
                "source_text": "Photosynthesis uses light.",
                "difficulty": "Medium",
                "question_count": 20,
                "generation_mode": "Strict Material Only",
            },
        )

    assert resp.status_code == 400
    assert "lacks sufficient factual substance" in resp.json()["detail"]
    assert len(sessions) == sessions_before


# ---------------------------------------------------------------------------
# 4. Isolated Sequential Topic + Document Validation & Mismatch Guardrails
# ---------------------------------------------------------------------------


def test_topic_plus_document_runs_isolated_relevance_then_generation():
    """Topic + Document makes 2 isolated calls: relevance (MINIMAL/30s) then generation (LOW/60s)."""
    sessions_before = len(sessions)
    rel_response = MagicMock(
        parsed=TopicRelevanceResult(is_relevant=True, is_ambiguous=False, reason="Covered in doc.")
    )
    gen_response = MagicMock(
        parsed=GauntletPayloadWithoutHint(
            is_valid=True,
            topic_identifiable=True,
            topic="Chloroplast Pigments",
            gauntlet=_make_questions(5, with_hints=False),
        )
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [rel_response, gen_response]

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": "Chloroplast Pigments",
                "source_text": SAMPLE_DOC,
                "difficulty": "Expert",
                "question_count": 5,
                "generation_mode": "AI Enhanced",
            },
        )

    assert resp.status_code == 200
    assert mock_client.models.generate_content.call_count == 2
    first_cfg = mock_client.models.generate_content.call_args_list[0].kwargs["config"]
    second_cfg = mock_client.models.generate_content.call_args_list[1].kwargs["config"]
    assert first_cfg.response_schema is TopicRelevanceResult
    assert first_cfg.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert second_cfg.response_schema is GauntletPayloadWithoutHint
    assert second_cfg.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert len(sessions) == sessions_before + 1


def test_topic_plus_document_mismatch_aborts_before_generation_and_no_session():
    """Topic + Document mismatch aborts on call 1, spending zero generation tokens and creating no session."""
    sessions_before = len(sessions)
    rel_response = MagicMock(
        parsed=TopicRelevanceResult(
            is_relevant=False,
            is_ambiguous=False,
            reason="Quantum Computing is unrelated to Photosynthesis.",
        )
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [rel_response]

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": "Quantum Computing",
                "source_text": SAMPLE_DOC,
                "difficulty": "Medium",
                "question_count": 5,
                "generation_mode": "AI Enhanced",
            },
        )

    assert resp.status_code == 400
    assert "not relevant to the uploaded document" in resp.json()["detail"]
    assert mock_client.models.generate_content.call_count == 1
    assert len(sessions) == sessions_before


# ---------------------------------------------------------------------------
# 5. Timeout, 503/429 APIError, Network & Malformed JSON Handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc_factory",
    [
        lambda: httpx.ReadTimeout("timed out reading from Gemini"),
        lambda: TimeoutError("request timed out"),
        lambda: genai_errors.ServerError(
            503,
            {"error": {"code": 503, "message": "Service unavailable", "status": "UNAVAILABLE"}},
        ),
        lambda: genai_errors.ClientError(
            429,
            {"error": {"code": 429, "message": "Quota exceeded", "status": "RESOURCE_EXHAUSTED"}},
        ),
    ],
)
def test_relevance_upstream_error_not_mislabeled_as_mismatch(exc_factory):
    """
    Timeouts and API errors during validate_topic_document_relevance must propagate
    instead of being falsely converted to TopicDocumentMismatchError (HTTP 400).
    """
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = exc_factory()

    with pytest.raises(type(exc_factory())):
        validate_topic_document_relevance("Photosynthesis", SAMPLE_DOC, client=mock_client)

    # AI Enhanced falls back cleanly (HTTP 200 is_fallback=True); Strict Material Only returns HTTP 500
    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        mock_client.models.generate_content.side_effect = exc_factory()
        ai_resp = client.post(
            "/generate-game",
            json={
                "topic": "Photosynthesis",
                "source_text": SAMPLE_DOC,
                "question_count": 5,
                "generation_mode": "AI Enhanced",
            },
        )
        assert ai_resp.status_code == 200
        assert ai_resp.json()["is_fallback"] is True

        sessions_before = len(sessions)
        mock_client.models.generate_content.side_effect = exc_factory()
        strict_resp = client.post(
            "/generate-game",
            json={
                "topic": "Photosynthesis",
                "source_text": SAMPLE_DOC,
                "question_count": 5,
                "generation_mode": "Strict Material Only",
            },
        )
        assert strict_resp.status_code == 500
        assert "Question generation failed" in strict_resp.json()["detail"]
        assert len(sessions) == sessions_before


@pytest.mark.parametrize(
    "side_effect",
    [
        httpx.ReadTimeout("generation timed out"),
        genai_errors.ServerError(
            503,
            {"error": {"code": 503, "message": "Service unavailable", "status": "UNAVAILABLE"}},
        ),
        MagicMock(parsed=None, text="{not valid json"),
    ],
)
def test_generation_timeout_api_error_and_malformed_json_paths(side_effect):
    """Generation timeout, 503, or malformed JSON load fallback in AI Enhanced and return 500 in Strict."""
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = (
        side_effect if isinstance(side_effect, Exception) else None
    )
    if not isinstance(side_effect, Exception):
        mock_client.models.generate_content.return_value = side_effect

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        # Topic-only fallback
        topic_resp = client.post(
            "/generate-game",
            json={"topic": "Astrophysics", "difficulty": "Hard", "question_count": 5},
        )
        assert topic_resp.status_code == 200
        assert topic_resp.json()["is_fallback"] is True

        # Strict Material Only document-only -> HTTP 500, no session
        sessions_before = len(sessions)
        strict_resp = client.post(
            "/generate-game",
            json={
                "topic": None,
                "source_text": SAMPLE_DOC,
                "difficulty": "Hard",
                "question_count": 5,
                "generation_mode": "Strict Material Only",
            },
        )
        assert strict_resp.status_code == 500
        assert "Question generation failed" in strict_resp.json()["detail"]
        assert len(sessions) == sessions_before


# ---------------------------------------------------------------------------
# 6. Privacy-Safe Telemetry Verification for Phase 3 Fields
# ---------------------------------------------------------------------------


def test_perf_generate_game_logs_hints_enabled_and_single_call_timings(caplog, monkeypatch):
    """perf.generate_game logs safe Phase 3 flags (hints_enabled, topic_id_ms=None) without sensitive text."""
    monkeypatch.setenv("GEMINI_API_KEY", "SECRET_PHASE3_KEY_DO_NOT_LOG")
    mock_payload = GauntletPayloadWithoutHint(
        is_valid=True,
        topic_identifiable=True,
        topic="UniqueChloroplastTopic",
        gauntlet=_make_questions(5, with_hints=False),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

    with (
        caplog.at_level(logging.INFO),
        patch("gemini_service.create_gemini_client", return_value=mock_client),
    ):
        resp = client.post(
            "/generate-game",
            json={
                "topic": None,
                "source_text": SAMPLE_DOC,
                "difficulty": "Hard",
                "question_count": 5,
            },
        )

    assert resp.status_code == 200
    perf_logs = [rec.getMessage() for rec in caplog.records if rec.getMessage().startswith("perf.generate_game ")]
    assert perf_logs
    payload = json.loads(perf_logs[-1].removeprefix("perf.generate_game "))
    assert payload["hints_enabled"] is False
    assert payload["topic_id_ms"] is None
    assert payload["difficulty"] == "Hard"
    assert payload["has_topic"] is False
    assert payload["has_source"] is True

    combined = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "SECRET_PHASE3_KEY_DO_NOT_LOG" not in combined
    assert "UniqueChloroplastTopic" not in combined
    assert "Chlorophyll pigments" not in combined



# ---------------------------------------------------------------------------
# 7. Targeted Correction Regressions: Topic Truncation & Relevance Parsing
# ---------------------------------------------------------------------------


def test_finalize_identified_topic_exact_and_over_50_chars():
    """Valid identified topics of exactly 50 chars and >50 chars normalize, clamp, and pass sanitization."""
    exact_50 = "History of the Maratha Empire and Military Tactics"
    assert len(exact_50) == MAX_INPUT_LENGTH == 50
    assert _finalize_identified_topic(exact_50) == exact_50

    over_50 = "Comprehensive History of the Maratha Empire and Its Naval Supremacy"
    assert len(over_50) > MAX_INPUT_LENGTH
    finalized = _finalize_identified_topic(over_50)
    assert len(finalized) <= MAX_INPUT_LENGTH
    assert finalized == over_50[:MAX_INPUT_LENGTH].strip()


def test_finalize_identified_topic_normalizes_whitespace_before_truncation():
    """Repeated spaces/newlines are collapsed before clamping to MAX_INPUT_LENGTH."""
    raw = "   Cellular    Respiration   in    Eukaryotic    Cells   "
    # Collapsed string is 47 chars (<= 50), so full meaning is preserved after whitespace normalization
    finalized = _finalize_identified_topic(raw)
    assert finalized == "Cellular Respiration in Eukaryotic Cells"

    raw_long = "   Photosynthetic   Electron   Transport   Chain   Mechanisms   in   Higher   Plants  "
    expected = "Photosynthetic Electron Transport Chain Mechanisms"
    assert len(expected) == MAX_INPUT_LENGTH
    assert _finalize_identified_topic(raw_long) == expected


@pytest.mark.parametrize(
    "bad_raw",
    [
        "",
        "   \n\t  ",
        "the uploaded document",
        "  The   Uploaded   Document ",
        "Document",
        "Notes",
        "!!!@@@###$$$",
    ],
)
def test_finalize_identified_topic_still_rejects_empty_generic_and_invalid(bad_raw: str):
    """Empty, generic, and non-alphanumeric identified topics still raise AmbiguousDocumentError."""
    with pytest.raises(AmbiguousDocumentError):
        _finalize_identified_topic(bad_raw)


def test_endpoint_document_only_over_50_char_identified_topic_succeeds_single_call():
    """POST /generate-game succeeds when combined single call returns a >50-char valid topic."""
    sessions_before = len(sessions)
    long_topic = "Photosynthesis Light-Dependent Reactions and Carbon Fixation Pathways"
    mock_payload = GauntletPayloadWithoutHint(
        is_valid=True,
        topic_identifiable=True,
        topic=long_topic,
        gauntlet=_make_questions(5, with_hints=False),
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": None,
                "source_text": SAMPLE_DOC,
                "difficulty": "Hard",
                "question_count": 5,
                "generation_mode": "Strict Material Only",
            },
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["topic"] == long_topic[:MAX_INPUT_LENGTH].strip()
    assert len(data["topic"]) <= MAX_INPUT_LENGTH
    assert mock_client.models.generate_content.call_count == 1
    assert len(sessions) == sessions_before + 1


def test_endpoint_document_only_invalid_with_generic_topic_rejected_no_session():
    """is_valid=False paired with a generic placeholder topic rejects cleanly (HTTP 400) with no session."""
    sessions_before = len(sessions)
    mock_payload = GauntletPayloadWithoutHint(
        is_valid=False,
        topic_identifiable=True,
        topic="the uploaded document",
        rejection_reason=None,
        gauntlet=[],
    )
    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(parsed=mock_payload)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        resp = client.post(
            "/generate-game",
            json={
                "topic": "",
                "source_text": SAMPLE_DOC,
                "difficulty": "Hard",
                "question_count": 5,
                "generation_mode": "AI Enhanced",
            },
        )

    assert resp.status_code == 400
    assert "primary topic" in resp.json()["detail"].lower()
    assert len(sessions) == sessions_before


@pytest.mark.parametrize(
    ("mock_response", "expected_exc"),
    [
        (MagicMock(parsed=None, text="{malformed json"), ValidationError),
        (MagicMock(parsed=None, text='{"wrong_field": true}'), ValidationError),
        (MagicMock(parsed=None, text="   "), ValueError),
        (RuntimeError("unexpected parser failure"), RuntimeError),
    ],
)
def test_relevance_malformed_or_unexpected_errors_not_mislabeled_as_mismatch(
    mock_response,
    expected_exc: type[Exception],
):
    """
    Malformed JSON, schema validation errors, empty output, and non-semantic runtime errors
    in validate_topic_document_relevance must propagate instead of raising TopicDocumentMismatchError.
    """
    mock_client = MagicMock()
    if isinstance(mock_response, Exception):
        mock_client.models.generate_content.side_effect = mock_response
    else:
        mock_client.models.generate_content.return_value = mock_response

    with pytest.raises(expected_exc) as exc_info:
        validate_topic_document_relevance("Photosynthesis", SAMPLE_DOC, client=mock_client)
    assert not isinstance(exc_info.value, TopicDocumentMismatchError)

    with patch("gemini_service.create_gemini_client", return_value=mock_client):
        # Strict Material Only: HTTP 500, no fallback gauntlet, no session created
        sessions_before = len(sessions)
        strict_resp = client.post(
            "/generate-game",
            json={
                "topic": "Photosynthesis",
                "source_text": SAMPLE_DOC,
                "question_count": 5,
                "generation_mode": "Strict Material Only",
            },
        )
        assert strict_resp.status_code == 500
        assert "Question generation failed" in strict_resp.json()["detail"]
        assert len(sessions) == sessions_before

        # AI Enhanced: uses intended fallback behavior
        ai_resp = client.post(
            "/generate-game",
            json={
                "topic": "Photosynthesis",
                "source_text": SAMPLE_DOC,
                "question_count": 5,
                "generation_mode": "AI Enhanced",
            },
        )
        assert ai_resp.status_code == 200
        assert ai_resp.json()["is_fallback"] is True
