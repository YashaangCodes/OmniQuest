"""
Automated tests for OmniQuest v1.0 Phase 5B: Gemini Vision Batch Extractor & Unified Context Merger.

All tests mock `client.models.generate_content` and consume zero live Gemini API quota.
"""

from __future__ import annotations

import concurrent.futures
import io
import json
import logging
from unittest.mock import MagicMock, patch

import pptx
import pytest
from google.genai import types
from PIL import Image, ImageDraw
from pptx.util import Inches as PptxInches
from pypdf import PdfWriter
from pypdf.generic import (
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from document_parser import extract_document_structure
from gemini_service import (
    GEMINI_MODEL,
    bind_request_telemetry,
    extract_visual_context_with_gemini,
    merge_unified_document_context,
    reset_request_telemetry,
)
from vision_service import (
    MAX_ALLOWED_VISION_CONCURRENCY,
    VisionBatchResponse,
    VisionExtractedItem,
)
from visual_extractor import prepare_visual_context


def _make_diagram_png(width: int = 160, height: int = 100) -> bytes:
    im = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(im)
    for x in range(0, width, 16):
        draw.rectangle([x, 10, x + 10, height - 10], fill=((x * 11) % 255, 90, 180))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf(page_specs: list[dict[str, object]]) -> bytes:
    writer = PdfWriter()
    for spec in page_specs:
        page = writer.add_blank_page(width=612, height=792)
        resources = DictionaryObject()
        cmds: list[str] = []

        if spec.get("text"):
            font_dict = DictionaryObject(
                {
                    NameObject("/Type"): NameObject("/Font"),
                    NameObject("/Subtype"): NameObject("/Type1"),
                    NameObject("/BaseFont"): NameObject("/Helvetica"),
                }
            )
            resources[NameObject("/Font")] = DictionaryObject(
                {NameObject("/F1"): writer._add_object(font_dict)}
            )
            safe_txt = str(spec["text"]).replace("(", "").replace(")", "")
            cmds.append(f"BT /F1 12 Tf 72 720 Td ({safe_txt}) Tj ET")

        if spec.get("image"):
            img_stream = DecodedStreamObject()
            img_stream.set_data(b"\x12\x34\x56" * 20)
            img_stream.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(300),
                    NameObject("/Height"): NumberObject(200),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                }
            )
            resources[NameObject("/XObject")] = DictionaryObject(
                {NameObject("/Im1"): writer._add_object(img_stream)}
            )
            cmds.append("q 300 0 0 200 50 300 cm /Im1 Do Q")

        page[NameObject("/Resources")] = resources
        if cmds:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(cmds).encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _usage_obj(prompt: int = 100, cand: int = 40, thoughts: int = 5) -> MagicMock:
    return MagicMock(
        prompt_token_count=prompt,
        candidates_token_count=cand,
        thoughts_token_count=thoughts,
    )


# ---------------------------------------------------------------------------
# 1. PDF Vision Batching, Part.from_bytes & Media Resolution
# ---------------------------------------------------------------------------


def test_pdf_vision_batches_mime_media_resolution_and_sdk_config():
    pdf_bytes = _make_pdf(
        [
            {"text": "Page 1 printed intro paragraph on chlorophyll"},
            {"image": True},  # Page 2 scanned only -> triggers HIGH resolution for batch 1
            {"text": "Page 3 text layer", "image": True},  # Mixed page -> MEDIUM for batch 2
        ]
    )
    extracted = extract_document_structure(pdf_bytes, "biology.pdf")
    prepared = prepare_visual_context(pdf_bytes, extracted, document_id="doc-pdf-1", pages_per_batch=2)
    assert len(prepared.pdf_batches) == 2

    batch1_resp = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(
                    page_number=1,
                    visual_description="Chloroplast cross-section diagram.",
                    diagram_relationships="Light enters -> Thylakoid -> ATP + NADPH -> Calvin Cycle.",
                    confidence="high",
                ),
                VisionExtractedItem(
                    page_number=2,
                    ocr_text="Handwritten note: Photolysis splits H2O into O2.",
                    equation_interpretation="2 H2O -> 4 H+ + 4 e- + O2",
                    confidence="high",
                ),
            ]
        ),
        usage_metadata=_usage_obj(1200, 180, 10),
    )
    batch2_resp = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(
                    page_number=3,
                    chart_interpretation="Absorption peaks at 430nm (blue) and 662nm (red).",
                    confidence="medium",
                )
            ]
        ),
        usage_metadata=_usage_obj(900, 90, 5),
    )

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [batch1_resp, batch2_resp]

    result = extract_visual_context_with_gemini(prepared, client=mock_client)

    assert mock_client.models.generate_content.call_count == 2
    assert result.status == "completed"
    assert result.failed_batch_count == 0
    assert result.pages_processed == [1, 2, 3]
    assert result.usage_totals == {
        "prompt_token_count": 2100,
        "candidates_token_count": 270,
        "thoughts_token_count": 15,
    }

    # Verify exact SDK call arguments for Batch 1 (HIGH due to scanned Page 2)
    call1 = mock_client.models.generate_content.call_args_list[0]
    assert call1.kwargs["model"] == GEMINI_MODEL
    contents1 = call1.kwargs["contents"]
    assert isinstance(contents1[0], str)
    assert "Page 1 printed intro paragraph on chlorophyll" in contents1[0]
    pdf_part1: types.Part = contents1[1]
    assert pdf_part1.inline_data.mime_type == "application/pdf"
    assert pdf_part1.inline_data.data == prepared.pdf_batches[0].pdf_bytes
    assert pdf_part1.media_resolution.level == types.PartMediaResolutionLevel.MEDIA_RESOLUTION_HIGH

    cfg1: types.GenerateContentConfig = call1.kwargs["config"]
    assert cfg1.response_schema is VisionBatchResponse
    assert cfg1.thinking_config.thinking_level == types.ThinkingLevel.MINIMAL
    assert cfg1.http_options.retry_options.attempts == 1

    # Batch 2 has no scanned-only page -> MEDIUM resolution
    pdf_part2: types.Part = mock_client.models.generate_content.call_args_list[1].kwargs["contents"][1]
    assert pdf_part2.inline_data.mime_type == "application/pdf"
    assert pdf_part2.media_resolution.level == types.PartMediaResolutionLevel.MEDIA_RESOLUTION_MEDIUM


# ---------------------------------------------------------------------------
# 2. OOXML Image Deduplication, MIME Types & Unified Merger
# ---------------------------------------------------------------------------


def test_ooxml_image_deduplication_and_unified_context_merging():
    diagram = _make_diagram_png(200, 120)
    prs = pptx.Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[6])
    s1.shapes.add_textbox(PptxInches(1), PptxInches(0.5), PptxInches(4), PptxInches(1)).text_frame.text = (
        "Cellular respiration breaks down glucose to produce ATP."
    )
    s1.shapes.add_picture(io.BytesIO(diagram), PptxInches(1), PptxInches(2))

    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    s2.shapes.add_textbox(PptxInches(1), PptxInches(0.5), PptxInches(4), PptxInches(1)).text_frame.text = (
        "Review slide referencing the exact same pathway diagram."
    )
    s2.shapes.add_picture(io.BytesIO(diagram), PptxInches(1), PptxInches(2))

    raw = io.BytesIO()
    prs.save(raw)
    pptx_bytes = raw.getvalue()

    extracted = extract_document_structure(pptx_bytes, "respiration.pptx")
    prepared = prepare_visual_context(pptx_bytes, extracted, document_id="doc-pptx-1")

    asset_id = prepared.images[0].asset_id
    mock_resp = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(
                    asset_id=asset_id,
                    # First line duplicates Slide 1 extracted text (>=20 chars); second line is net-new!
                    ocr_text=(
                        "Cellular respiration breaks down glucose to produce ATP.\n"
                        "Cytosol -> Pyruvate -> Mitochondria Matrix"
                    ),
                    visual_description="Three-stage ATP synthesis flowchart.",
                    diagram_relationships="Glycolysis feeds Krebs Cycle, which supplies NADH to Electron Transport Chain.",
                    equation_interpretation="C6H12O6 + 6 O2 -> 6 CO2 + 6 H2O + ATP",
                    confidence="high",
                )
            ]
        ),
        usage_metadata=_usage_obj(600, 120, 4),
    )

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = mock_resp

    vision_res = extract_visual_context_with_gemini(prepared, client=mock_client)
    # Sent only ONCE despite appearing on 2 slides
    assert mock_client.models.generate_content.call_count == 1
    assert vision_res.images_processed == [asset_id]
    img_part: types.Part = mock_client.models.generate_content.call_args.kwargs["contents"][1]
    assert img_part.inline_data.mime_type == "image/png"
    assert img_part.media_resolution.level == types.PartMediaResolutionLevel.MEDIA_RESOLUTION_MEDIUM

    unified = merge_unified_document_context(
        extracted, prepared_context=prepared, vision_result=vision_res
    )
    text = unified.unified_text

    assert unified.status == "completed"
    assert "[Slide 1]" in text
    assert "[Slide 2]" in text
    assert "[OCR Content]\nCytosol -> Pyruvate -> Mitochondria Matrix" in text
    # Duplicate paragraph from OCR was deduplicated against Slide 1 text
    assert text.count("Cellular respiration breaks down glucose to produce ATP.") == 1
    assert "[Visual Content]" in text
    assert "Relationships: Glycolysis feeds Krebs Cycle" in text
    assert "[Equation Interpretation]" in text
    # Slide 2 references the primary analysis cleanly instead of repeating it verbatim
    assert f"[Visual Reference: Asset {asset_id} already interpreted at" in text
    assert text.count("Three-stage ATP synthesis flowchart.") == 1


# ---------------------------------------------------------------------------
# 3. Invalid Model References & Uninterpretable Handling
# ---------------------------------------------------------------------------


def test_rejects_fabricated_page_and_asset_references_and_tracks_uninterpretable():
    pdf_bytes = _make_pdf([{"image": True}])  # Only Page 1 exists
    extracted = extract_document_structure(pdf_bytes, "scan.pdf", allow_visual_only=True)
    prepared = prepare_visual_context(pdf_bytes, extracted)

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(page_number=99, ocr_text="Hallucinated page 99!"),
                VisionExtractedItem(
                    page_number=1,
                    confidence="uninterpretable",
                    uninterpretable_reason="Severe motion blur prevents reading handwriting.",
                ),
            ]
        ),
        usage_metadata=_usage_obj(500, 30, 0),
    )

    vision_res = extract_visual_context_with_gemini(prepared, client=mock_client)
    assert vision_res.batches[0].rejected_items_count == 1
    assert vision_res.batches[0].uninterpretable_count == 1
    assert len(vision_res.items) == 1

    unified = merge_unified_document_context(
        extracted, prepared_context=prepared, vision_result=vision_res
    )
    assert "Hallucinated page 99" not in unified.unified_text
    assert "[Page 1]" in unified.unified_text
    assert "Severe motion blur" in unified.unified_text


# ---------------------------------------------------------------------------
# 4. Partial Failures, Malformed Responses & Partial Caps
# ---------------------------------------------------------------------------


def test_partial_batch_failure_and_malformed_json_yield_partially_completed():
    pdf_bytes = _make_pdf(
        [
            {"image": True},
            {"text": "Page 2 text"},
            {"image": True},
            {"image": True},
        ]
    )
    extracted = extract_document_structure(pdf_bytes, "four.pdf")
    prepared = prepare_visual_context(pdf_bytes, extracted, pages_per_batch=2)
    assert len(prepared.pdf_batches) == 2

    ok_resp = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(page_number=1, ocr_text="Scanned page 1 notes", confidence="high"),
                VisionExtractedItem(page_number=2, visual_description="Page 2 figure", confidence="medium"),
            ]
        ),
        usage_metadata=_usage_obj(400, 60, 0),
    )
    malformed_resp = MagicMock(parsed=None, text="{not valid json")

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [ok_resp, malformed_resp]

    vision_res = extract_visual_context_with_gemini(prepared, client=mock_client)
    assert vision_res.status == "partially_completed"
    assert vision_res.failed_batch_count == 1
    assert vision_res.batches[0].status == "succeeded"
    assert vision_res.batches[1].status == "failed"
    assert vision_res.pages_processed == [1, 2]
    assert "pdf_page:3" in vision_res.missing_locations
    assert "pdf_page:4" in vision_res.missing_locations

    # All batches failing -> status == "failed"
    mock_client.models.generate_content.side_effect = [RuntimeError("503"), malformed_resp]
    failed_res = extract_visual_context_with_gemini(prepared, client=mock_client)
    assert failed_res.status == "failed"
    assert failed_res.failed_batch_count == 2


def test_partial_5a_skipped_pages_keeps_status_partially_completed():
    specs = [{"text": f"Page {i}", "image": True} for i in range(1, 5)]
    pdf_bytes = _make_pdf(specs)
    extracted = extract_document_structure(pdf_bytes, "capped.pdf")
    prepared = prepare_visual_context(pdf_bytes, extracted, max_visual_pages=2, pages_per_batch=2)
    assert prepared.is_partial is True

    mock_client = MagicMock()
    mock_client.models.generate_content.return_value = MagicMock(
        parsed=VisionBatchResponse(
            items=[
                VisionExtractedItem(page_number=1, visual_description="Diagram 1", confidence="high"),
                VisionExtractedItem(page_number=2, visual_description="Diagram 2", confidence="high"),
            ]
        ),
        usage_metadata=_usage_obj(500, 50, 0),
    )

    vision_res = extract_visual_context_with_gemini(prepared, client=mock_client)
    assert vision_res.status == "partially_completed"
    assert "pdf_page:3" in vision_res.missing_locations
    assert "pdf_page:4" in vision_res.missing_locations


# ---------------------------------------------------------------------------
# 5. Unified Context Budget, Bounded Concurrency & Privacy Telemetry
# ---------------------------------------------------------------------------


def test_unified_context_budget_never_truncates_silently():
    pdf_bytes = _make_pdf([{"text": "A " * 100}, {"text": "B " * 100}, {"text": "C " * 100}])
    extracted = extract_document_structure(pdf_bytes, "budget.pdf")
    unified = merge_unified_document_context(extracted, max_chars=260)

    assert unified.truncated is True
    assert unified.char_count <= 260
    assert unified.omitted_locations
    assert any("character budget" in w for w in unified.warnings)


def test_concurrency_capped_and_telemetry_is_privacy_safe(caplog):
    pdf_bytes = _make_pdf([{"image": True}, {"image": True}, {"image": True}])
    extracted = extract_document_structure(pdf_bytes, "SecretPrivateUpload.pdf", allow_visual_only=True)
    prepared = prepare_visual_context(pdf_bytes, extracted, pages_per_batch=1)

    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [
        MagicMock(
            parsed=VisionBatchResponse(
                items=[VisionExtractedItem(page_number=i, ocr_text=f"SECRET_OCR_TEXT_{i}", visual_description=f"SECRET_VIS_{i}")]
            ),
            usage_metadata=_usage_obj(100, 20, 2),
        )
        for i in (1, 2, 3)
    ]

    telemetry: dict = {}
    token = bind_request_telemetry(telemetry)
    try:
        with (
            caplog.at_level(logging.INFO),
            patch("vision_service.concurrent.futures.ThreadPoolExecutor", wraps=concurrent.futures.ThreadPoolExecutor) as mock_pool,
        ):
            res = extract_visual_context_with_gemini(prepared, client=mock_client, max_concurrency=10)
    finally:
        reset_request_telemetry(token)

    # Requested concurrency=10 clamped safely to MAX_ALLOWED_VISION_CONCURRENCY (2)
    assert mock_pool.call_args.kwargs["max_workers"] == MAX_ALLOWED_VISION_CONCURRENCY == 2
    assert res.pages_processed == [1, 2, 3]
    assert telemetry["vision"]["batch_count"] == 3
    assert telemetry["vision"]["status"] == "completed"

    log_blob = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "perf.vision_extraction" in log_blob
    assert "SECRET_OCR_TEXT" not in log_blob
    assert "SECRET_VIS" not in log_blob
    assert "SecretPrivateUpload" not in log_blob
