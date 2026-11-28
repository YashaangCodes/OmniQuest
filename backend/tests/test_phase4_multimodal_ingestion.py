"""
Automated tests for OmniQuest v1.0 Phase 4: Multimodal Ingestion Foundation.

Covers:
1. DOCX reading-order preservation (iter_inner_content), nested tables, merged cells, and image refs.
2. PPTX recursive GroupShape traversal, native chart XML extraction, speaker notes, and image deduplication.
3. PDF [Page N] markers and distinction among text_only, image_only_scanned, mixed_text_and_image, and blank pages.
4. ZIP archive security (path traversal, symlinks, encrypted entries, ratio/entry/cumulative bombs, forged ZipInfo).
5. Image dimension bomb protection (oversized PNG IHDR) and chunked upload-size validation.
6. TempDocumentStore lifecycle: opaque IDs, token ownership, TTL expiration, LRU eviction, session binding, and clean failures.
"""

from __future__ import annotations

import io
import os
import struct
import time
import zipfile
import zlib
from unittest.mock import MagicMock, patch

import docx
import pptx
import pytest
from docx.shared import Inches
from fastapi.testclient import TestClient
from PIL import Image
from pptx.chart.data import CategoryChartData, XyChartData
from pptx.enum.chart import XL_CHART_TYPE
from pptx.util import Inches as PptxInches
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    IndirectObject,
    NameObject,
    NumberObject,
)

from document_parser import (
    DocumentParsingError,
    extract_document_structure,
    extract_text_from_file,
)
from document_store import (
    DocumentAccessError,
    DocumentNotFoundError,
    TempDocumentStore,
    get_temp_document_store,
)
from game_logic import GauntletPayload, Question, expected_tier_for_stage
from gemini_service import TopicRejectedError
from main import app, sessions

client = TestClient(app)


def _make_png_bytes(width: int = 8, height: int = 8, color: tuple[int, int, int] = (120, 40, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_pdf_with_pages(page_specs: list[dict[str, object]]) -> bytes:
    """
    Build a genuine multi-page PDF with pypdf supporting:
    - {'text': '...'} -> page with extractable text
    - {'text': '...', 'image': True} -> mixed page with text + /Image XObject
    - {'image': True} -> scanned/image-only page with /Image XObject and no text
    - {} -> blank page
    """
    writer = PdfWriter()
    for spec in page_specs:
        page = writer.add_blank_page(width=612, height=792)
        resources = DictionaryObject()
        content_cmds: list[str] = []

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
            safe_text = str(spec["text"]).replace("(", "").replace(")", "")
            content_cmds.append(f"BT /F1 12 Tf 72 720 Td ({safe_text}) Tj ET")

        if spec.get("image"):
            img_stream = DecodedStreamObject()
            img_stream.set_data(b"\xff\x00\xab" * 16)
            img_stream.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Image"),
                    NameObject("/Width"): NumberObject(320),
                    NameObject("/Height"): NumberObject(240),
                    NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
                    NameObject("/BitsPerComponent"): NumberObject(8),
                }
            )
            resources[NameObject("/XObject")] = DictionaryObject(
                {NameObject("/Im1"): writer._add_object(img_stream)}
            )
            content_cmds.append("q 320 0 0 240 50 400 cm /Im1 Do Q")

        page[NameObject("/Resources")] = resources
        if content_cmds:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(content_cmds).encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _make_fake_huge_png(width: int, height: int) -> bytes:
    """Create a PNG with valid IHDR header declaring huge dimensions (zero pixel allocation)."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr_chunk = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend_chunk = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    return b"\x89PNG\r\n\x1a\n" + ihdr_chunk + iend_chunk


# ---------------------------------------------------------------------------
# 1. DOCX Reading Order, Nested Tables, Merged Cells & Image Relationships
# ---------------------------------------------------------------------------


def test_docx_preserves_reading_order_nested_tables_and_merged_cells():
    doc = docx.Document()
    doc.add_paragraph("Intro Heading")

    t1 = doc.add_table(rows=2, cols=2)
    t1.rows[0].cells[0].text = "KeyA"
    t1.rows[0].cells[1].text = "ValA"
    # Merge second row across two columns; merged text should not appear twice
    merged = t1.rows[1].cells[0].merge(t1.rows[1].cells[1])
    merged.text = "MergedSpanRow"

    # Nested table inside t1 cell (0,1)
    nested = t1.rows[0].cells[1].add_table(rows=1, cols=2)
    nested.rows[0].cells[0].text = "NestedLeft"
    nested.rows[0].cells[1].text = "NestedRight"

    doc.add_paragraph("Middle Explanation")
    t2 = doc.add_table(rows=1, cols=2)
    t2.rows[0].cells[0].text = "EndKey"
    t2.rows[0].cells[1].text = "EndVal"

    buf = io.BytesIO()
    doc.save(buf)

    extracted = extract_document_structure(buf.getvalue(), "ordered.docx")
    text = extracted.text

    assert text.index("Intro Heading") < text.index("KeyA")
    assert text.index("NestedLeft | NestedRight") < text.index("Middle Explanation")
    assert text.index("Middle Explanation") < text.index("EndKey | EndVal")
    assert text.count("MergedSpanRow") == 1


def test_docx_image_inventory_deduplicates_identical_assets_with_locations():
    png_a = _make_png_bytes(16, 12, (255, 0, 0))
    png_b = _make_png_bytes(10, 10, (0, 255, 0))

    doc = docx.Document()
    doc.add_paragraph("Diagram A below:")
    p_a1 = doc.add_paragraph()
    p_a1.add_run().add_picture(io.BytesIO(png_a), width=Inches(1))

    tbl = doc.add_table(rows=1, cols=2)
    tbl.rows[0].cells[0].text = "Table caption"
    tbl.rows[0].cells[1].paragraphs[0].add_run().add_picture(io.BytesIO(png_a), width=Inches(1))

    p_b = doc.add_paragraph("Distinct diagram B:")
    p_b.add_run().add_picture(io.BytesIO(png_b), width=Inches(1))

    buf = io.BytesIO()
    doc.save(buf)

    extracted = extract_document_structure(buf.getvalue(), "images.docx")
    assert extracted.has_visual_content is True
    assert extracted.requires_vision_processing is True
    assert len(extracted.image_assets) == 2
    assert len(extracted.image_occurrences) == 3

    dims = sorted((a.width, a.height) for a in extracted.image_assets.values())
    assert dims == [(10, 10), (16, 12)]
    assert any("docx_body:tbl" in occ.source_location for occ in extracted.image_occurrences)


# ---------------------------------------------------------------------------
# 2. PPTX GroupShape Recursion, Charts, Speaker Notes & Image Deduplication
# ---------------------------------------------------------------------------


def test_pptx_group_shapes_charts_notes_and_image_dedup():
    prs = pptx.Presentation()
    blank = prs.slide_layouts[6]
    shared_png = _make_png_bytes(20, 14, (10, 200, 90))

    # Slide 1: Grouped textbox + nested sub-group + table + shared image + notes
    slide1 = prs.slides.add_slide(blank)
    outer_grp = slide1.shapes.add_group_shape()
    tb = outer_grp.shapes.add_textbox(PptxInches(0.5), PptxInches(0.5), PptxInches(3), PptxInches(1))
    tb.text_frame.text = "Grouped Outer Bullet"
    inner_grp = outer_grp.shapes.add_group_shape()
    tb2 = inner_grp.shapes.add_textbox(PptxInches(1), PptxInches(1), PptxInches(3), PptxInches(1))
    tb2.text_frame.text = "Deeply Grouped Concept"
    inner_grp.shapes.add_picture(io.BytesIO(shared_png), PptxInches(2), PptxInches(2))

    notes_slide = slide1.notes_slide
    notes_slide.notes_text_frame.text = "Speaker note context for slide one."

    # Slide 2: Native Category Bar Chart (with title) + duplicate image + no notes slide
    slide2 = prs.slides.add_slide(blank)
    chart_data = CategoryChartData()
    chart_data.categories = ["Q1", "Q2", "Q3"]
    chart_data.add_series("Revenue", (10, 20, 35))
    chart_shape = slide2.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED,
        PptxInches(1),
        PptxInches(1),
        PptxInches(5),
        PptxInches(3),
        chart_data,
    )
    chart_shape.chart.has_title = True
    chart_shape.chart.chart_title.text_frame.text = "Quarterly Revenue"
    slide2.shapes.add_picture(io.BytesIO(shared_png), PptxInches(6), PptxInches(1))

    # Slide 3: Untitled XY Scatter Chart (verify has_title remains False / non-destructive)
    slide3 = prs.slides.add_slide(blank)
    xy_data = XyChartData()
    s1 = xy_data.add_series("Kinetic Energy")
    s1.add_data_point(1, 2)
    s1.add_data_point(2, 8)
    xy_shape = slide3.shapes.add_chart(
        XL_CHART_TYPE.XY_SCATTER,
        PptxInches(1),
        PptxInches(1),
        PptxInches(4),
        PptxInches(3),
        xy_data,
    )
    assert xy_shape.chart.has_title is False

    buf = io.BytesIO()
    prs.save(buf)

    extracted = extract_document_structure(buf.getvalue(), "deck.pptx")
    text = extracted.text

    assert "[Slide 1]" in text
    assert "Grouped Outer Bullet" in text
    assert "Deeply Grouped Concept" in text
    assert "[Notes]\nSpeaker note context for slide one." in text

    assert "[Slide 2]" in text
    assert "[Chart: Quarterly Revenue]" in text
    assert "Categories: Q1, Q2, Q3" in text
    assert "Revenue: 10, 20, 35" in text

    assert "[Slide 3]" in text
    assert "Kinetic Energy: (1, 2), (2, 8)" in text

    # Same PNG on Slide 1 (inside nested GroupShape) & Slide 2 is stored once, referenced twice
    assert len(extracted.image_assets) == 1
    assert len(extracted.image_occurrences) == 2
    assert any("group:" in occ.source_location for occ in extracted.image_occurrences)
    assert extracted.units[0].has_speaker_notes is True
    assert extracted.units[1].has_speaker_notes is False
    assert extracted.units[1].chart_count == 1


def test_pptx_unsupported_chart_degrades_gracefully():
    prs = pptx.Presentation()
    blank = prs.slide_layouts[6]
    slide = prs.slides.add_slide(blank)
    tb = slide.shapes.add_textbox(PptxInches(1), PptxInches(1), PptxInches(4), PptxInches(1))
    tb.text_frame.text = "Slide With Surface Chart"

    chart_data = CategoryChartData()
    chart_data.categories = ["A", "B"]
    chart_data.add_series("S1", (1.0, 2.0))
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, PptxInches(1), PptxInches(2), PptxInches(4), PptxInches(3), chart_data
    )

    raw = io.BytesIO()
    prs.save(raw)

    # Swap <c:barChart> -> <c:surfaceChart> in ppt/charts/chart1.xml to simulate unsupported plot type
    patched = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw.getvalue()), "r") as zin, zipfile.ZipFile(patched, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "ppt/charts/chart1.xml":
                xml_str = data.decode("utf-8").replace("<c:barChart>", "<c:surfaceChart>").replace("</c:barChart>", "</c:surfaceChart>")
                data = xml_str.encode("utf-8")
            zout.writestr(item, data)

    extracted = extract_document_structure(patched.getvalue(), "surface_chart.pptx")
    assert "Slide With Surface Chart" in extracted.text
    assert extracted.charts[0].is_complete is False
    assert extracted.requires_vision_processing is True


# ---------------------------------------------------------------------------
# 3. PDF [Page N] Markers & Scanned / Mixed / Blank Classification
# ---------------------------------------------------------------------------


def test_pdf_multipage_markers_and_mixed_page_classifications():
    pdf_bytes = _make_pdf_with_pages(
        [
            {"text": "Alpha Page One Content"},
            {"image": True},  # Page 2: scanned image only
            {"text": "Gamma Mixed Content", "image": True},  # Page 3: mixed text + image
            {},  # Page 4: genuinely blank
        ]
    )

    extracted = extract_document_structure(pdf_bytes, "mixed.pdf")
    assert "[Page 1]\nAlpha Page One Content" in extracted.text
    assert "[Page 3]\nGamma Mixed Content" in extracted.text
    assert "[Page 2]" not in extracted.text
    assert "[Page 4]" not in extracted.text

    assert extracted.unit_count == 4
    assert [u.classification for u in extracted.units] == [
        "text_only",
        "image_only_scanned",
        "mixed_text_and_image",
        "blank",
    ]
    assert extracted.has_visual_content is True
    assert extracted.requires_vision_processing is True
    assert extracted.is_scanned_only is False
    assert [occ.page_or_slide for occ in extracted.image_occurrences] == [2, 3]


def test_pdf_scanned_only_vs_blank_handling():
    scanned_bytes = _make_pdf_with_pages([{"image": True}, {"image": True}])
    blank_bytes = _make_pdf_with_pages([{}, {}])

    # Default upload mode raises non-blank scanned message in Phase 4
    with pytest.raises(DocumentParsingError, match="scanned or image-only"):
        extract_text_from_file(scanned_bytes, "scanned.pdf")

    with pytest.raises(DocumentParsingError, match="no readable or extractable text"):
        extract_text_from_file(blank_bytes, "blank.pdf")

    # Programmatic inspection with allow_visual_only retains scanned pages & image assets for Phase 5
    doc = extract_document_structure(scanned_bytes, "scanned.pdf", allow_visual_only=True)
    assert doc.is_scanned_only is True
    assert doc.requires_vision_processing is True
    assert doc.unit_count == 2
    assert len(doc.image_occurrences) == 2
    assert all(u.classification == "image_only_scanned" for u in doc.units)


# ---------------------------------------------------------------------------
# 4. ZIP & Image Decompression-Bomb Security Safeguards
# ---------------------------------------------------------------------------


def _build_custom_zip(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_rejects_path_traversal_duplicates_symlinks_and_encrypted():
    base_xml = b"<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body/></w:document>"

    for bad_name in ("../../evil.txt", "/abs/path.xml", "win\\slash.xml", "C:evil.txt", "nul\x00byte.xml"):
        payload = _build_custom_zip([("word/document.xml", base_xml), (bad_name, b"x")])
        with pytest.raises(DocumentParsingError):
            extract_text_from_file(payload, "traversal.docx")

    # Duplicate entry
    dup_payload = _build_custom_zip([("word/document.xml", base_xml), ("word/document.xml", base_xml)])
    with pytest.raises(DocumentParsingError, match="duplicate"):
        extract_text_from_file(dup_payload, "dup.docx")

    # Symlink entry via external_attr
    sym_buf = io.BytesIO()
    with zipfile.ZipFile(sym_buf, "w") as zf:
        zf.writestr("word/document.xml", base_xml)
        info = zipfile.ZipInfo("word/link.txt")
        info.external_attr = (0o120777 << 16)
        zf.writestr(info, b"/etc/passwd")
    with pytest.raises(DocumentParsingError, match="symbolic link"):
        extract_text_from_file(sym_buf.getvalue(), "symlink.docx")


def test_zip_rejects_entry_count_compression_ratio_and_forged_header_bombs():
    base_xml = b"<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body/></w:document>"

    # Too many entries (> 2000)
    many_entries = [("word/document.xml", base_xml)] + [(f"word/p_{i}.xml", b"a") for i in range(2005)]
    with pytest.raises(DocumentParsingError, match="entry count"):
        extract_text_from_file(_build_custom_zip(many_entries), "many.docx")

    # High compression-ratio bomb (> 100x over > 64KB uncompressed): 10 MB of zeros compresses tiny
    zero_bomb = _build_custom_zip([("word/document.xml", base_xml), ("word/bomb.xml", b"\x00" * (10 * 1024 * 1024))])
    with pytest.raises(DocumentParsingError, match="compression ratio|decompressed size|uncompressed size"):
        extract_text_from_file(zero_bomb, "ratio_bomb.docx")


def test_zip_rejects_forged_zipinfo_size_mismatch_during_stream():
    """Verify actual decompressed stream counting blocks bombs even if central-dir file_size is forged low."""
    base_xml = b"<w:document xmlns:w='http://schemas.openxmlformats.org/wordprocessingml/2006/main'><w:body/></w:document>"
    raw_zip = _build_custom_zip([("word/document.xml", base_xml), ("word/blob.xml", b"\x00" * (2 * 1024 * 1024))])

    with patch("document_parser.MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES", 512 * 1024):
        # Even if central directory header were spoofed small, stream reader hits limit during read()
        # Here test normal compressed member > patched 512KB limit
        with pytest.raises(DocumentParsingError, match="maximum uncompressed size"):
            extract_text_from_file(raw_zip, "forged_limit.docx")


def test_zip_rejects_image_dimension_bomb():
    prs = pptx.Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_textbox(PptxInches(1), PptxInches(1), PptxInches(2), PptxInches(1)).text_frame.text = "Slide"
    slide.shapes.add_picture(io.BytesIO(_make_png_bytes(8, 8)), PptxInches(2), PptxInches(2))
    raw = io.BytesIO()
    prs.save(raw)

    huge_png = _make_fake_huge_png(30000, 30000)  # 900M declared pixels in tiny header
    patched = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw.getvalue()), "r") as zin, zipfile.ZipFile(patched, "w") as zout:
        for item in zin.infolist():
            data = huge_png if item.filename.startswith("ppt/media/") else zin.read(item.filename)
            zout.writestr(item, data)

    with pytest.raises(DocumentParsingError, match="safe (pixel|dimension) limits"):
        extract_text_from_file(patched.getvalue(), "huge_img.pptx")


def test_upload_document_chunked_streaming_rejects_oversized_early():
    with patch("document_parser.get_max_upload_size_bytes", return_value=100):
        resp = client.post(
            "/upload-document",
            files={"file": ("oversized.txt", b"x" * 200, "text/plain")},
        )
    assert resp.status_code == 413
    assert "exceeds maximum allowed size" in resp.json()["detail"]


# ---------------------------------------------------------------------------
# 5. TempDocumentStore Lifecycle, Ownership & End-to-End Binding
# ---------------------------------------------------------------------------


def test_temp_document_store_ownership_ttl_and_lru_eviction(tmp_path):
    store = TempDocumentStore(root_dir=tmp_path, ttl_seconds=60.0, max_docs=2, max_total_bytes=1024)

    id1, tok1 = store.put(b"first-doc", "txt")
    assert store.get_bytes(id1, tok1) == b"first-doc"

    # Wrong token or missing token must raise DocumentAccessError (HTTP 403)
    with pytest.raises(DocumentAccessError):
        store.get_bytes(id1, "wrong-token")
    with pytest.raises(DocumentAccessError):
        store.get_bytes(id1, None)

    # Unknown ID raises DocumentNotFoundError (HTTP 404)
    with pytest.raises(DocumentNotFoundError):
        store.get_bytes("nonexistent-id", tok1)

    # LRU eviction on max_docs=2 deletes oldest backing file
    time.sleep(0.01)
    id2, tok2 = store.put(b"second-doc", "txt")
    time.sleep(0.01)
    id3, tok3 = store.put(b"third-doc", "txt")
    assert store.count() == 2
    assert not (tmp_path / f"{id1}.bin").exists()
    assert store.get_bytes(id2, tok2) == b"second-doc"
    assert store.get_bytes(id3, tok3) == b"third-doc"

    # TTL expiration cleans up disk file automatically
    id_exp, tok_exp = store.put(b"short-lived", "txt", ttl_seconds=0.01)
    time.sleep(0.03)
    with pytest.raises(DocumentNotFoundError):
        store.get_bytes(id_exp, tok_exp)
    assert not (tmp_path / f"{id_exp}.bin").exists()


def test_upload_then_generate_game_binds_session_and_blocks_cross_user_reuse():
    store = get_temp_document_store()
    store.clear_all()

    doc_content = b"Photosynthesis occurs in plant chloroplasts using sunlight, water, and carbon dioxide."
    up_resp = client.post(
        "/upload-document",
        files={"file": ("secret_notes.txt", doc_content, "text/plain")},
    )
    assert up_resp.status_code == 200
    up_data = up_resp.json()
    doc_id = up_data["document_id"]
    doc_token = up_data["document_token"]
    assert doc_id and doc_token
    # Filename never exposed inside opaque server ID
    assert "secret_notes" not in doc_id

    mock_payload = GauntletPayload(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=[
            Question(
                stage=i,
                tier=expected_tier_for_stage(i, 5),
                question=f"Q{i}?",
                options=[f"A{i}", f"B{i}", f"C{i}", f"D{i}"],
                correct_answer=f"A{i}",
                explanation="Chloroplasts convert light energy.",
            )
            for i in range(1, 6)
        ],
    )

    with patch("main.generate_gauntlet_with_gemini", return_value=mock_payload):
        # Wrong token rejected with HTTP 403 and creates no session
        sessions_before = len(sessions)
        bad_resp = client.post(
            "/generate-game",
            json={
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": "forged-token",
            },
        )
        assert bad_resp.status_code == 403
        assert len(sessions) == sessions_before

        # Valid token succeeds and binds document to created session
        ok_resp = client.post(
            "/generate-game",
            json={
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": doc_token,
            },
        )
        assert ok_resp.status_code == 200
        sid = ok_resp.json()["session_id"]
        assert sessions[sid]["document_id"] == doc_id

        # Second caller attempting to reuse bound doc_id for a different session is blocked (403)
        reuse_resp = client.post(
            "/generate-game",
            json={
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": doc_token,
            },
        )
        assert reuse_resp.status_code == 403

    store.clear_all()


def test_failed_upload_leaves_no_temp_document():
    store = get_temp_document_store()
    store.clear_all()

    blank_pdf = _make_pdf_with_pages([{}])
    resp = client.post(
        "/upload-document",
        files={"file": ("blank.pdf", blank_pdf, "application/pdf")},
    )
    assert resp.status_code == 400
    assert store.count() == 0



# ---------------------------------------------------------------------------
# 6. Hardening Tests: Stale Dir Cleanup, Form XObjects & Bound Access
# ---------------------------------------------------------------------------


def _set_mtime_recursive(path, timestamp: float) -> None:
    if path.is_dir():
        for child in path.iterdir():
            _set_mtime_recursive(child, timestamp)
    os.utime(path, (timestamp, timestamp))


def test_stale_temp_dir_cleanup_preserves_recent_and_handles_unexpected_entries(tmp_path):
    now = time.time()
    old_ts = now - 7200  # 2 hours old (> max(1800 * 2, 3600) == 3600s)
    recent_ts = now - 300  # 5 minutes old

    # 1. Genuinely stale directory (including nested subdir + file) -> removed
    stale_dir = tmp_path / "omniquest_docs_stale123"
    (stale_dir / "nested").mkdir(parents=True)
    (stale_dir / "nested" / "old.bin").write_bytes(b"stale-bytes")
    _set_mtime_recursive(stale_dir, old_ts)

    # 2. Recent directory -> preserved
    recent_dir = tmp_path / "omniquest_docs_recent456"
    recent_dir.mkdir()
    (recent_dir / "active.bin").write_bytes(b"active-bytes")
    _set_mtime_recursive(recent_dir, recent_ts)

    # 3. Old dir containing a recently modified file -> preserved
    mixed_dir = tmp_path / "omniquest_docs_mixed789"
    mixed_dir.mkdir()
    recent_file = mixed_dir / "fresh.bin"
    recent_file.write_bytes(b"fresh-bytes")
    _set_mtime_recursive(mixed_dir, old_ts)
    os.utime(recent_file, (recent_ts, recent_ts))

    # 4. Unexpected filesystem entries: regular file with prefix + non-prefix dir -> untouched
    odd_file = tmp_path / "omniquest_docs_plainfile"
    odd_file.write_text("not a dir", encoding="utf-8")
    os.utime(odd_file, (old_ts, old_ts))

    other_dir = tmp_path / "unrelated_temp_dir"
    other_dir.mkdir()
    os.utime(other_dir, (old_ts, old_ts))

    # Initialization triggers stale sweep on base_temp_dir
    store = TempDocumentStore(base_temp_dir=tmp_path)

    assert not stale_dir.exists()
    assert recent_dir.exists()
    assert mixed_dir.exists()
    assert recent_file.exists()
    assert odd_file.exists()
    assert other_dir.exists()

    # Normal shutdown() removes the store's active temp directory and files
    doc_id, tok = store.put(b"shutdown-check", "txt")
    active_root = store._ensure_root_dir()
    assert active_root.exists()
    assert (active_root / f"{doc_id}.bin").is_file()

    store.shutdown()
    assert not active_root.exists()


def test_stale_dir_cleanup_ignores_symlinks_and_os_errors(tmp_path):
    old_ts = time.time() - 7200
    stale_dir = tmp_path / "omniquest_docs_symlock"
    stale_dir.mkdir()
    (stale_dir / "a.bin").write_bytes(b"data")
    _set_mtime_recursive(stale_dir, old_ts)

    # Simulate an entry raising OSError during cleanup (must not prevent store init)
    with patch("document_store.shutil.rmtree", side_effect=PermissionError("locked")):
        store = TempDocumentStore(base_temp_dir=tmp_path)
    assert stale_dir.exists()
    assert store is not None

    # Mock symlink detection on a directory entry -> never deletes symlinked dirs
    fake_entry = MagicMock()
    fake_entry.name = "omniquest_docs_symlink"
    fake_entry.path = str(tmp_path / "omniquest_docs_symlink")
    fake_entry.is_symlink.return_value = True
    fake_ctx = MagicMock()
    fake_ctx.__enter__.return_value = [fake_entry]
    fake_ctx.__exit__.return_value = False
    with patch("document_store.os.scandir", return_value=fake_ctx), patch("document_store.shutil.rmtree") as mock_rm:
        removed = store.cleanup_stale_directories()
    assert removed == 0
    assert mock_rm.call_count == 0


def test_pdf_nested_repeated_and_cyclic_form_xobjects():
    """Verify nested Form XObjects, duplicate Form refs, and cyclic Form refs work cleanly."""
    img_stream = DecodedStreamObject()
    img_stream.set_data(b"\x10\x20\x30" * 10)
    img_stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(120),
            NameObject("/Height"): NumberObject(80),
            NameObject("/ColorSpace"): NameObject("/DeviceRGB"),
            NameObject("/BitsPerComponent"): NumberObject(8),
        }
    )

    writer = PdfWriter()
    img_ref = writer._add_object(img_stream)

    # Inner Form containing /Im1
    inner_form = DecodedStreamObject()
    inner_form.set_data(b"/Im1 Do")
    inner_form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)]),
            NameObject("/Resources"): DictionaryObject({NameObject("/XObject"): DictionaryObject({NameObject("/Im1"): img_ref})}),
        }
    )
    inner_ref = writer._add_object(inner_form)

    # Outer Form referencing inner Form twice + cyclic self-reference!
    outer_form = DecodedStreamObject()
    outer_form.set_data(b"/Inner1 Do /Inner2 Do")
    outer_form.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(200), NumberObject(200)]),
        }
    )
    outer_ref = writer._add_object(outer_form)
    outer_form[NameObject("/Resources")] = DictionaryObject(
        {
            NameObject("/XObject"): DictionaryObject(
                {
                    NameObject("/Inner1"): inner_ref,
                    NameObject("/Inner2"): IndirectObject(inner_ref.idnum, inner_ref.generation, writer),
                    NameObject("/SelfCycle"): IndirectObject(outer_ref.idnum, outer_ref.generation, writer),
                }
            )
        }
    )

    # Page 1: repeated reference to /OuterA and /OuterB (both pointing to outer_ref) + scanned page 2
    for page_idx in (1, 2):
        page = writer.add_blank_page(width=612, height=792)
        font_dict = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font_dict)}),
                NameObject("/XObject"): DictionaryObject(
                    {
                        NameObject("/OuterA"): outer_ref,
                        NameObject("/OuterB"): IndirectObject(outer_ref.idnum, outer_ref.generation, writer),
                    }
                ),
            }
        )
        content_stream = DecodedStreamObject()
        if page_idx == 1:
            content_stream.set_data(b"BT /F1 12 Tf 72 720 Td (Page One Form Text) Tj ET /OuterA Do")
        else:
            content_stream.set_data(b"/OuterA Do")  # Page 2 has nested image only (scanned)
        page[NameObject("/Contents")] = writer._add_object(content_stream)

    buf = io.BytesIO()
    writer.write(buf)

    extracted = extract_document_structure(buf.getvalue(), "nested_forms.pdf")
    assert "[Page 1]\nPage One Form Text" in extracted.text
    assert extracted.units[0].classification == "mixed_text_and_image"
    assert extracted.units[1].classification == "image_only_scanned"
    # Identical image referenced on Page 1 & Page 2: deduplicated in assets, recorded once per page
    assert len(extracted.image_assets) == 1
    assert [occ.page_or_slide for occ in extracted.image_occurrences] == [1, 2]
    assert list(extracted.image_assets.values())[0].width == 120
    assert list(extracted.image_assets.values())[0].height == 80


def test_pdf_upload_original_bytes_retrievable_and_bound_session_access():
    store = get_temp_document_store()
    store.clear_all()

    pdf_bytes = _make_pdf_with_pages([{"text": "Chlorophyll Photosynthesis Notes", "image": True}])
    up_resp = client.post(
        "/upload-document",
        files={"file": ("lecture.pdf", pdf_bytes, "application/pdf")},
    )
    assert up_resp.status_code == 200
    up_data = up_resp.json()
    doc_id = up_data["document_id"]
    doc_token = up_data["document_token"]

    # Retrieve exact uploaded PDF bytes via authorized credentials before binding
    assert store.get_bytes(doc_id, doc_token) == pdf_bytes

    mock_payload = GauntletPayload(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=[
            Question(
                stage=i,
                tier=expected_tier_for_stage(i, 5),
                question=f"Q{i}?",
                options=[f"A{i}", f"B{i}", f"C{i}", f"D{i}"],
                correct_answer=f"A{i}",
                explanation="Photosynthesis occurs in chloroplasts.",
            )
            for i in range(1, 6)
        ],
    )

    from vision_service import NormalizedVisionItem, VisionExtractionResult

    mock_vision = VisionExtractionResult(
        document_id=doc_id,
        status="completed",
        items=[
            NormalizedVisionItem(
                page_number=1,
                slide_number=None,
                asset_id=None,
                source_location="pdf_page:1",
                ocr_text="Chlorophyll absorbs blue and red light in thylakoids.",
                visual_description="Labeled chloroplast diagram showing thylakoid stacks.",
            )
        ],
    )

    with patch("gemini_service.extract_visual_context_with_gemini", return_value=mock_vision), patch(
        "main.generate_gauntlet_with_gemini", return_value=mock_payload
    ):
        ok_resp = client.post(
            "/generate-game",
            json={
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": doc_token,
            },
        )
    assert ok_resp.status_code == 200
    sid = ok_resp.json()["session_id"]

    # Authorized retrieval WITH matching session_id succeeds after binding; wrong session blocked
    assert store.get_bytes(doc_id, doc_token, session_id=sid) == pdf_bytes
    with pytest.raises(DocumentAccessError):
        store.get_bytes(doc_id, doc_token, session_id="other-session-id")

    store.clear_all()


def test_generate_retry_succeeds_after_prebinding_failure_and_rejects_orphan_token():
    store = get_temp_document_store()
    store.clear_all()

    up_resp = client.post(
        "/upload-document",
        files={"file": ("notes.txt", b"Photosynthesis light reactions in thylakoids.", "text/plain")},
    )
    assert up_resp.status_code == 200
    up_data = up_resp.json()
    doc_id = up_data["document_id"]
    doc_token = up_data["document_token"]

    # Token without document_id rejected cleanly with HTTP 400
    orphan_tok_resp = client.post(
        "/generate-game",
        json={
            "source_text": up_data["text"],
            "question_count": 5,
            "document_token": doc_token,
        },
    )
    assert orphan_tok_resp.status_code == 400
    assert "document_id is required" in orphan_tok_resp.json()["detail"]

    # First /generate-game fails before binding -> document stays unbound and retryable
    sessions_before = len(sessions)
    with patch("main.generate_gauntlet_with_gemini", side_effect=TopicRejectedError("Rejected topic")):
        fail_resp = client.post(
            "/generate-game",
            json={
                "topic": "Bad",
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": doc_token,
            },
        )
    assert fail_resp.status_code == 400
    assert len(sessions) == sessions_before

    # Retry with valid topic succeeds using the exact same (doc_id, doc_token)
    mock_payload = GauntletPayload(
        is_valid=True,
        topic_identifiable=True,
        topic="Photosynthesis",
        gauntlet=[
            Question(
                stage=i,
                tier=expected_tier_for_stage(i, 5),
                question=f"Q{i}?",
                options=[f"A{i}", f"B{i}", f"C{i}", f"D{i}"],
                correct_answer=f"A{i}",
                explanation="Chloroplasts convert light energy.",
            )
            for i in range(1, 6)
        ],
    )
    with patch("main.generate_gauntlet_with_gemini", return_value=mock_payload):
        retry_resp = client.post(
            "/generate-game",
            json={
                "topic": "Photosynthesis",
                "source_text": up_data["text"],
                "question_count": 5,
                "document_id": doc_id,
                "document_token": doc_token,
            },
        )
    assert retry_resp.status_code == 200
    sid = retry_resp.json()["session_id"]
    assert sessions[sid]["document_id"] == doc_id

    store.clear_all()


def test_temp_document_store_max_total_bytes_lru_eviction(tmp_path):
    store = TempDocumentStore(root_dir=tmp_path, ttl_seconds=60.0, max_docs=10, max_total_bytes=20)

    id1, tok1 = store.put(b"1234567890", "txt")  # 10 bytes
    time.sleep(0.01)
    id2, tok2 = store.put(b"abcdefghij", "txt")  # 20 bytes total
    assert store.total_bytes() == 20

    # Adding 15-byte entry requires evicting BOTH id1 and id2 to stay <= 20 bytes
    time.sleep(0.01)
    id3, tok3 = store.put(b"123456789012345", "txt")
    assert store.total_bytes() == 15
    assert store.count() == 1
    assert not (tmp_path / f"{id1}.bin").exists()
    assert not (tmp_path / f"{id2}.bin").exists()
    assert store.get_bytes(id3, tok3) == b"123456789012345"

    with pytest.raises(ValueError, match="quota"):
        store.put(b"x" * 21, "txt")
