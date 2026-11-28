"""
Automated tests for OmniQuest v1.0 Phase 5A: Visual Asset Extraction & PDF Page Preparation.

Covers:
1. PDF multi-page slicing, vector-rich text_only preservation, resource preservation,
   MAX_VISUAL_PDF_PAGES caps, batch byte caps, and empty/malformed PDF handling.
2. OOXML raster image extraction from DOCX & PPTX, deduplication with occurrence preservation,
   missing archive members, and malicious/traversal archive_member guards.
3. Pillow normalization: oversized aspect-ratio resizing, EXIF orientation, transparency,
   decorative filtering (<48x48 / <1KB uniform vs meaningful), actual format sniffing,
   invalid image bytes, pixel limits, and normalized byte caps.
4. Security: ZIP traversal, decompression bombs, and zero Pillow decoding on SVG/EMF/WMF.
"""

from __future__ import annotations

import io
import os
import struct
import zipfile
import zlib
from unittest.mock import patch

import docx
import pptx
import pytest
from docx.shared import Inches
from PIL import Image, ImageDraw
from pptx.util import Inches as PptxInches
from pypdf import PdfReader, PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    NameObject,
    NumberObject,
)

from document_parser import (
    DocumentParsingError,
    ExtractedDocument,
    ImageAssetInfo,
    ImageOccurrence,
    extract_document_structure,
)
from visual_extractor import (
    DEFAULT_MAX_IMAGE_EDGE,
    DEFAULT_MAX_VISUAL_PDF_PAGES,
    normalize_raster_image,
    prepare_pdf_batches,
    prepare_visual_context,
)


def _make_patterned_png(
    width: int = 120,
    height: int = 80,
    *,
    mode: str = "RGB",
) -> bytes:
    """Create a meaningful multi-color diagram-like PNG (>1 KB or high visual variance)."""
    im = Image.new(mode, (width, height), (255, 255, 255, 255) if "A" in mode else (255, 255, 255))
    draw = ImageDraw.Draw(im)
    for x in range(0, width, 12):
        color = ((x * 7) % 255, (x * 13) % 255, (x * 19) % 255, 200) if "A" in mode else ((x * 7) % 255, (x * 13) % 255, (x * 19) % 255)
        draw.rectangle([x, 0, min(width - 1, x + 8), height - 1], fill=color)
    if "A" in mode:
        draw.ellipse([10, 10, max(12, width - 10), max(12, height - 10)], fill=(20, 120, 220, 128))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_solid_png(width: int = 16, height: int = 16, color=(200, 50, 50)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _make_complex_pdf(page_specs: list[dict[str, object]]) -> bytes:
    """Create multi-page PDF supporting text, vector drawing paths, Form XObjects, and Image XObjects."""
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

        if spec.get("vector"):
            # Vector diagram path (rectangle + line) cleanly preserved alongside text
            cmds.append("2 w 100 500 200 120 re S 100 500 m 300 620 l S")

        xobjs = DictionaryObject()
        if spec.get("image"):
            img_stream = DecodedStreamObject()
            img_stream.set_data(b"\x12\x34\x56" * 30)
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
            xobjs[NameObject("/Im1")] = writer._add_object(img_stream)
            cmds.append("q 300 0 0 200 50 300 cm /Im1 Do Q")

        if spec.get("form"):
            form_stream = DecodedStreamObject()
            form_stream.set_data(b"0 0 50 50 re S")
            form_stream.update(
                {
                    NameObject("/Type"): NameObject("/XObject"),
                    NameObject("/Subtype"): NameObject("/Form"),
                    NameObject("/BBox"): ArrayObject([NumberObject(0), NumberObject(0), NumberObject(100), NumberObject(100)]),
                }
            )
            xobjs[NameObject("/Fm1")] = writer._add_object(form_stream)
            cmds.append("/Fm1 Do")

        if len(xobjs) > 0:
            resources[NameObject("/XObject")] = xobjs

        page[NameObject("/Resources")] = resources
        if cmds:
            stream = DecodedStreamObject()
            stream.set_data("\n".join(cmds).encode("latin-1"))
            page[NameObject("/Contents")] = writer._add_object(stream)

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


# ---------------------------------------------------------------------------
# 1. PDF Page Preparation Tests
# ---------------------------------------------------------------------------


def test_pdf_multipage_slicing_includes_text_only_vectors_and_preserves_resources():
    pdf_bytes = _make_complex_pdf(
        [
            {"text": "Page 1 Vector Diagram", "vector": True, "form": True},
            {"image": True},  # Scanned page 2
            {"text": "Page 3 Mixed", "image": True},
            {"text": "Page 4 Plain"},
            {"text": "Page 5 Graph", "vector": True},
            {"text": "Page 6 Final"},
        ]
    )
    extracted = extract_document_structure(pdf_bytes, "complex.pdf")
    # Page 1 is text_only structurally (no /Image XObject), yet carries vector diagram + Form XObject
    assert extracted.units[0].classification == "text_only"

    ctx = prepare_visual_context(
        pdf_bytes,
        extracted,
        document_id="doc-123",
        pages_per_batch=4,
    )
    assert ctx.document_id == "doc-123"
    assert ctx.source_document_type == "pdf"
    assert ctx.is_partial is False
    assert ctx.pages_processed == [1, 2, 3, 4, 5, 6]
    assert ctx.pages_skipped == []
    assert len(ctx.pdf_batches) == 2
    assert ctx.pdf_batches[0].page_numbers == [1, 2, 3, 4]
    assert ctx.pdf_batches[1].page_numbers == [5, 6]
    assert ctx.page_batch_map == {1: 1, 2: 1, 3: 1, 4: 1, 5: 2, 6: 2}

    # Verify sub-PDF batch 1 preserves Page 1 vector content & Form XObject + Page 2 /Image XObject
    batch1_reader = PdfReader(io.BytesIO(ctx.pdf_batches[0].pdf_bytes))
    assert len(batch1_reader.pages) == 4
    p1_res = batch1_reader.pages[0]["/Resources"]["/XObject"]
    assert "/Fm1" in p1_res
    assert "re S" in batch1_reader.pages[0].get_contents().get_data().decode("latin-1")
    p2_res = batch1_reader.pages[1]["/Resources"]["/XObject"]
    assert "/Im1" in p2_res


def test_pdf_max_visual_pages_limit_and_skipped_reporting(monkeypatch):
    specs = [{"text": f"Page {i} text", "vector": True} for i in range(1, 26)]
    pdf_bytes = _make_complex_pdf(specs)
    extracted = extract_document_structure(pdf_bytes, "25pages.pdf")

    monkeypatch.setenv("MAX_VISUAL_PDF_PAGES", "20")
    ctx = prepare_visual_context(pdf_bytes, extracted, pages_per_batch=5)

    assert ctx.limits_applied["max_visual_pdf_pages"] == DEFAULT_MAX_VISUAL_PDF_PAGES == 20
    assert ctx.pages_processed == list(range(1, 21))
    assert ctx.pages_skipped == [21, 22, 23, 24, 25]
    assert ctx.is_partial is True
    assert any("MAX_VISUAL_PDF_PAGES=20" in w for w in ctx.warnings)
    assert len(ctx.pdf_batches) == 4


def test_pdf_batch_byte_limits_and_malformed_errors():
    specs = [{"text": f"Page {i}", "image": True} for i in range(1, 6)]
    pdf_bytes = _make_complex_pdf(specs)

    # Set tight total batch byte budget so only a subset of batches fit
    solo_writer = PdfWriter()
    solo_writer.add_page(PdfReader(io.BytesIO(pdf_bytes)).pages[0])
    solo_buf = io.BytesIO()
    solo_writer.write(solo_buf)
    one_page_size = len(solo_buf.getvalue())

    batches, processed, skipped, _, warnings = prepare_pdf_batches(
        pdf_bytes,
        "capped.pdf",
        pages_per_batch=1,
        max_batch_bytes=one_page_size + 200,
        max_total_batch_bytes=one_page_size * 2 + 100,
    )
    assert len(batches) == 2
    assert processed == [1, 2]
    assert skipped == [3, 4, 5]
    assert warnings

    with pytest.raises(DocumentParsingError, match="not a valid PDF"):
        prepare_pdf_batches(b"not-a-pdf", "bad.pdf")

    empty_pdf_writer = PdfWriter()
    empty_buf = io.BytesIO()
    empty_pdf_writer.write(empty_buf)
    with pytest.raises(DocumentParsingError, match="no pages"):
        prepare_pdf_batches(empty_buf.getvalue(), "zero.pdf")


# ---------------------------------------------------------------------------
# 2. OOXML Image Extraction & Deduplication Tests
# ---------------------------------------------------------------------------


def test_docx_and_pptx_extract_deduplicated_images_and_preserve_occurrences():
    diagram_png = _make_patterned_png(220, 140)
    tiny_icon = _make_solid_png(24, 24)

    # DOCX with identical diagram twice (body + table) plus tiny decorative icon
    doc = docx.Document()
    doc.add_paragraph("Figure 1:")
    doc.add_paragraph().add_run().add_picture(io.BytesIO(diagram_png), width=Inches(2))
    tbl = doc.add_table(rows=1, cols=2)
    tbl.rows[0].cells[0].paragraphs[0].add_run().add_picture(io.BytesIO(diagram_png), width=Inches(1))
    tbl.rows[0].cells[1].paragraphs[0].add_run().add_picture(io.BytesIO(tiny_icon), width=Inches(0.3))
    docx_buf = io.BytesIO()
    doc.save(docx_buf)
    docx_bytes = docx_buf.getvalue()

    extracted_docx = extract_document_structure(docx_bytes, "figs.docx")
    ctx_docx = prepare_visual_context(docx_bytes, extracted_docx, document_id="docx-1")

    assert len(ctx_docx.images) == 2
    ready = [im for im in ctx_docx.images if im.status == "ready"]
    deco = [im for im in ctx_docx.images if im.status == "skipped_decorative"]
    assert len(ready) == 1
    assert len(deco) == 1
    assert len(ready[0].occurrences) == 2
    assert ready[0].normalized_width == 220
    assert ready[0].normalized_height == 140
    assert ready[0].normalized_bytes is not None

    # PPTX with identical diagram across Slide 1 (inside group) and Slide 2
    prs = pptx.Presentation()
    s1 = prs.slides.add_slide(prs.slide_layouts[6])
    s1.shapes.add_textbox(PptxInches(1), PptxInches(0.5), PptxInches(3), PptxInches(1)).text_frame.text = "S1"
    grp = s1.shapes.add_group_shape()
    grp.shapes.add_picture(io.BytesIO(diagram_png), PptxInches(1), PptxInches(2))

    s2 = prs.slides.add_slide(prs.slide_layouts[6])
    s2.shapes.add_textbox(PptxInches(1), PptxInches(0.5), PptxInches(3), PptxInches(1)).text_frame.text = "S2"
    s2.shapes.add_picture(io.BytesIO(diagram_png), PptxInches(1), PptxInches(2))

    pptx_buf = io.BytesIO()
    prs.save(pptx_buf)
    pptx_bytes = pptx_buf.getvalue()

    extracted_pptx = extract_document_structure(pptx_bytes, "figs.pptx")
    ctx_pptx = prepare_visual_context(pptx_bytes, extracted_pptx, document_id="pptx-1")

    assert len(ctx_pptx.images) == 1
    assert ctx_pptx.images[0].status == "ready"
    assert [occ.page_or_slide for occ in ctx_pptx.images[0].occurrences] == [1, 2]
    assert ctx_pptx.is_partial is False


def test_ooxml_missing_member_and_malicious_archive_member_guards():
    png = _make_patterned_png(120, 100)
    doc = docx.Document()
    doc.add_paragraph("Diagram:")
    doc.add_paragraph().add_run().add_picture(io.BytesIO(png), width=Inches(1))
    buf = io.BytesIO()
    doc.save(buf)
    docx_bytes = buf.getvalue()
    extracted = extract_document_structure(docx_bytes, "test.docx")

    # 1. Missing archive member -> status="missing", is_partial=True
    asset = next(iter(extracted.image_assets.values()))
    orig_member = asset.archive_member
    asset.archive_member = "word/media/does_not_exist.png"
    ctx_missing = prepare_visual_context(docx_bytes, extracted)
    assert ctx_missing.images[0].status == "missing"
    assert ctx_missing.is_partial is True

    # 2. Traversal archive_member -> DocumentParsingError before reading
    asset.archive_member = "../../etc/passwd"
    with pytest.raises(DocumentParsingError, match="path-traversal"):
        prepare_visual_context(docx_bytes, extracted)

    # 3. Non-media OOXML path (e.g. trying to force reading word/document.xml) -> DocumentParsingError
    asset.archive_member = "word/document.xml"
    with pytest.raises(DocumentParsingError, match="unexpected image path"):
        prepare_visual_context(docx_bytes, extracted)

    asset.archive_member = orig_member


# ---------------------------------------------------------------------------
# 3. Image Normalization Tests
# ---------------------------------------------------------------------------


def test_normalize_oversized_preserves_aspect_ratio_and_transparency():
    # 3000 x 1500 transparent RGBA image -> resized to 1536 x 768 PNG preserving alpha
    rgba_bytes = _make_patterned_png(3000, 1500, mode="RGBA")
    res = normalize_raster_image(
        rgba_bytes,
        asset_id="img_1",
        sha256_digest="abc",
        source_document_type="docx",
        declared_mime_type="image/png",
    )
    assert res.status == "ready"
    assert res.original_width == 3000 and res.original_height == 1500
    assert res.normalized_width == 1536 and res.normalized_height == 768
    assert res.normalized_mime_type == "image/png"
    with Image.open(io.BytesIO(res.normalized_bytes)) as check:
        assert check.mode == "RGBA"
        assert check.size == (1536, 768)

    # Tight normalized byte cap forces transparent PNG -> white-composited JPEG fallback cleanly
    res_tight = normalize_raster_image(
        rgba_bytes,
        asset_id="img_2",
        sha256_digest="def",
        source_document_type="docx",
        max_normalized_bytes=45_000,
    )
    assert res_tight.status == "ready"
    assert res_tight.normalized_byte_size <= 45_000
    assert res_tight.normalized_mime_type == "image/jpeg"


def test_normalize_exif_orientation_transposes_dimensions():
    # Create 200x100 RGB JPEG with EXIF Orientation=6 (90 deg CW -> visual 100x200)
    im = Image.new("RGB", (200, 100), (30, 140, 210))
    draw = ImageDraw.Draw(im)
    draw.rectangle([10, 10, 180, 50], fill=(240, 200, 30))
    exif = im.getexif()
    exif[274] = 6  # Orientation tag
    buf = io.BytesIO()
    im.save(buf, format="JPEG", exif=exif.tobytes())

    res = normalize_raster_image(
        buf.getvalue(),
        asset_id="img_exif",
        sha256_digest="exifhash",
        source_document_type="pptx",
        declared_mime_type="image/png",  # Intentionally wrong declared MIME
    )
    assert res.status == "ready"
    # Sniffs true JPEG format rather than trusting wrong declared image/png MIME
    assert res.original_mime_type == "image/jpeg"
    assert res.original_width == 200 and res.original_height == 100
    assert res.normalized_width == 100 and res.normalized_height == 200


def test_normalize_decorative_filtering_invalid_bytes_and_limits():
    # < 48x48 decorative icon skipped
    tiny = normalize_raster_image(
        _make_solid_png(32, 32),
        asset_id="icon",
        sha256_digest="i1",
        source_document_type="pptx",
    )
    assert tiny.status == "skipped_decorative"

    # < 1 KB uniform solid bar skipped
    uniform_small = normalize_raster_image(
        _make_solid_png(120, 60),
        asset_id="spacer",
        sha256_digest="i2",
        source_document_type="docx",
    )
    assert uniform_small.original_byte_size < 1024
    assert uniform_small.status == "skipped_decorative"

    # Invalid corrupt bytes -> error
    corrupt = normalize_raster_image(
        b"\x89PNG\r\n\x1a\ncorrupt-data",
        asset_id="bad",
        sha256_digest="i3",
        source_document_type="docx",
    )
    assert corrupt.status == "error"

    # Exceeding max_image_pixels -> error cleanly without full pixel allocation
    huge_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">IIBBBBB", 6000, 6000, 8, 2, 0, 0, 0)
    crc = zlib.crc32(huge_hdr[12:]) & 0xFFFFFFFF
    huge_png = huge_hdr + struct.pack(">I", crc) + struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND") & 0xFFFFFFFF)
    bombed = normalize_raster_image(
        huge_png,
        asset_id="bomb",
        sha256_digest="i4",
        source_document_type="docx",
        max_image_pixels=1_000_000,
    )
    assert bombed.status == "error"
    assert "bomb" in bombed.reason.lower() or "limit" in bombed.reason.lower()


# ---------------------------------------------------------------------------
# 4. Security: Vector Formats Never Decoded & Unique/Byte Caps
# ---------------------------------------------------------------------------


def test_vector_formats_never_decoded_by_pillow():
    svg_bytes = b'<svg xmlns="http://www.w3.org/2000/svg" width="200" height="200"><rect width="200" height="200"/></svg>'
    emf_bytes = b"\x01\x00\x00\x00" + b"\x00" * 36 + b" EMF" + b"\x00" * 20
    wmf_bytes = b"\xd7\xcd\xc6\x9a" + b"\x00" * 30

    with patch("PIL.Image.open") as mock_pil_open:
        for idx, (ext, blob) in enumerate([(".svg", svg_bytes), (".emf", emf_bytes), (".wmf", wmf_bytes)], start=1):
            res = normalize_raster_image(
                blob,
                asset_id=f"vec_{idx}",
                sha256_digest=f"vh_{idx}",
                source_document_type="docx",
                archive_member=f"word/media/image{idx}{ext}",
            )
            assert res.status == "skipped_unsupported"
            assert res.normalized_bytes is None
        assert mock_pil_open.call_count == 0


def test_ooxml_unique_image_and_normalized_byte_budget_caps():
    prs = pptx.Presentation()
    for i in range(3):
        slide = prs.slides.add_slide(prs.slide_layouts[6])
        slide.shapes.add_textbox(PptxInches(1), PptxInches(0.5), PptxInches(3), PptxInches(1)).text_frame.text = f"Slide {i+1}"
        # Unique image per slide with distinct stripe count
        im = Image.new("RGB", (180, 120), (255, 255, 255))
        draw = ImageDraw.Draw(im)
        for x in range(0, 180, 10 + i * 3):
            draw.rectangle([x, 0, x + 5, 119], fill=((i * 70 + x) % 255, 90, 180))
        b = io.BytesIO()
        im.save(b, format="PNG")
        slide.shapes.add_picture(io.BytesIO(b.getvalue()), PptxInches(1), PptxInches(2))

    raw = io.BytesIO()
    prs.save(raw)
    pptx_bytes = raw.getvalue()
    extracted = extract_document_structure(pptx_bytes, "3imgs.pptx")
    assert len(extracted.image_assets) == 3

    ctx = prepare_visual_context(
        pptx_bytes,
        extracted,
        max_unique_images=2,
    )
    assert ctx.is_partial is True
    assert sum(1 for im in ctx.images if im.status == "ready") == 2
    assert sum(1 for im in ctx.images if im.status == "skipped_limit") == 1
    assert any("Unique image limit" in w for w in ctx.warnings)
