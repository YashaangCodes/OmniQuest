"""
Phase 5A visual asset extraction and PDF page preparation service for OmniQuest v1.0.

Provides zero-OCR, zero-Gemini deterministic preparation of visual assets:
- Bounded PDF page slicing with pypdf preserving original 1-based page numbers & resources.
- Lazy, security-hardened OOXML raster image extraction from stored DOCX/PPTX bytes.
- Pillow image normalization (format verification, EXIF orientation, transparency, bounded resizing).
- Strict per-item and cumulative byte/page/dimension limits with explicit partial-processing warnings.
"""

from __future__ import annotations

import io
import os
import posixpath
import warnings
import zipfile
from dataclasses import dataclass, field
from typing import Any, Literal

from document_parser import (
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_PIXELS,
    MAX_ZIP_COMPRESSION_RATIO,
    MAX_ZIP_ENTRIES,
    MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES,
    MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES,
    MIN_RATIO_CHECK_UNCOMPRESSED_BYTES,
    ZIP_READ_CHUNK_BYTES,
    DocumentParsingError,
    ExtractedDocument,
    ImageAssetInfo,
    ImageOccurrence,
    _validate_zip_entry_path,
)

# Configurable Phase 5A resource limits
DEFAULT_MAX_VISUAL_PDF_PAGES: int = 20
DEFAULT_PDF_BATCH_PAGE_COUNT: int = 5
DEFAULT_MAX_PDF_BATCH_BYTES: int = 12 * 1024 * 1024  # 12 MB per sub-PDF batch
DEFAULT_MAX_TOTAL_PDF_BATCH_BYTES: int = 24 * 1024 * 1024  # 24 MB cumulative PDF batches

DEFAULT_MAX_UNIQUE_IMAGES: int = 15
DEFAULT_MAX_TOTAL_EXTRACTED_IMAGE_BYTES: int = 25 * 1024 * 1024  # 25 MB cumulative raw bytes
DEFAULT_MAX_TOTAL_NORMALIZED_IMAGE_BYTES: int = 12 * 1024 * 1024  # 12 MB cumulative normalized bytes
DEFAULT_MAX_IMAGE_EDGE: int = 1536
DEFAULT_MAX_NORMALIZED_IMAGE_BYTES: int = 2 * 1024 * 1024  # 2 MB per image

MIN_DECORATIVE_EDGE_PX: int = 48
MIN_DECORATIVE_BYTE_SIZE: int = 1024  # 1 KB

_UNSUPPORTED_VECTOR_EXTS: frozenset[str] = frozenset({".svg", ".emf", ".wmf"})
_SUPPORTED_PIL_FORMATS: frozenset[str] = frozenset(
    {"PNG", "JPEG", "WEBP", "GIF", "BMP", "TIFF"}
)
_PIL_FORMAT_MIME: dict[str, str] = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "WEBP": "image/webp",
    "GIF": "image/gif",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
}


def get_max_visual_pdf_pages() -> int:
    """Retrieve configurable MAX_VISUAL_PDF_PAGES from environment or default (20)."""
    env_val = os.getenv("MAX_VISUAL_PDF_PAGES")
    if env_val:
        try:
            parsed = int(env_val.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_VISUAL_PDF_PAGES


# ---------------------------------------------------------------------------
# Phase 5A Result Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class PreparedPdfBatch:
    """A bounded sub-PDF byte payload preserving exact 1-based original page numbers."""

    batch_index: int
    page_numbers: list[int]
    pdf_bytes: bytes
    byte_size: int
    mime_type: str = "application/pdf"


@dataclass
class PreparedImageAsset:
    """Extraction & normalization result for a deduplicated visual image asset."""

    asset_id: str
    sha256_digest: str
    source_document_type: Literal["pdf", "docx", "pptx", "txt"]
    archive_member: str | None = None
    page_or_slide: int | None = None
    occurrences: list[ImageOccurrence] = field(default_factory=list)
    original_mime_type: str | None = None
    normalized_mime_type: str | None = None
    original_width: int | None = None
    original_height: int | None = None
    normalized_width: int | None = None
    normalized_height: int | None = None
    original_byte_size: int | None = None
    normalized_byte_size: int | None = None
    normalized_bytes: bytes | None = None
    status: Literal[
        "ready",
        "skipped_decorative",
        "skipped_unsupported",
        "skipped_limit",
        "error",
        "missing",
    ] = "ready"
    reason: str | None = None


@dataclass
class PreparedVisualContext:
    """Complete Phase 5A visual preparation bundle linked cleanly to ExtractedDocument."""

    document_id: str | None
    source_document_type: Literal["pdf", "docx", "pptx", "txt"]
    extracted_doc: ExtractedDocument
    pdf_batches: list[PreparedPdfBatch] = field(default_factory=list)
    pages_processed: list[int] = field(default_factory=list)
    pages_skipped: list[int] = field(default_factory=list)
    page_batch_map: dict[int, int] = field(default_factory=dict)
    images: list[PreparedImageAsset] = field(default_factory=list)
    is_partial: bool = False
    warnings: list[str] = field(default_factory=list)
    limits_applied: dict[str, int] = field(default_factory=dict)
    total_extracted_image_bytes: int = 0
    total_normalized_image_bytes: int = 0
    total_pdf_batch_bytes: int = 0


# ---------------------------------------------------------------------------
# PDF Page Preparation
# ---------------------------------------------------------------------------


class _ExtractedByteBudgetExceeded(DocumentParsingError):
    """Internal signal when cumulative extracted image bytes exceed Phase 5A budget."""


def _serialize_pdf_writer(writer: Any) -> bytes:
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def prepare_pdf_batches(
    pdf_bytes: bytes,
    filename: str = "document.pdf",
    *,
    max_visual_pages: int | None = None,
    pages_per_batch: int = DEFAULT_PDF_BATCH_PAGE_COUNT,
    max_batch_bytes: int = DEFAULT_MAX_PDF_BATCH_BYTES,
    max_total_batch_bytes: int = DEFAULT_MAX_TOTAL_PDF_BATCH_BYTES,
) -> tuple[list[PreparedPdfBatch], list[int], list[int], dict[int, int], list[str]]:
    """
    Slice PDF pages safely into bounded sub-PDF batches preserving all page resources
    (fonts, images, Form XObjects, vector graphics) and exact 1-based page ordering.

    Conservative strategy: processes ALL pages `1..N` within `max_visual_pages` so
    `text_only` pages containing vector diagrams or equations are never silently excluded.
    """
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        raise DocumentParsingError(
            f"File '{filename}' is not a valid PDF (missing %PDF header)."
        )

    import pypdf

    eff_max_pages = get_max_visual_pdf_pages() if max_visual_pages is None else max_visual_pages
    eff_max_pages = max(1, eff_max_pages)
    eff_per_batch = max(1, pages_per_batch)

    try:
        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise DocumentParsingError(
            f"Failed to read PDF file '{filename}' for visual preparation: {type(exc).__name__}"
        ) from exc

    total_pages = len(reader.pages)
    if total_pages == 0:
        raise DocumentParsingError(f"PDF file '{filename}' has no pages.")

    warnings_list: list[str] = []
    candidate_pages = list(range(1, min(total_pages, eff_max_pages) + 1))
    skipped_pages = list(range(len(candidate_pages) + 1, total_pages + 1))
    if skipped_pages:
        warnings_list.append(
            f"PDF has {total_pages} pages; visual preparation capped at MAX_VISUAL_PDF_PAGES={eff_max_pages}. "
            f"Skipped pages: {skipped_pages[0]}-{skipped_pages[-1]}."
        )

    batches: list[PreparedPdfBatch] = []
    pages_processed: list[int] = []
    page_batch_map: dict[int, int] = {}
    total_batch_bytes = 0

    current_writer = pypdf.PdfWriter()
    current_pages: list[int] = []
    current_bytes: bytes = b""

    def _flush_current() -> bool:
        nonlocal total_batch_bytes, current_writer, current_pages, current_bytes
        if not current_pages:
            return True
        if not current_bytes:
            current_bytes = _serialize_pdf_writer(current_writer)
        if len(current_bytes) > max_batch_bytes:
            return False
        if total_batch_bytes + len(current_bytes) > max_total_batch_bytes:
            return False

        b_idx = len(batches) + 1
        batches.append(
            PreparedPdfBatch(
                batch_index=b_idx,
                page_numbers=list(current_pages),
                pdf_bytes=current_bytes,
                byte_size=len(current_bytes),
            )
        )
        total_batch_bytes += len(current_bytes)
        for p in current_pages:
            pages_processed.append(p)
            page_batch_map[p] = b_idx
        current_writer = pypdf.PdfWriter()
        current_pages = []
        current_bytes = b""
        return True

    for idx, page_num in enumerate(candidate_pages):
        page_obj = reader.pages[page_num - 1]
        current_writer.add_page(page_obj)
        trial_bytes = _serialize_pdf_writer(current_writer)

        exceeds_limit = (
            len(trial_bytes) > max_batch_bytes
            or (total_batch_bytes + len(trial_bytes)) > max_total_batch_bytes
        )
        # If adding this page pushes a multi-page batch over budget, flush prior pages first
        if exceeds_limit and current_pages:
            prev_writer = pypdf.PdfWriter()
            for existing_p in current_pages:
                prev_writer.add_page(reader.pages[existing_p - 1])
            current_writer = prev_writer
            current_bytes = _serialize_pdf_writer(prev_writer)
            if not _flush_current():
                skipped_pages.extend(candidate_pages[idx:])
                warnings_list.append(
                    "PDF visual preparation stopped early because total batch bytes exceeded safe limit."
                )
                break

            solo_writer = pypdf.PdfWriter()
            solo_writer.add_page(page_obj)
            solo_bytes = _serialize_pdf_writer(solo_writer)
            if len(solo_bytes) > max_batch_bytes or (total_batch_bytes + len(solo_bytes)) > max_total_batch_bytes:
                skipped_pages.extend(candidate_pages[idx:])
                warnings_list.append(
                    f"Page {page_num} exceeds PDF batch byte budget ({max_batch_bytes} / {max_total_batch_bytes} bytes); remaining pages skipped."
                )
                break
            current_writer = solo_writer
            current_pages = [page_num]
            current_bytes = solo_bytes
        elif exceeds_limit:
            skipped_pages.extend(candidate_pages[idx:])
            warnings_list.append(
                f"Page {page_num} exceeds PDF batch byte budget; remaining pages skipped."
            )
            current_writer = pypdf.PdfWriter()
            current_pages = []
            current_bytes = b""
            break
        else:
            current_pages.append(page_num)
            current_bytes = trial_bytes

        if len(current_pages) >= eff_per_batch:
            if not _flush_current():
                skipped_pages.extend(candidate_pages[idx + 1 :])
                warnings_list.append(
                    "PDF visual preparation stopped early due to cumulative PDF batch byte limit."
                )
                break

    if current_pages:
        if not _flush_current():
            skipped_pages.extend(current_pages)
            warnings_list.append(
                "Final PDF batch exceeded cumulative byte limit and was skipped."
            )

    # Sort and deduplicate skipped_pages cleanly while preserving pages_processed order
    skipped_set = sorted(set(skipped_pages))
    return batches, pages_processed, skipped_set, page_batch_map, warnings_list


# ---------------------------------------------------------------------------
# Image Format Sniffing, Decorative Detection & Normalization
# ---------------------------------------------------------------------------


def _looks_like_vector_bytes(data: bytes, archive_member: str | None) -> str | None:
    """Detect SVG/EMF/WMF from extension or magic header before touching Pillow."""
    if archive_member:
        ext = os.path.splitext(archive_member.lower())[1]
        if ext in _UNSUPPORTED_VECTOR_EXTS:
            return ext.lstrip(".").upper()

    head = data[:256].lstrip()
    if head.startswith((b"<svg", b"<?xml")) and b"<svg" in data[:4096].lower():
        return "SVG"
    if len(data) >= 44 and data[:4] == b"\x01\x00\x00\x00" and data[40:44] == b" EMF":
        return "EMF"
    if len(data) >= 4 and data[:4] in (b"\xd7\xcd\xc6\x9a", b"\x01\x00\x09\x00"):
        return "WMF"
    return None


def _is_uniform_solid_image(im: Any) -> bool:
    """Return True if every pixel in the decoded image is uniform (e.g., blank/spacer bar)."""
    try:
        rgb = im.convert("RGB") if im.mode not in ("L", "RGB") else im
        extrema = rgb.getextrema()
        if isinstance(extrema, tuple) and len(extrema) > 0:
            if isinstance(extrema[0], tuple):
                return all(lo == hi for lo, hi in extrema)
            return extrema[0] == extrema[1]
    except Exception:
        return False
    return False


def _has_transparency(im: Any) -> bool:
    if im.mode in ("RGBA", "LA", "PA"):
        alpha = im.getchannel("A")
        lo, _hi = alpha.getextrema()
        return lo < 255
    if "transparency" in getattr(im, "info", {}):
        return True
    return False


def _encode_png(im: Any) -> bytes:
    out = io.BytesIO()
    im.save(out, format="PNG", optimize=True)
    return out.getvalue()


def _encode_jpeg(im: Any, quality: int = 85) -> bytes:
    out = io.BytesIO()
    im.save(out, format="JPEG", quality=quality, optimize=True)
    return out.getvalue()


def normalize_raster_image(
    raw_bytes: bytes,
    *,
    asset_id: str,
    sha256_digest: str,
    source_document_type: Literal["pdf", "docx", "pptx", "txt"],
    archive_member: str | None = None,
    declared_mime_type: str | None = None,
    occurrences: list[ImageOccurrence] | None = None,
    max_edge: int = DEFAULT_MAX_IMAGE_EDGE,
    max_normalized_bytes: int = DEFAULT_MAX_NORMALIZED_IMAGE_BYTES,
    max_image_pixels: int = MAX_IMAGE_PIXELS,
    max_image_dimension: int = MAX_IMAGE_DIMENSION,
) -> PreparedImageAsset:
    """
    Safely verify actual raster image bytes, filter decorative tiny/spacer images,
    apply EXIF orientation, preserve aspect ratio & transparency, and stay within limits.
    """
    occ_list = list(occurrences or [])
    first_page = occ_list[0].page_or_slide if occ_list else None
    raw_size = len(raw_bytes) if raw_bytes is not None else 0

    def _result(
        status: Literal[
            "ready",
            "skipped_decorative",
            "skipped_unsupported",
            "skipped_limit",
            "error",
            "missing",
        ],
        *,
        reason: str | None = None,
        orig_mime: str | None = declared_mime_type,
        norm_mime: str | None = None,
        orig_w: int | None = None,
        orig_h: int | None = None,
        norm_w: int | None = None,
        norm_h: int | None = None,
        norm_bytes: bytes | None = None,
    ) -> PreparedImageAsset:
        return PreparedImageAsset(
            asset_id=asset_id,
            sha256_digest=sha256_digest,
            source_document_type=source_document_type,
            archive_member=archive_member,
            page_or_slide=first_page,
            occurrences=occ_list,
            original_mime_type=orig_mime,
            normalized_mime_type=norm_mime,
            original_width=orig_w,
            original_height=orig_h,
            normalized_width=norm_w,
            normalized_height=norm_h,
            original_byte_size=raw_size,
            normalized_byte_size=len(norm_bytes) if norm_bytes is not None else None,
            normalized_bytes=norm_bytes,
            status=status,
            reason=reason,
        )

    if not raw_bytes:
        return _result("missing", reason="Image payload is empty.")

    vector_type = _looks_like_vector_bytes(raw_bytes, archive_member)
    if vector_type is not None:
        return _result(
            "skipped_unsupported",
            reason=f"Unsupported vector image format ({vector_type}); skipped without decoding.",
        )

    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            prev_limit = Image.MAX_IMAGE_PIXELS
            try:
                Image.MAX_IMAGE_PIXELS = max_image_pixels
                with Image.open(io.BytesIO(raw_bytes)) as opened:
                    pil_format = (opened.format or "").upper()
                    orig_w, orig_h = opened.size
                    detected_mime = (
                        _PIL_FORMAT_MIME.get(pil_format)
                        or Image.MIME.get(pil_format)
                        or declared_mime_type
                    )

                    if pil_format not in _SUPPORTED_PIL_FORMATS:
                        return _result(
                            "skipped_unsupported",
                            reason=f"Unsupported raster format '{pil_format or 'unknown'}'.",
                            orig_mime=detected_mime,
                            orig_w=orig_w,
                            orig_h=orig_h,
                        )

                    if (
                        orig_w <= 0
                        or orig_h <= 0
                        or orig_w > max_image_dimension
                        or orig_h > max_image_dimension
                        or (orig_w * orig_h) > max_image_pixels
                    ):
                        return _result(
                            "error",
                            reason=f"Image dimensions ({orig_w}x{orig_h}) exceed safe limits.",
                            orig_mime=detected_mime,
                            orig_w=orig_w,
                            orig_h=orig_h,
                        )

                    # Tiny icons smaller than 48x48 px are decorative
                    if orig_w < MIN_DECORATIVE_EDGE_PX and orig_h < MIN_DECORATIVE_EDGE_PX:
                        return _result(
                            "skipped_decorative",
                            reason=f"Decorative image smaller than {MIN_DECORATIVE_EDGE_PX}x{MIN_DECORATIVE_EDGE_PX} pixels ({orig_w}x{orig_h}).",
                            orig_mime=detected_mime,
                            orig_w=orig_w,
                            orig_h=orig_h,
                        )

                    # Decode pixels safely after header & dimension guards pass
                    opened.load()
                    oriented = ImageOps.exif_transpose(opened)
                    work_im = oriented.copy()
            finally:
                Image.MAX_IMAGE_PIXELS = prev_limit
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        return _result(
            "error",
            reason=f"Image rejected by decompression-bomb guard ({type(exc).__name__}).",
        )
    except UnidentifiedImageError:
        return _result("error", reason="Invalid or unrecognized raster image bytes.")
    except Exception as exc:
        return _result("error", reason=f"Failed to decode image bytes ({type(exc).__name__}).")

    # Re-check < 1 KB decorative threshold after pixel load so meaningful contrast diagrams can be retained
    if raw_size < MIN_DECORATIVE_BYTE_SIZE:
        w_cur, h_cur = work_im.size
        if (w_cur < 64 and h_cur < 64) or _is_uniform_solid_image(work_im):
            return _result(
                "skipped_decorative",
                reason=f"Decorative small/uniform image smaller than {MIN_DECORATIVE_BYTE_SIZE} bytes ({raw_size} bytes).",
                orig_mime=detected_mime,
                orig_w=orig_w,
                orig_h=orig_h,
            )

    # Preserve aspect ratio when resizing oversized edges
    cur_w, cur_h = work_im.size
    if max(cur_w, cur_h) > max_edge:
        work_im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)

    has_alpha = _has_transparency(work_im)
    encoded_bytes: bytes | None = None
    encoded_mime: str | None = None
    norm_w, norm_h = work_im.size

    if has_alpha:
        rgba_im = work_im.convert("RGBA")
        png_bytes = _encode_png(rgba_im)
        if len(png_bytes) <= max_normalized_bytes:
            encoded_bytes = png_bytes
            encoded_mime = "image/png"
        else:
            # Composite onto white background before JPEG fallback if lossless RGBA exceeds cap
            bg = Image.new("RGB", rgba_im.size, (255, 255, 255))
            bg.paste(rgba_im, mask=rgba_im.getchannel("A"))
            work_im = bg
            has_alpha = False

    if not has_alpha and encoded_bytes is None:
        rgb_im = work_im.convert("RGB")
        # Keep PNG for small/moderate graphics originally non-JPEG when within budget; else JPEG
        if pil_format != "JPEG":
            png_try = _encode_png(rgb_im)
            if len(png_try) <= max_normalized_bytes:
                encoded_bytes = png_try
                encoded_mime = "image/png"

        if encoded_bytes is None:
            for quality in (85, 75, 60, 45):
                jpg_try = _encode_jpeg(rgb_im, quality=quality)
                if len(jpg_try) <= max_normalized_bytes:
                    encoded_bytes = jpg_try
                    encoded_mime = "image/jpeg"
                    break

        # Final dimension step-down loop if still > max_normalized_bytes
        if encoded_bytes is None:
            scaled_im = rgb_im.copy()
            for scale in (0.75, 0.5, 0.35):
                new_w = max(1, int(rgb_im.width * scale))
                new_h = max(1, int(rgb_im.height * scale))
                scaled_im = rgb_im.resize((new_w, new_h), Image.Resampling.LANCZOS)
                jpg_try = _encode_jpeg(scaled_im, quality=70)
                if len(jpg_try) <= max_normalized_bytes:
                    encoded_bytes = jpg_try
                    encoded_mime = "image/jpeg"
                    norm_w, norm_h = scaled_im.size
                    break

    if encoded_bytes is None or len(encoded_bytes) > max_normalized_bytes:
        return _result(
            "skipped_limit",
            reason=f"Normalized image could not fit within {max_normalized_bytes} bytes.",
            orig_mime=detected_mime,
            orig_w=orig_w,
            orig_h=orig_h,
        )

    return _result(
        "ready",
        orig_mime=detected_mime,
        norm_mime=encoded_mime,
        orig_w=orig_w,
        orig_h=orig_h,
        norm_w=norm_w,
        norm_h=norm_h,
        norm_bytes=encoded_bytes,
    )


# ---------------------------------------------------------------------------
# Lazy, Security-Checked OOXML Image Extraction
# ---------------------------------------------------------------------------


def _read_zip_member_safely(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    filename: str,
    *,
    cumulative_bytes: int,
    max_total_extracted_bytes: int,
) -> bytes:
    """Read one ZIP member incrementally enforcing per-entry, cumulative, and ratio limits."""
    if info.flag_bits & 0x1:
        raise DocumentParsingError(f"Archive '{filename}' contains encrypted entry '{info.filename}'.")
    unix_mode = (info.external_attr >> 16) & 0o170000
    if unix_mode == 0o120000:
        raise DocumentParsingError(f"Archive '{filename}' contains symlink entry '{info.filename}'.")
    if info.file_size > MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
        raise DocumentParsingError(f"Archive entry '{info.filename}' exceeds maximum uncompressed size.")

    buf = bytearray()
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(ZIP_READ_CHUNK_BYTES)
            if not chunk:
                break
            buf.extend(chunk)
            entry_len = len(buf)
            if entry_len > MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
                raise DocumentParsingError(
                    f"Archive entry '{info.filename}' exceeds maximum uncompressed size."
                )
            if (cumulative_bytes + entry_len) > max_total_extracted_bytes:
                raise _ExtractedByteBudgetExceeded(
                    f"Extracted image bytes from '{filename}' exceed {max_total_extracted_bytes} byte cap."
                )
            if entry_len > MIN_RATIO_CHECK_UNCOMPRESSED_BYTES:
                if info.compress_size <= 0 or (entry_len / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO:
                    raise DocumentParsingError(
                        f"Archive '{filename}' rejected due to suspicious compression ratio in '{info.filename}'."
                    )
    return bytes(buf)


def _prepare_ooxml_images(
    archive_bytes: bytes,
    extracted_doc: ExtractedDocument,
    *,
    max_unique_images: int,
    max_total_extracted_bytes: int,
    max_total_normalized_bytes: int,
    max_image_edge: int,
    max_normalized_image_bytes: int,
) -> tuple[list[PreparedImageAsset], int, int, bool, list[str]]:
    """Extract and normalize unique raster image assets referenced by DOCX/PPTX."""
    warnings_list: list[str] = []
    prepared_images: list[PreparedImageAsset] = []
    total_extracted = 0
    total_normalized = 0
    is_partial = False

    if not extracted_doc.image_assets:
        return prepared_images, 0, 0, False, warnings_list

    # Group occurrences by asset_id while preserving document order
    occurrences_by_asset: dict[str, list[ImageOccurrence]] = {}
    for occ in extracted_doc.image_occurrences:
        occurrences_by_asset.setdefault(occ.asset_id, []).append(occ)

    raster_candidates: list[ImageAssetInfo] = [
        asset
        for asset in extracted_doc.image_assets.values()
        if any(
            occ.asset_type == "embedded_image"
            for occ in occurrences_by_asset.get(asset.asset_id, [])
        )
        or asset.archive_member is not None
    ]

    if not raster_candidates:
        return prepared_images, 0, 0, False, warnings_list

    stream = io.BytesIO(archive_bytes)
    if stream.read(4) != b"PK\x03\x04":
        raise DocumentParsingError(
            f"File '{extracted_doc.filename}' does not appear to be a valid ZIP archive."
        )
    stream.seek(0)

    try:
        with zipfile.ZipFile(stream, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise DocumentParsingError(
                    f"Archive '{extracted_doc.filename}' exceeds maximum ZIP entry count ({MAX_ZIP_ENTRIES})."
                )
            info_by_norm: dict[str, zipfile.ZipInfo] = {}
            header_total = 0
            for info in infos:
                norm = _validate_zip_entry_path(info.filename, extracted_doc.filename)
                if norm in info_by_norm:
                    raise DocumentParsingError(
                        f"Archive '{extracted_doc.filename}' contains duplicate entry '{norm}'."
                    )
                header_total += info.file_size
                if header_total > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                    raise DocumentParsingError(
                        f"Archive '{extracted_doc.filename}' exceeds maximum decompressed size."
                    )
                info_by_norm[norm] = info

            processed_count = 0
            for asset in raster_candidates:
                occs = occurrences_by_asset.get(asset.asset_id, [])
                first_page = occs[0].page_or_slide if occs else None
                member = asset.archive_member

                if processed_count >= max_unique_images:
                    is_partial = True
                    reason = f"Unique image limit reached ({max_unique_images}); asset skipped."
                    prepared_images.append(
                        PreparedImageAsset(
                            asset_id=asset.asset_id,
                            sha256_digest=asset.sha256_digest,
                            source_document_type=extracted_doc.file_format,
                            archive_member=member,
                            page_or_slide=first_page,
                            occurrences=occs,
                            original_mime_type=asset.mime_type,
                            original_width=asset.width,
                            original_height=asset.height,
                            original_byte_size=asset.byte_size,
                            status="skipped_limit",
                            reason=reason,
                        )
                    )
                    warnings_list.append(f"{asset.asset_id}: {reason}")
                    continue

                if not member:
                    is_partial = True
                    reason = "Missing archive member path on image asset."
                    prepared_images.append(
                        PreparedImageAsset(
                            asset_id=asset.asset_id,
                            sha256_digest=asset.sha256_digest,
                            source_document_type=extracted_doc.file_format,
                            page_or_slide=first_page,
                            occurrences=occs,
                            status="missing",
                            reason=reason,
                        )
                    )
                    warnings_list.append(f"{asset.asset_id}: {reason}")
                    continue

                # Never trust archive_member without full path-traversal validation & expected media prefix
                norm_member = _validate_zip_entry_path(member, extracted_doc.filename)
                expected_prefix = "word/media/" if extracted_doc.file_format == "docx" else "ppt/media/"
                if not norm_member.lower().startswith(expected_prefix):
                    raise DocumentParsingError(
                        f"Archive '{extracted_doc.filename}' referenced unexpected image path '{member}'."
                    )

                info = info_by_norm.get(norm_member)
                if info is None:
                    is_partial = True
                    reason = f"Referenced archive member '{norm_member}' was not found."
                    prepared_images.append(
                        PreparedImageAsset(
                            asset_id=asset.asset_id,
                            sha256_digest=asset.sha256_digest,
                            source_document_type=extracted_doc.file_format,
                            archive_member=norm_member,
                            page_or_slide=first_page,
                            occurrences=occs,
                            status="missing",
                            reason=reason,
                        )
                    )
                    warnings_list.append(f"{asset.asset_id}: {reason}")
                    continue

                try:
                    raw_img = _read_zip_member_safely(
                        zf,
                        info,
                        extracted_doc.filename,
                        cumulative_bytes=total_extracted,
                        max_total_extracted_bytes=max_total_extracted_bytes,
                    )
                except _ExtractedByteBudgetExceeded as exc:
                    is_partial = True
                    prepared_images.append(
                        PreparedImageAsset(
                            asset_id=asset.asset_id,
                            sha256_digest=asset.sha256_digest,
                            source_document_type=extracted_doc.file_format,
                            archive_member=norm_member,
                            page_or_slide=first_page,
                            occurrences=occs,
                            status="skipped_limit",
                            reason=str(exc.detail),
                        )
                    )
                    warnings_list.append(f"{asset.asset_id}: {exc.detail}")
                    continue

                total_extracted += len(raw_img)
                normalized = normalize_raster_image(
                    raw_img,
                    asset_id=asset.asset_id,
                    sha256_digest=asset.sha256_digest,
                    source_document_type=extracted_doc.file_format,
                    archive_member=norm_member,
                    declared_mime_type=asset.mime_type,
                    occurrences=occs,
                    max_edge=max_image_edge,
                    max_normalized_bytes=max_normalized_image_bytes,
                )

                if normalized.status == "ready" and normalized.normalized_byte_size is not None:
                    if (total_normalized + normalized.normalized_byte_size) > max_total_normalized_bytes:
                        is_partial = True
                        normalized = PreparedImageAsset(
                            asset_id=normalized.asset_id,
                            sha256_digest=normalized.sha256_digest,
                            source_document_type=normalized.source_document_type,
                            archive_member=normalized.archive_member,
                            page_or_slide=normalized.page_or_slide,
                            occurrences=normalized.occurrences,
                            original_mime_type=normalized.original_mime_type,
                            original_width=normalized.original_width,
                            original_height=normalized.original_height,
                            original_byte_size=normalized.original_byte_size,
                            status="skipped_limit",
                            reason=(
                                f"Cumulative normalized image budget ({max_total_normalized_bytes} bytes) exceeded."
                            ),
                        )
                        warnings_list.append(f"{asset.asset_id}: {normalized.reason}")
                    else:
                        total_normalized += normalized.normalized_byte_size
                        processed_count += 1
                elif normalized.status in ("skipped_unsupported", "error", "missing", "skipped_limit"):
                    is_partial = True
                    if normalized.reason:
                        warnings_list.append(f"{asset.asset_id}: {normalized.reason}")

                prepared_images.append(normalized)
    except DocumentParsingError:
        raise
    except zipfile.BadZipFile as exc:
        raise DocumentParsingError(
            f"Archive '{extracted_doc.filename}' is corrupted: {type(exc).__name__}"
        ) from exc

    return prepared_images, total_extracted, total_normalized, is_partial, warnings_list


# ---------------------------------------------------------------------------
# Unified Phase 5A Entrypoint
# ---------------------------------------------------------------------------


def prepare_visual_context(
    original_bytes: bytes,
    extracted_doc: ExtractedDocument,
    *,
    document_id: str | None = None,
    max_visual_pages: int | None = None,
    pages_per_batch: int = DEFAULT_PDF_BATCH_PAGE_COUNT,
    max_pdf_batch_bytes: int = DEFAULT_MAX_PDF_BATCH_BYTES,
    max_total_pdf_batch_bytes: int = DEFAULT_MAX_TOTAL_PDF_BATCH_BYTES,
    max_unique_images: int = DEFAULT_MAX_UNIQUE_IMAGES,
    max_total_extracted_image_bytes: int = DEFAULT_MAX_TOTAL_EXTRACTED_IMAGE_BYTES,
    max_total_normalized_image_bytes: int = DEFAULT_MAX_TOTAL_NORMALIZED_IMAGE_BYTES,
    max_image_edge: int = DEFAULT_MAX_IMAGE_EDGE,
    max_normalized_image_bytes: int = DEFAULT_MAX_NORMALIZED_IMAGE_BYTES,
) -> PreparedVisualContext:
    """
    Prepare bounded visual inputs (sub-PDF batches and normalized raster images)
    from a validated document without calling Gemini or running OCR.
    """
    eff_max_pages = get_max_visual_pdf_pages() if max_visual_pages is None else max_visual_pages
    limits_applied = {
        "max_visual_pdf_pages": eff_max_pages,
        "pages_per_batch": pages_per_batch,
        "max_pdf_batch_bytes": max_pdf_batch_bytes,
        "max_total_pdf_batch_bytes": max_total_pdf_batch_bytes,
        "max_unique_images": max_unique_images,
        "max_total_extracted_image_bytes": max_total_extracted_image_bytes,
        "max_total_normalized_image_bytes": max_total_normalized_image_bytes,
        "max_image_edge": max_image_edge,
        "max_normalized_image_bytes": max_normalized_image_bytes,
        "max_image_pixels": MAX_IMAGE_PIXELS,
        "max_image_dimension": MAX_IMAGE_DIMENSION,
    }

    if extracted_doc.file_format == "pdf":
        batches, processed, skipped, batch_map, warnings_list = prepare_pdf_batches(
            original_bytes,
            extracted_doc.filename,
            max_visual_pages=eff_max_pages,
            pages_per_batch=pages_per_batch,
            max_batch_bytes=max_pdf_batch_bytes,
            max_total_batch_bytes=max_total_pdf_batch_bytes,
        )
        total_batch_bytes = sum(b.byte_size for b in batches)
        return PreparedVisualContext(
            document_id=document_id,
            source_document_type="pdf",
            extracted_doc=extracted_doc,
            pdf_batches=batches,
            pages_processed=processed,
            pages_skipped=skipped,
            page_batch_map=batch_map,
            is_partial=bool(skipped),
            warnings=warnings_list,
            limits_applied=limits_applied,
            total_pdf_batch_bytes=total_batch_bytes,
        )

    if extracted_doc.file_format in ("docx", "pptx"):
        images, ext_bytes, norm_bytes, is_partial, warnings_list = _prepare_ooxml_images(
            original_bytes,
            extracted_doc,
            max_unique_images=max_unique_images,
            max_total_extracted_bytes=max_total_extracted_image_bytes,
            max_total_normalized_bytes=max_total_normalized_image_bytes,
            max_image_edge=max_image_edge,
            max_normalized_image_bytes=max_normalized_image_bytes,
        )
        all_slides = [u.index for u in extracted_doc.units]
        return PreparedVisualContext(
            document_id=document_id,
            source_document_type=extracted_doc.file_format,
            extracted_doc=extracted_doc,
            pages_processed=all_slides,
            images=images,
            is_partial=is_partial,
            warnings=warnings_list,
            limits_applied=limits_applied,
            total_extracted_image_bytes=ext_bytes,
            total_normalized_image_bytes=norm_bytes,
        )

    return PreparedVisualContext(
        document_id=document_id,
        source_document_type=extracted_doc.file_format,
        extracted_doc=extracted_doc,
        pages_processed=[1],
        limits_applied=limits_applied,
    )
