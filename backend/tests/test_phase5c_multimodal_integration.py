"""
Automated tests for OmniQuest v1.0 Phase 5C:
Backend Multimodal Integration, Document Authority & Vision Caching.

Covers:
1. Server-side document authority (ignoring forged client source_text, partial ref HTTP 400, 403/404, delayed session binding).
2. Scanned-only uploads (PDF/DOCX/PPTX with allow_visual_only=True) vs blank rejection.
3. Text-only optimization (Case F: requires_vision_processing=False skips Vision cleanly).
4. Multimodal Vision integration across PDF, DOCX, PPTX and document-level caching.
5. Per-document concurrency coordination (no duplicate Vision calls, non-blocking global store lock, retry after failure without stuck `processing` state, TTL/eviction cache isolation).
6. Partial failure policy Cases A-F across `Strict Material Only` and `AI Enhanced`.
7. Context budget priority (Python-extracted text preserved first across units before supplementary Vision blocks).
8. Legacy topic-only & text-only compatibility + privacy-safe telemetry.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import logging
import struct
import threading
import time
import zlib
from unittest.mock import patch

import docx
import pptx
import pytest
from docx.shared import Inches
from fastapi.testclient import TestClient
from PIL import Image
from pptx.util import Inches as PptxInches
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from document_parser import ExtractedDocument, extract_document_structure
from document_store import (
    DocumentAccessError,
    DocumentNotFoundError,
    TempDocumentStore,
    get_temp_document_store,
)
from game_logic import (
    GauntletPayload,
    GenerateGameRequest,
    Question,
    expected_tier_for_stage,
)
from gemini_service import (
    AmbiguousDocumentError,
    InsufficientMaterialError,
    TopicDocumentMismatchError,
    merge_unified_document_context,
)
from main import app, session_locks, sessions, store_session
from vision_service import NormalizedVisionItem, VisionExtractionResult

client = TestClient(app)


# ---------------------------------------------------------------------------
# Local Self-Contained Helpers & Fixtures
# ---------------------------------------------------------------------------


def _make_png_bytes(width: int = 240, height: int = 180) -> bytes:
    """Create a realistic >1KB non-decorative PNG diagram image."""
    img = Image.new("RGB", (width, height))
    px = img.load()
    for y in range(height):
        for x in range(width):
            px[x, y] = ((x * 7 + y * 3) % 256, (x * 5 ^ y * 11) % 256, (y * 13 + 40) % 256)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf_bytes(pages: list[dict]) -> bytes:
    """
    Create a compact PDF with optional text and embedded XObject images per page.
    Each item in `pages` supports: `{"text": str, "image": bool}`.
    """
    writer = PdfWriter()
    for page_spec in pages:
        page = writer.add_blank_page(width=612, height=792)
        resources = DictionaryObject()
        content_cmds: list[str] = []

        txt = page_spec.get("text")
        if txt:
            font_dict = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            font_ref = writer._add_object(font_dict)
            resources[NameObject("/Font")] = DictionaryObject({NameObject("/F1"): font_ref})
            safe_txt = txt.replace("(", "\\(").replace(")", "\\)")
            content_cmds.append(f"BT /F1 12 Tf 72 720 Td ({safe_txt}) Tj ET")

        if page_spec.get("image"):
            raw_rgb = bytes([30, 140, 210] * (8 * 8))
            img_stream = DecodedStreamObject()
            img_stream.set_data(zlib.compress(raw_rgb))
            img_stream.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): pypdf_number(8),
                    NameObject("/Height"): pypdf_number(8),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                    NameObject("/BitsPerComponent"): pypdf_number(8),
                    NameObject("/Filter"): NameObject("/FlateDecode"),
                }
            )
            img_ref = writer._add_object(img_stream)
            resources[NameObject("/XObject")] = DictionaryObject({NameObject("/Im1"): img_ref})
            content_cmds.append("q 100 0 0 100 72 500 cm /Im1 Do Q")

        if resources:
            page[NameObject("/Resources")] = resources
        if content_cmds:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(content_cmds).encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def pypdf_number(val: int):
    from pypdf.generic import NumberObject

    return NumberObject(val)


def _make_docx_bytes(paragraphs: list[str], *, with_image: bool = False) -> bytes:
    doc = docx.Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    if with_image:
        img_stream = io.BytesIO(_make_png_bytes())
        doc.add_picture(img_stream, width=Inches(1.2))
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _make_pptx_bytes(slides: list[dict]) -> bytes:
    prs = pptx.Presentation()
    blank_layout = prs.slide_layouts[6]
    for s in slides:
        slide = prs.slides.add_slide(blank_layout)
        txt = s.get("text")
        if txt:
            tb = slide.shapes.add_textbox(PptxInches(0.5), PptxInches(0.5), PptxInches(6), PptxInches(1))
            tb.text_frame.text = txt
        if s.get("image"):
            slide.shapes.add_picture(
                io.BytesIO(_make_png_bytes()), PptxInches(0.5), PptxInches(2), width=PptxInches(1.5)
            )
    out = io.BytesIO()
    prs.save(out)
    return out.getvalue()


def _make_mock_payload(topic: str = "Cell Biology", count: int = 5) -> GauntletPayload:
    return GauntletPayload(
        is_valid=True,
        topic_identifiable=True,
        topic=topic,
        gauntlet=[
            Question(
                stage=i,
                tier=expected_tier_for_stage(i, count),
                question=f"Question {i} about {topic}?",
                options=[f"Option A{i}", f"Option B{i}", f"Option C{i}", f"Option D{i}"],
                correct_answer=f"Option A{i}",
                explanation=f"Explanation {i} grounded in {topic}.",
            )
            for i in range(1, count + 1)
        ],
    )


def _reset_state():
    get_temp_document_store().clear_all()
    sessions.clear()


def _vis_item(
    *,
    source_location: str,
    page_number: int | None = None,
    slide_number: int | None = None,
    asset_id: str | None = None,
    ocr_text: str | None = None,
    visual_description: str | None = None,
    status: str = "succeeded",
) -> NormalizedVisionItem:
    return NormalizedVisionItem(
        page_number=page_number,
        slide_number=slide_number,
        asset_id=asset_id,
        source_location=source_location,
        ocr_text=ocr_text,
        visual_description=visual_description,
        status=status,  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# 1. Server-Side Document Authority & Security Tests
# ---------------------------------------------------------------------------


def test_generate_game_uses_server_authoritative_document_ignoring_forged_client_source_text():
    _reset_state()
    real_pdf = _make_pdf_bytes(
        [
            {
                "text": "Mitosis produces two genetically identical daughter cells during somatic division.",
                "image": False,
            }
        ]
    )
    up = client.post(
        "/upload-document",
        files={"file": ("biology.pdf", real_pdf, "application/pdf")},
    )
    assert up.status_code == 200
    up_data = up.json()

    captured_requests: list = []
    captured_relevance: list[tuple[str | None, str | None]] = []

    def _fake_rel(topic, source_text):
        captured_relevance.append((topic, source_text))

    def _fake_gen(req):
        captured_requests.append(req)
        return _make_mock_payload("Mitosis", req.question_count)

    with patch("main.validate_topic_document_relevance", side_effect=_fake_rel), patch(
        "main.generate_gauntlet_with_gemini", side_effect=_fake_gen
    ):
        resp = client.post(
            "/generate-game",
            json={
                "topic": "Mitosis",
                "difficulty": "Medium",
                "question_count": 5,
                "generation_mode": "Strict Material Only",
                # Client tampers with source_text completely
                "source_text": "FORGED CLIENT TEXT ABOUT ANCIENT ROME EMPERORS",
                "document_id": up_data["document_id"],
                "document_token": up_data["document_token"],
            },
        )

    assert resp.status_code == 200
    assert len(captured_relevance) == 1
    assert "Mitosis produces two genetically identical daughter cells" in captured_relevance[0][1]
    assert "FORGED CLIENT TEXT" not in captured_relevance[0][1]

    assert len(captured_requests) == 1
    assert "Mitosis produces two genetically identical daughter cells" in captured_requests[0].source_text
    assert "FORGED CLIENT TEXT" not in captured_requests[0].source_text


def test_partial_document_references_rejected_without_source_text_fallback():
    _reset_state()
    up = client.post(
        "/upload-document",
        files={"file": ("notes.txt", b"Thermodynamics first law conserves energy.", "text/plain")},
    )
    assert up.status_code == 200
    doc_id = up.json()["document_id"]
    doc_token = up.json()["document_token"]

    with patch("main.generate_gauntlet_with_gemini", side_effect=AssertionError("Must not generate")):
        # document_id without document_token (even with source_text)
        r1 = client.post(
            "/generate-game",
            json={
                "topic": "Thermodynamics",
                "source_text": "Thermodynamics first law conserves energy.",
                "question_count": 5,
                "document_id": doc_id,
            },
        )
        assert r1.status_code == 400
        assert "document_token" in r1.json()["detail"]

        # document_token without document_id (even with source_text)
        r2 = client.post(
            "/generate-game",
            json={
                "topic": "Thermodynamics",
                "source_text": "Thermodynamics first law conserves energy.",
                "question_count": 5,
                "document_token": doc_token,
            },
        )
        assert r2.status_code == 400
        assert "document_id" in r2.json()["detail"]

    assert len(sessions) == 0


def test_document_wrong_token_and_unknown_id_errors_and_delayed_binding_retry():
    _reset_state()
    pdf_bytes = _make_pdf_bytes([{"text": "Krebs cycle generates NADH and FADH2 in mitochondria.", "image": True}])
    up = client.post("/upload-document", files={"file": ("krebs.pdf", pdf_bytes, "application/pdf")})
    assert up.status_code == 200
    doc_id = up.json()["document_id"]
    doc_token = up.json()["document_token"]

    bad_tok = client.post(
        "/generate-game",
        json={"question_count": 5, "document_id": doc_id, "document_token": "wrong-token"},
    )
    assert bad_tok.status_code == 403

    bad_id = client.post(
        "/generate-game",
        json={"question_count": 5, "document_id": "nonexistent-id", "document_token": doc_token},
    )
    assert bad_id.status_code == 404

    vision_ok = VisionExtractionResult(
        document_id=doc_id,
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                ocr_text="Citrate synthase initiates the citric acid cycle.",
                visual_description="Cycle diagram inside mitochondrial matrix.",
            )
        ],
    )

    # Simulate validation/mismatch failure BEFORE session binding: doc must stay unbound!
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=vision_ok), patch(
        "main.validate_topic_document_relevance",
        side_effect=TopicDocumentMismatchError("Topic does not match Krebs cycle notes."),
    ):
        fail_resp = client.post(
            "/generate-game",
            json={"topic": "Cooking", "question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
        assert fail_resp.status_code == 400
        assert len(sessions) == 0
        assert get_temp_document_store().get_metadata(doc_id, doc_token).bound_session_id is None

    # Retry succeeds and binds doc_id to created session_id; reuse afterward is 403
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=vision_ok), patch(
        "main.validate_topic_document_relevance", return_value=None
    ), patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Krebs Cycle")):
        ok_resp = client.post(
            "/generate-game",
            json={"topic": "Krebs Cycle", "question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
        assert ok_resp.status_code == 200
        sid = ok_resp.json()["session_id"]
        assert get_temp_document_store().get_metadata(doc_id, doc_token, session_id=sid).bound_session_id == sid

        reuse = client.post(
            "/generate-game",
            json={"topic": "Krebs Cycle", "question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
        assert reuse.status_code == 403


# ---------------------------------------------------------------------------
# 2. Scanned-Only Uploads & Text-Only Skip Optimization (Case F)
# ---------------------------------------------------------------------------


def test_scanned_only_pdf_docx_pptx_upload_succeeds_while_blank_rejected():
    _reset_state()
    scanned_pdf = _make_pdf_bytes([{"image": True}])
    pdf_up = client.post("/upload-document", files={"file": ("scan.pdf", scanned_pdf, "application/pdf")})
    assert pdf_up.status_code == 200
    p_data = pdf_up.json()
    assert p_data["text"] == ""
    assert p_data["is_scanned_only"] is True
    assert p_data["has_visual_content"] is True
    assert p_data["document_id"] and p_data["document_token"]

    scanned_docx = _make_docx_bytes([], with_image=True)
    docx_up = client.post(
        "/upload-document",
        files={"file": ("scan.docx", scanned_docx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    )
    assert docx_up.status_code == 200
    assert docx_up.json()["is_scanned_only"] is True
    assert docx_up.json()["has_visual_content"] is True

    scanned_pptx = _make_pptx_bytes([{"image": True}])
    pptx_up = client.post(
        "/upload-document",
        files={"file": ("scan.pptx", scanned_pptx, "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
    )
    assert pptx_up.status_code == 200
    assert pptx_up.json()["is_scanned_only"] is True
    assert pptx_up.json()["has_visual_content"] is True

    # Truly blank PDF still rejected with 400 and does not remain in store
    store_count_before = get_temp_document_store().count()
    blank_pdf = _make_pdf_bytes([{}])
    blank_up = client.post("/upload-document", files={"file": ("empty.pdf", blank_pdf, "application/pdf")})
    assert blank_up.status_code == 400
    assert get_temp_document_store().count() == store_count_before


def test_scanned_only_pdf_end_to_end_vision_to_generation_and_text_only_skips_vision():
    _reset_state()

    # Part A: Text-only PDF skips Vision completely (Case F: 0 Vision calls)
    text_pdf = _make_pdf_bytes([{"text": "Ohm's Law states V equals I times R in electrical circuits."}])
    t_up = client.post("/upload-document", files={"file": ("ohm.pdf", text_pdf, "application/pdf")}).json()

    with patch(
        "gemini_service.extract_visual_context_with_gemini",
        side_effect=AssertionError("Vision must not be called for text-only document"),
    ), patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Ohm's Law")) as gen_mock:
        t_resp = client.post(
            "/generate-game",
            json={
                "question_count": 5,
                "generation_mode": "Strict Material Only",
                "document_id": t_up["document_id"],
                "document_token": t_up["document_token"],
            },
        )
    assert t_resp.status_code == 200
    assert "Law states V equals I times R" in gen_mock.call_args.args[0].source_text

    # Part B: Scanned-only PDF with empty source_text and no topic extracts via Vision
    scanned_pdf = _make_pdf_bytes([{"image": True}])
    s_up = client.post("/upload-document", files={"file": ("handwritten.pdf", scanned_pdf, "application/pdf")}).json()
    s_vision = VisionExtractionResult(
        document_id=s_up["document_id"],
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                ocr_text="Handwritten note: Faradays law of electromagnetic induction.",
                visual_description="Sketch of coil and moving magnet inducing current.",
            )
        ],
    )
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=s_vision) as vis_mock, patch(
        "main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Electromagnetic Induction")
    ) as s_gen_mock:
        s_resp = client.post(
            "/generate-game",
            json={
                "question_count": 5,
                "generation_mode": "Strict Material Only",
                "source_text": "",
                "document_id": s_up["document_id"],
                "document_token": s_up["document_token"],
            },
        )
    assert s_resp.status_code == 200
    assert vis_mock.call_count == 1
    assert "Faradays law of electromagnetic induction" in s_gen_mock.call_args.args[0].source_text


def test_docx_and_pptx_multimodal_reachability_calls_vision_and_merges():
    _reset_state()
    docx_bytes = _make_docx_bytes(["Newton's Second Law relates force, mass, and acceleration."], with_image=True)
    pptx_bytes = _make_pptx_bytes([{"text": "Slide title: Plate Tectonics", "image": True}])

    d_up = client.post(
        "/upload-document",
        files={"file": ("physics.docx", docx_bytes, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
    ).json()
    p_up = client.post(
        "/upload-document",
        files={"file": ("geology.pptx", pptx_bytes, "application/vnd.openxmlformats-officedocument.presentationml.presentation")},
    ).json()

    def _vis_for(prepared, **_kwargs):
        first_asset = prepared.images[0].asset_id
        return VisionExtractionResult(
            document_id=prepared.document_id,
            status="completed",
            items=[
                _vis_item(
                    source_location="embedded_diagram:1",
                    asset_id=first_asset,
                    visual_description="Force vectors acting on block diagram (F=ma).",
                )
            ],
        )

    with patch("gemini_service.extract_visual_context_with_gemini", side_effect=_vis_for) as vis_mock, patch(
        "main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Physics")
    ) as gen_mock:
        d_resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": d_up["document_id"], "document_token": d_up["document_token"]},
        )
        p_resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": p_up["document_id"], "document_token": p_up["document_token"]},
        )

    assert d_resp.status_code == 200
    assert p_resp.status_code == 200
    assert vis_mock.call_count == 2
    assert "Force vectors acting on block diagram" in gen_mock.call_args_list[0].args[0].source_text
    assert "Slide title: Plate Tectonics" in gen_mock.call_args_list[1].args[0].source_text
    assert "Force vectors acting on block diagram" in gen_mock.call_args_list[1].args[0].source_text


# ---------------------------------------------------------------------------
# 3. Document-Level Vision Caching, Concurrency, Eviction & Retry Safety
# ---------------------------------------------------------------------------


def test_vision_caching_avoids_duplicate_call_on_retry_and_coalesces_concurrent_requests():
    _reset_state()
    pdf_bytes = _make_pdf_bytes([{"text": "DNA replication is semiconservative.", "image": True}])
    up = client.post("/upload-document", files={"file": ("dna.pdf", pdf_bytes, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    vis_calls = 0
    vis_lock = threading.Lock()
    entered_event = threading.Event()
    release_event = threading.Event()

    def _slow_vision(prepared, **_kwargs):
        nonlocal vis_calls
        with vis_lock:
            vis_calls += 1
        entered_event.set()
        release_event.wait(timeout=5.0)
        return VisionExtractionResult(
            document_id=prepared.document_id,
            status="completed",
            items=[
                _vis_item(
                    source_location="pdf_page:1",
                    page_number=1,
                    ocr_text="Helicase unwinds double helix at replication fork.",
                )
            ],
        )

    store = get_temp_document_store()

    # Concurrent duplicate execution on same document coalesces onto ONE Vision call
    from main import _resolve_authoritative_document

    with patch("gemini_service.extract_visual_context_with_gemini", side_effect=_slow_vision):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_resolve_authoritative_document, doc_id, doc_token)
            assert entered_event.wait(timeout=2.0)

            # While thread 1 is blocked in slow Vision, another document can be stored immediately
            # proving TempDocumentStore._lock is NOT held during Vision calls!
            t0 = time.monotonic()
            other_id, _ = store.put(b"Other text document", "txt")
            assert (time.monotonic() - t0) < 0.25
            assert other_id is not None

            f2 = pool.submit(_resolve_authoritative_document, doc_id, doc_token)
            time.sleep(0.05)
            release_event.set()

            ctx1, hit1 = f1.result(timeout=5.0)
            ctx2, hit2 = f2.result(timeout=5.0)

    assert vis_calls == 1
    assert {hit1, hit2} == {False, True}
    assert "Helicase unwinds double helix" in ctx1.unified_text
    assert ctx2.unified_text == ctx1.unified_text

    # Subsequent API retry (after pre-binding error or cache check) hits cache with 0 extra Vision calls
    with patch(
        "gemini_service.extract_visual_context_with_gemini",
        side_effect=AssertionError("Should hit cached unified_context"),
    ), patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("DNA Replication")):
        resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
    assert resp.status_code == 200


def test_failed_vision_processing_resets_cleanly_and_allows_retry():
    _reset_state()
    pdf_bytes = _make_pdf_bytes([{"image": True}])
    up = client.post("/upload-document", files={"file": ("retry.pdf", pdf_bytes, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    # Attempt 1: Vision raises unexpected exception
    with patch("gemini_service.extract_visual_context_with_gemini", side_effect=RuntimeError("Transient 503")):
        r1 = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
    assert r1.status_code == 502
    assert len(sessions) == 0

    rec = get_temp_document_store().get_metadata(doc_id, doc_token)
    assert rec.vision_status == "failed"
    assert rec.bound_session_id is None

    # Attempt 2: Retry recovers cleanly and succeeds
    recovered = VisionExtractionResult(
        document_id=doc_id,
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                ocr_text="Recovered scanned notes on cellular respiration and ATP yield.",
            )
        ],
    )
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=recovered), patch(
        "main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Respiration")
    ):
        r2 = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
    assert r2.status_code == 200
    assert len(sessions) == 1


def test_eviction_and_ttl_expiry_isolate_vision_cache(tmp_path):
    store = TempDocumentStore(ttl_seconds=0.05, max_docs=2, root_dir=tmp_path)
    doc_a, tok_a = store.put(b"Alpha doc", "txt", ExtractedDocument(filename="a.txt", file_format="txt", text="Alpha doc", unit_count=1))
    called = 0

    def _proc(raw: bytes, doc):
        nonlocal called
        called += 1
        return None, merge_unified_document_context(doc, document_id=doc_a)

    ctx, hit = store.get_or_process_unified_context(doc_a, tok_a, _proc)
    assert hit is False and called == 1

    # After TTL expires, access returns 404 (cache not returned)
    time.sleep(0.08)
    from document_store import DocumentNotFoundError

    with pytest.raises(DocumentNotFoundError):
        store.get_or_process_unified_context(doc_a, tok_a, _proc)

    # Eviction test on new store with max_docs=1
    store2 = TempDocumentStore(ttl_seconds=60.0, max_docs=1, root_dir=tmp_path / "evict")
    d1, t1 = store2.put(b"One", "txt", ExtractedDocument(filename="1.txt", file_format="txt", text="One", unit_count=1))
    store2.get_or_process_unified_context(d1, t1, _proc)
    _d2, _t2 = store2.put(b"Two", "txt", ExtractedDocument(filename="2.txt", file_format="txt", text="Two", unit_count=1))
    with pytest.raises(DocumentNotFoundError):
        store2.get_or_process_unified_context(d1, t1, _proc)


# ---------------------------------------------------------------------------
# 4. Partial Failure Policy Cases A-E Across Modes
# ---------------------------------------------------------------------------


def test_partial_failure_cases_b_c_d_e_strict_and_ai_enhanced():
    _reset_state()

    # Case D: All batches fail -> 502, NO fallback gauntlet, NO session, even in AI Enhanced!
    scanned_pdf = _make_pdf_bytes([{"image": True}])
    d_up = client.post("/upload-document", files={"file": ("fail.pdf", scanned_pdf, "application/pdf")}).json()
    failed_vis = VisionExtractionResult(
        document_id=d_up["document_id"],
        status="failed",
        failed_batch_count=1,
        missing_locations=["pdf_page:1"],
        error_summary="1 of 1 Vision batches failed.",
    )
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=failed_vis), patch(
        "main.generate_gauntlet_with_gemini", side_effect=AssertionError("Must not generate or fallback on total Vision failure")
    ):
        r_d = client.post(
            "/generate-game",
            json={
                "topic": "Biology",
                "generation_mode": "AI Enhanced",
                "question_count": 5,
                "document_id": d_up["document_id"],
                "document_token": d_up["document_token"],
            },
        )
    assert r_d.status_code == 502
    assert len(sessions) == 0

    # Case E: Scanned-only yields only unreadable items (0 usable evidence) -> 400, NO fallback, NO session
    e_up = client.post("/upload-document", files={"file": ("blurry.pdf", scanned_pdf, "application/pdf")}).json()
    unreadable_vis = VisionExtractionResult(
        document_id=e_up["document_id"],
        status="completed",
        items=[_vis_item(source_location="pdf_page:1", page_number=1, status="uninterpretable")],
    )
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=unreadable_vis), patch(
        "main.generate_gauntlet_with_gemini", side_effect=AssertionError("Must not generate on unreadable visual doc")
    ):
        r_e = client.post(
            "/generate-game",
            json={
                "topic": "Biology",
                "generation_mode": "AI Enhanced",
                "question_count": 5,
                "document_id": e_up["document_id"],
                "document_token": e_up["document_token"],
            },
        )
    assert r_e.status_code == 400
    assert len(sessions) == 0

    # Case B: partially_completed WITH usable surviving evidence -> succeeds preserving warnings
    mixed_pdf = _make_pdf_bytes(
        [
            {"text": "Enzyme kinetics describes reaction velocity via Michaelis-Menten equation.", "image": True},
            {"image": True},
        ]
    )
    b_up = client.post("/upload-document", files={"file": ("enzymes.pdf", mixed_pdf, "application/pdf")}).json()
    partial_ok_vis = VisionExtractionResult(
        document_id=b_up["document_id"],
        status="partially_completed",
        failed_batch_count=1,
        missing_locations=["pdf_page:2"],
        warnings=["Batch 2 failed; pdf_page:2 missing."],
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                visual_description="Hyperbolic substrate saturation curve showing Vmax and Km.",
            )
        ],
    )
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=partial_ok_vis), patch(
        "main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Enzyme Kinetics")
    ) as gen_b:
        r_b = client.post(
            "/generate-game",
            json={
                "question_count": 5,
                "generation_mode": "Strict Material Only",
                "document_id": b_up["document_id"],
                "document_token": b_up["document_token"],
            },
        )
    assert r_b.status_code == 200
    assert "Michaelis-Menten" in gen_b.call_args.args[0].source_text
    assert "Vmax and Km" in gen_b.call_args.args[0].source_text

    # Case C: partially_completed with INSUFFICIENT remaining evidence (<60 usable chars)
    stub_pdf = _make_pdf_bytes([{"text": "Fig 1.", "image": True}, {"image": True}])
    c_up = client.post("/upload-document", files={"file": ("stub.pdf", stub_pdf, "application/pdf")}).json()
    partial_tiny_vis = VisionExtractionResult(
        document_id=c_up["document_id"],
        status="partially_completed",
        failed_batch_count=1,
        missing_locations=["pdf_page:2"],
        items=[_vis_item(source_location="pdf_page:1", page_number=1, status="uninterpretable")],
    )
    # Strict Material Only rejects with HTTP 400 (no fallback, no session) and leaves doc unbound
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=partial_tiny_vis):
        r_c_strict = client.post(
            "/generate-game",
            json={
                "topic": "Biochemistry",
                "generation_mode": "Strict Material Only",
                "question_count": 5,
                "document_id": c_up["document_id"],
                "document_token": c_up["document_token"],
            },
        )
    assert r_c_strict.status_code == 400

    # AI Enhanced WITH topic can supplement carefully (whereas without topic it rejects 400)
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=partial_tiny_vis):
        r_c_no_topic = client.post(
            "/generate-game",
            json={
                "generation_mode": "AI Enhanced",
                "question_count": 5,
                "document_id": c_up["document_id"],
                "document_token": c_up["document_token"],
            },
        )
        assert r_c_no_topic.status_code == 400

    with patch("gemini_service.extract_visual_context_with_gemini", return_value=partial_tiny_vis), patch(
        "main.validate_topic_document_relevance", return_value=None
    ), patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Biochemistry")):
        r_c_ai = client.post(
            "/generate-game",
            json={
                "topic": "Biochemistry",
                "generation_mode": "AI Enhanced",
                "question_count": 5,
                "document_id": c_up["document_id"],
                "document_token": c_up["document_token"],
            },
        )
        assert r_c_ai.status_code == 200


# ---------------------------------------------------------------------------
# 5. Context Budget Priority, Legacy Compatibility & Privacy Telemetry
# ---------------------------------------------------------------------------


def test_merge_unified_context_prioritizes_python_text_ahead_of_large_vision_descriptions():
    pdf_bytes = _make_pdf_bytes(
        [
            {"text": "PAGE_ONE_PYTHON_FACT: Ribosomes synthesize proteins.", "image": True},
            {"text": "PAGE_TWO_PYTHON_FACT: Golgi apparatus packages vesicles.", "image": False},
        ]
    )
    extracted = extract_document_structure(pdf_bytes, "priority.pdf")
    huge_vision = VisionExtractionResult(
        document_id="doc_prio",
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                visual_description="LARGE_VISION_DESCRIPTION " * 25,  # >500 chars
            )
        ],
    )

    unified = merge_unified_document_context(
        extracted,
        vision_result=huge_vision,
        document_id="doc_prio",
        max_chars=180,
    )
    assert "PAGE_ONE_PYTHON_FACT" in unified.unified_text
    assert "PAGE_TWO_PYTHON_FACT" in unified.unified_text
    assert "LARGE_VISION_DESCRIPTION" not in unified.unified_text
    assert unified.truncated is True
    assert unified.char_count <= 180
    assert any("vision" in loc.lower() or "page" in loc.lower() for loc in unified.omitted_locations)
    assert any("character budget" in w for w in unified.warnings)


def test_legacy_topic_only_and_source_text_only_compatibility_and_privacy_telemetry(caplog):
    _reset_state()

    # Legacy topic-only
    with patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Astronomy")):
        r_topic = client.post("/generate-game", json={"topic": "Astronomy", "question_count": 5})
    assert r_topic.status_code == 200

    # Legacy source_text-only
    with patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Photosynthesis")):
        r_text = client.post(
            "/generate-game",
            json={"source_text": "Chloroplasts convert light energy into glucose.", "question_count": 5},
        )
    assert r_text.status_code == 200

    # Privacy-safe perf.generate_game telemetry for document_id flow
    caplog.set_level(logging.INFO)
    scanned_pdf = _make_pdf_bytes([{"image": True}])
    up = client.post("/upload-document", files={"file": ("secret_patient_notes.pdf", scanned_pdf, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]
    secret_vision = VisionExtractionResult(
        document_id=doc_id,
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                ocr_text="SUPER_PRIVATE_OCR_PAYLOAD_999",
                visual_description="SUPER_PRIVATE_VISUAL_DESC_888",
            )
        ],
        usage_totals={"prompt_token_count": 120, "candidates_token_count": 40, "thoughts_token_count": 0},
    )

    caplog.clear()
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=secret_vision), patch(
        "main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Medicine")
    ):
        r_doc = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )
    assert r_doc.status_code == 200

    perf_logs = [rec.message for rec in caplog.records if rec.message.startswith("perf.generate_game ")]
    assert perf_logs
    perf_json_str = perf_logs[-1]
    parsed = json.loads(perf_json_str.split("perf.generate_game ", 1)[1])
    assert parsed["used_document_reference"] is True
    assert parsed["vision_status"] == "completed"
    assert parsed["vision_cache_hit"] is False
    assert parsed["usage"]["vision"]["prompt_token_count"] == 120

    # Ensure no sensitive material leaked anywhere into logs
    assert doc_id not in caplog.text
    assert doc_token not in caplog.text
    assert "secret_patient_notes.pdf" not in caplog.text
    assert "SUPER_PRIVATE_OCR_PAYLOAD_999" not in caplog.text
    assert "SUPER_PRIVATE_VISUAL_DESC_888" not in caplog.text


# ---------------------------------------------------------------------------
# 6. Targeted Hardening Regression Tests (Race, In-Flight Eviction, Validation)
# ---------------------------------------------------------------------------


def test_concurrent_generate_game_race_to_bind_same_document_prevents_orphaned_session():
    _reset_state()
    session_locks.clear()

    pdf_bytes = _make_pdf_bytes(
        [{"text": "Photosynthesis converts light energy into chemical energy inside chloroplasts."}]
    )
    up = client.post("/upload-document", files={"file": ("race.pdf", pdf_bytes, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    barrier = threading.Barrier(2, timeout=5.0)

    def _barrier_gen(req):
        barrier.wait()
        return _make_mock_payload("Photosynthesis", req.question_count)

    with patch("main.generate_gauntlet_with_gemini", side_effect=_barrier_gen):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                client.post,
                "/generate-game",
                json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
            )
            f2 = pool.submit(
                client.post,
                "/generate-game",
                json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
            )
            r1 = f1.result(timeout=5.0)
            r2 = f2.result(timeout=5.0)

    assert {r1.status_code, r2.status_code} == {200, 403}
    winner_resp = r1 if r1.status_code == 200 else r2
    win_sid = winner_resp.json()["session_id"]

    assert list(sessions.keys()) == [win_sid]
    assert sessions[win_sid]["document_id"] == doc_id
    assert len(session_locks) == 0


def test_document_evicted_during_generation_returns_404_and_leaves_no_session():
    _reset_state()
    session_locks.clear()

    pdf_bytes = _make_pdf_bytes([{"text": "Osmosis moves solvent molecules across a semipermeable membrane."}])
    up = client.post("/upload-document", files={"file": ("osmosis.pdf", pdf_bytes, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    def _evict_during_gen(req):
        get_temp_document_store().delete(doc_id)
        return _make_mock_payload("Osmosis", req.question_count)

    with patch("main.generate_gauntlet_with_gemini", side_effect=_evict_during_gen):
        resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )

    assert resp.status_code == 404
    assert len(sessions) == 0
    assert len(session_locks) == 0


def test_binding_failure_after_session_storage_rolls_back_only_new_session():
    _reset_state()
    session_locks.clear()

    existing_sid = store_session(_make_mock_payload("Existing Topic"), difficulty="Medium")
    existing_lock = threading.Lock()
    session_locks[existing_sid] = existing_lock

    pdf_bytes = _make_pdf_bytes([{"text": "Cellular respiration oxidizes glucose into ATP and carbon dioxide."}])
    up = client.post("/upload-document", files={"file": ("resp.pdf", pdf_bytes, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    with patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Respiration")), patch.object(
        get_temp_document_store(),
        "verify_and_bind_session",
        side_effect=DocumentAccessError("Simulated binding failure"),
    ):
        resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )

    assert resp.status_code == 403
    assert list(sessions.keys()) == [existing_sid]
    assert session_locks.get(existing_sid) is existing_lock
    assert len(session_locks) == 1


def test_in_flight_eviction_during_processor_fn_raises_404_and_never_caches(tmp_path):
    store = TempDocumentStore(ttl_seconds=60.0, max_docs=5, root_dir=tmp_path)
    doc = ExtractedDocument(filename="a.txt", file_format="txt", text="Alpha", unit_count=1)
    doc_id, doc_tok = store.put(b"Alpha", "txt", doc)
    rec = store.get_metadata(doc_id, doc_tok)

    entered = threading.Event()
    release = threading.Event()

    def _proc(raw: bytes, ed):
        entered.set()
        release.wait(timeout=5.0)
        return None, merge_unified_document_context(ed, document_id=doc_id)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        fut = pool.submit(store.get_or_process_unified_context, doc_id, doc_tok, _proc)
        assert entered.wait(timeout=2.0)
        assert store.delete(doc_id) is True
        release.set()
        with pytest.raises(DocumentNotFoundError):
            fut.result(timeout=2.0)

    assert rec.evicted is True
    assert rec.unified_context is None
    assert rec.vision_status != "processing"


def test_in_flight_ttl_expiry_during_processor_fn_rejects_stale_result(tmp_path):
    store = TempDocumentStore(ttl_seconds=60.0, max_docs=5, root_dir=tmp_path)
    doc = ExtractedDocument(filename="ttl.txt", file_format="txt", text="Beta", unit_count=1)
    doc_id, doc_tok = store.put(b"Beta", "txt", doc)
    rec = store.get_metadata(doc_id, doc_tok)

    def _expiring_proc(raw: bytes, ed):
        # Force deterministic expiry while processor_fn is executing without sleeping
        rec.expires_at = time.monotonic() - 1.0
        return None, merge_unified_document_context(ed, document_id=doc_id)

    with pytest.raises(DocumentNotFoundError):
        store.get_or_process_unified_context(doc_id, doc_tok, _expiring_proc)

    assert rec.unified_context is None
    assert rec.vision_status != "processing"


def test_waiter_wakes_promptly_on_eviction_without_hang_or_stuck_processing(tmp_path):
    store = TempDocumentStore(ttl_seconds=60.0, max_docs=5, root_dir=tmp_path)
    doc = ExtractedDocument(filename="wait.txt", file_format="txt", text="Gamma", unit_count=1)
    doc_id, doc_tok = store.put(b"Gamma", "txt", doc)
    rec = store.get_metadata(doc_id, doc_tok)

    entered = threading.Event()
    release = threading.Event()

    def _slow_proc(raw: bytes, ed):
        entered.set()
        release.wait(timeout=5.0)
        return None, merge_unified_document_context(ed, document_id=doc_id)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(store.get_or_process_unified_context, doc_id, doc_tok, _slow_proc)
        assert entered.wait(timeout=2.0)

        f2 = pool.submit(store.get_or_process_unified_context, doc_id, doc_tok, _slow_proc)
        time.sleep(0.05)

        t_del = time.monotonic()
        assert store.delete(doc_id) is True

        # Waiter must wake promptly rather than waiting for full 1s polling timeout
        with pytest.raises(DocumentNotFoundError):
            f2.result(timeout=0.5)
        assert (time.monotonic() - t_del) < 0.5

        release.set()
        with pytest.raises(DocumentNotFoundError):
            f1.result(timeout=2.0)

    assert rec.vision_status != "processing"
    assert rec.unified_context is None


def test_base_exception_during_processing_notifies_waiter_and_allows_retry(tmp_path):
    class _SimulatedCancel(BaseException):
        pass

    store = TempDocumentStore(ttl_seconds=60.0, max_docs=5, root_dir=tmp_path)
    doc = ExtractedDocument(filename="cancel.txt", file_format="txt", text="Delta", unit_count=1)
    doc_id, doc_tok = store.put(b"Delta", "txt", doc)
    rec = store.get_metadata(doc_id, doc_tok)

    entered = threading.Event()
    release = threading.Event()
    calls = 0

    def _cancel_then_succeed(raw: bytes, ed):
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            release.wait(timeout=5.0)
            raise _SimulatedCancel("cancelled")
        return None, merge_unified_document_context(ed, document_id=doc_id)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(store.get_or_process_unified_context, doc_id, doc_tok, _cancel_then_succeed)
        assert entered.wait(timeout=2.0)

        f2 = pool.submit(store.get_or_process_unified_context, doc_id, doc_tok, _cancel_then_succeed)
        time.sleep(0.05)
        release.set()

        with pytest.raises(_SimulatedCancel):
            f1.result(timeout=2.0)

        ctx2, hit2 = f2.result(timeout=2.0)

    assert calls == 2
    assert hit2 is False
    assert "Delta" in ctx2.unified_text
    assert rec.vision_status != "processing"


def test_whitespace_only_document_reference_does_not_bypass_empty_source_validation():
    with pytest.raises(ValidationError):
        GenerateGameRequest(topic="Physics", document_id="   ", source_text="   ")

    with pytest.raises(ValidationError):
        GenerateGameRequest(topic="Physics", document_token="   ", source_text="")

    # Valid paired opaque credentials retain identity and allow empty source_text
    req = GenerateGameRequest(
        document_id="doc_abc_123",
        document_token="tok_xyz_789",
        source_text="   ",
    )
    assert req.document_id == "doc_abc_123"
    assert req.document_token == "tok_xyz_789"
    assert req.source_text is None


def test_partial_processing_privacy_telemetry_reports_counts_without_leaking_content(caplog):
    _reset_state()
    caplog.set_level(logging.INFO)

    mixed_pdf = _make_pdf_bytes(
        [
            {"text": "Enzymes lower activation energy cleanly during biochemical catalysis.", "image": True},
            {"image": True},
        ]
    )
    up = client.post("/upload-document", files={"file": ("secret_enzymes.pdf", mixed_pdf, "application/pdf")}).json()
    doc_id, doc_token = up["document_id"], up["document_token"]

    partial_vis = VisionExtractionResult(
        document_id=doc_id,
        status="partially_completed",
        failed_batch_count=1,
        missing_locations=["SECRET_PAGE_LOCATION_2"],
        items=[
            _vis_item(
                source_location="SECRET_PAGE_LOCATION_1",
                page_number=1,
                ocr_text="SECRET_OCR_SNIPPET " * 20,
            )
        ],
    )

    orig_merge = merge_unified_document_context

    def _capped_merge(extracted_doc, **kwargs):
        return orig_merge(extracted_doc, max_chars=95, **kwargs)

    caplog.clear()
    with patch("gemini_service.extract_visual_context_with_gemini", return_value=partial_vis), patch(
        "gemini_service.merge_unified_document_context", side_effect=_capped_merge
    ), patch("main.generate_gauntlet_with_gemini", return_value=_make_mock_payload("Enzymes")):
        resp = client.post(
            "/generate-game",
            json={"question_count": 5, "document_id": doc_id, "document_token": doc_token},
        )

    assert resp.status_code == 200
    perf_logs = [rec.message for rec in caplog.records if rec.message.startswith("perf.generate_game ")]
    assert perf_logs
    parsed = json.loads(perf_logs[-1].split("perf.generate_game ", 1)[1])

    assert parsed["vision_status"] == "partially_completed"
    assert parsed["vision_cache_hit"] is False
    assert parsed["vision_missing_location_count"] == 1
    assert parsed["unified_context_truncated"] is True
    assert parsed["unified_omitted_location_count"] >= 2

    # Zero sensitive location strings, document refs, filenames, or OCR strings logged
    assert "SECRET_PAGE_LOCATION_1" not in caplog.text
    assert "SECRET_PAGE_LOCATION_2" not in caplog.text
    assert "SECRET_OCR_SNIPPET" not in caplog.text
    assert "secret_enzymes.pdf" not in caplog.text
    assert doc_id not in caplog.text
    assert doc_token not in caplog.text


def test_unified_context_budget_prioritizes_valid_findings_over_uninterpretable_notes():
    scanned_pdf = _make_pdf_bytes([{"image": True}, {"image": True}])
    extracted = extract_document_structure(scanned_pdf, "notes.pdf", allow_visual_only=True)

    vis = VisionExtractionResult(
        document_id="doc_prio2",
        status="completed",
        items=[
            _vis_item(
                source_location="pdf_page:1",
                page_number=1,
                status="uninterpretable",
            ),
            NormalizedVisionItem(
                page_number=2,
                slide_number=None,
                asset_id=None,
                source_location="pdf_page:2",
                equation_interpretation="F = m * a (Newton's second law)",
                status="succeeded",
            ),
        ],
    )

    # Budget fits Page 2's valid equation block (~68 chars) + [Page 2] header, but NOT Page 1's [Visual Note] too
    unified = merge_unified_document_context(
        extracted,
        vision_result=vis,
        document_id="doc_prio2",
        max_chars=90,
    )

    assert "F = m * a" in unified.unified_text
    assert "Visual content could not be interpreted" not in unified.unified_text
    assert unified.truncated is True
    assert unified.char_count <= 90
    assert "pdf_page:1 (vision)" in unified.omitted_locations
    assert any("character budget" in w for w in unified.warnings)
