"""
Document parsing, structural extraction, and archive security service for OmniQuest v1.0.

Phase 4 upgrade (zero-vision foundation):
- Supports PDF, DOCX, PPTX, and TXT files.
- Preserves DOCX reading order via iter_inner_content() + recursive nested tables & image refs.
- Recursively traverses PPTX GroupShapes, extracts native chart XML data & speaker notes.
- Adds 1-based [Page N] markers to PDFs and distinguishes text-only, mixed, scanned, and blank pages.
- Enforces strict ZIP archive decompression-bomb, path-traversal, and image-dimension guards.
- Produces an internal ExtractedDocument + deduplicated image asset inventory for Phase 5.
"""

from __future__ import annotations

import hashlib
import io
import os
import posixpath
import re
import warnings
import zipfile
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Literal

from fastapi import HTTPException

from game_logic import sanitize_document_text

# Default upload limit: 10 MB (configurable via MAX_UPLOAD_SIZE_BYTES)
DEFAULT_MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024

# Strict ZIP / OOXML decompression-bomb and security safeguards
MAX_ZIP_ENTRIES: int = 2_000
MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES: int = 25 * 1024 * 1024  # 25 MB per member
MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES: int = 100 * 1024 * 1024  # 100 MB cumulative
MAX_ZIP_COMPRESSION_RATIO: float = 100.0
MIN_RATIO_CHECK_UNCOMPRESSED_BYTES: int = 64 * 1024  # Avoid false positives on tiny XML parts
ZIP_READ_CHUNK_BYTES: int = 64 * 1024

# Raster image dimension caps checked from header metadata (no pixel decoding)
MAX_IMAGE_PIXELS: int = 25_000_000
MAX_IMAGE_DIMENSION: int = 10_000

_RASTER_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff"}
)
_EXTENSION_MIME_MAP: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".svg": "image/svg+xml",
    ".emf": "image/x-emf",
    ".wmf": "image/x-wmf",
}

_CHARTEX_URI_FRAGMENT = "chartex"


def get_max_upload_size_bytes() -> int:
    """Retrieve maximum upload size from environment or use default."""
    env_val = os.getenv("MAX_UPLOAD_SIZE_BYTES")
    if env_val:
        try:
            parsed = int(env_val.strip())
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_MAX_UPLOAD_SIZE_BYTES


class DocumentParsingError(HTTPException):
    """HTTP 400 exception with a specific document parsing failure message."""

    def __init__(self, detail: str):
        super().__init__(status_code=400, detail=detail)


class FileTooLargeError(HTTPException):
    """HTTP 413 exception for files exceeding the allowed size."""

    def __init__(self, detail: str):
        super().__init__(status_code=413, detail=detail)


# ---------------------------------------------------------------------------
# Internal Structural Models (Phase 4 -> Phase 5 Metadata Contract)
# ---------------------------------------------------------------------------


@dataclass
class ImageAssetInfo:
    """Metadata describing a unique embedded image or PDF visual asset."""

    asset_id: str
    sha256_digest: str
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    byte_size: int | None = None
    archive_member: str | None = None
    extraction_note: str | None = None


@dataclass
class ImageOccurrence:
    """Location reference linking a visual asset to its page, slide, or container."""

    asset_id: str
    page_or_slide: int | None
    source_location: str
    asset_type: str = "embedded_image"
    extraction_note: str | None = None


@dataclass
class DocumentUnitInfo:
    """Per-page, per-slide, or per-document structural classification."""

    unit_type: Literal["pdf_page", "pptx_slide", "docx_body", "txt_body"]
    index: int
    classification: Literal[
        "text_only", "image_only_scanned", "mixed_text_and_image", "blank"
    ]
    has_text: bool
    has_images: bool
    image_asset_ids: list[str] = field(default_factory=list)
    chart_count: int = 0
    has_speaker_notes: bool = False
    limitations: list[str] = field(default_factory=list)


@dataclass
class ChartSummary:
    """Structured metadata and series data extracted from native PPTX charts."""

    slide_number: int
    source_location: str
    title: str | None = None
    chart_type: str | None = None
    categories: list[str] = field(default_factory=list)
    series: list[dict[str, Any]] = field(default_factory=list)
    is_complete: bool = True
    limitation: str | None = None


@dataclass
class ExtractedDocument:
    """Complete Phase 4 extraction result preserving structure & visual inventory."""

    filename: str
    file_format: Literal["pdf", "docx", "pptx", "txt"]
    text: str
    unit_count: int
    units: list[DocumentUnitInfo] = field(default_factory=list)
    image_assets: dict[str, ImageAssetInfo] = field(default_factory=dict)
    image_occurrences: list[ImageOccurrence] = field(default_factory=list)
    charts: list[ChartSummary] = field(default_factory=list)
    has_visual_content: bool = False
    requires_vision_processing: bool = False
    is_scanned_only: bool = False
    limitations: list[str] = field(default_factory=list)
    archive_audit: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# Upload Size, ZIP Bomb & Image Header Validation
# ---------------------------------------------------------------------------


def _validate_file_size(content: bytes, max_bytes: int, filename: str) -> None:
    """Validate that file content is non-empty and within size limit."""
    if not content or len(content) == 0:
        raise DocumentParsingError(f"Uploaded file '{filename}' is empty.")
    if len(content) > max_bytes:
        max_mb = max_bytes / (1024 * 1024)
        raise FileTooLargeError(
            f"File '{filename}' exceeds maximum allowed size of {max_mb:.1f} MB."
        )


def _validate_zip_entry_path(name: str, filename: str) -> str:
    """Reject path traversal, unsafe separators, and absolute/drive paths in ZIP entries."""
    if not name or "\x00" in name:
        raise DocumentParsingError(
            f"Archive '{filename}' contains an invalid empty or null-byte entry path."
        )
    if "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise DocumentParsingError(
            f"Archive '{filename}' contains an unsafe path '{name}'."
        )
    parts = [part for part in name.split("/") if part]
    if any(part == ".." for part in parts):
        raise DocumentParsingError(
            f"Archive '{filename}' contains a path-traversal entry '{name}'."
        )
    return posixpath.normpath(name)


def _inspect_raster_image_header(
    img_bytes: bytes, member_name: str, filename: str
) -> tuple[int | None, int | None, str | None, str | None]:
    """
    Inspect raster image dimensions from headers without decoding pixel buffers.
    Enforces MAX_IMAGE_PIXELS and MAX_IMAGE_DIMENSION against decompression bombs.
    Returns `(width, height, mime_type, extraction_note)`.
    """
    ext = os.path.splitext(member_name.lower())[1]
    fallback_mime = _EXTENSION_MIME_MAP.get(ext)
    if ext not in _RASTER_EXTENSIONS:
        return None, None, fallback_mime, f"Non-raster or vector asset ({ext or 'unknown'})"

    try:
        from PIL import Image, UnidentifiedImageError
    except ImportError:
        return None, None, fallback_mime, "Pillow unavailable for dimension inspection."

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            previous_limit = Image.MAX_IMAGE_PIXELS
            try:
                Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
                with Image.open(io.BytesIO(img_bytes)) as im:
                    width, height = im.size
                    mime = Image.MIME.get(im.format or "") or fallback_mime
            finally:
                Image.MAX_IMAGE_PIXELS = previous_limit
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise DocumentParsingError(
            f"Embedded image '{member_name}' in '{filename}' exceeds safe pixel limits."
        ) from exc
    except UnidentifiedImageError:
        return None, None, fallback_mime, "Unrecognized image header."
    except OSError:
        return None, None, fallback_mime, "Unable to read image header."

    if width <= 0 or height <= 0:
        return None, None, mime, "Invalid non-positive image dimensions."

    if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION or (width * height) > MAX_IMAGE_PIXELS:
        raise DocumentParsingError(
            f"Embedded image '{member_name}' in '{filename}' exceeds safe dimension limits ({width}x{height})."
        )

    return width, height, mime, None


def _validate_zip_archive(
    stream: BinaryIO,
    filename: str,
    required_entry: str,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """
    Validate an OOXML ZIP container against decompression bombs, forged sizes,
    path traversal, symlinks, encrypted entries, and oversized image assets.

    Returns `(archive_audit, media_metadata_by_member)`.
    """
    stream.seek(0)
    magic = stream.read(4)
    if magic != b"PK\x03\x04":
        raise DocumentParsingError(
            f"File '{filename}' does not appear to be a valid archive document (invalid header)."
        )

    stream.seek(0)
    media_inventory: dict[str, dict[str, Any]] = {}
    seen_names: set[str] = set()
    total_compressed = 0
    total_uncompressed = 0
    entry_count = 0

    try:
        with zipfile.ZipFile(stream, "r") as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise DocumentParsingError(
                    f"Archive '{filename}' exceeds maximum allowed entry count ({MAX_ZIP_ENTRIES})."
                )

            header_total = 0
            for info in infos:
                norm_name = _validate_zip_entry_path(info.filename, filename)
                if norm_name in seen_names:
                    raise DocumentParsingError(
                        f"Archive '{filename}' contains duplicate entry '{norm_name}'."
                    )
                seen_names.add(norm_name)

                # Reject encrypted entries or ZIP symbolic links
                if info.flag_bits & 0x1:
                    raise DocumentParsingError(
                        f"Archive '{filename}' contains encrypted entries, which are unsupported."
                    )
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise DocumentParsingError(
                        f"Archive '{filename}' contains a symbolic link entry '{norm_name}'."
                    )

                if info.file_size > MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
                    raise DocumentParsingError(
                        f"Archive entry '{norm_name}' in '{filename}' exceeds maximum uncompressed size."
                    )
                header_total += info.file_size
                if header_total > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                    raise DocumentParsingError(
                        f"Archive '{filename}' exceeds maximum allowed decompressed size."
                    )
                if info.file_size > MIN_RATIO_CHECK_UNCOMPRESSED_BYTES:
                    if info.compress_size <= 0 or (info.file_size / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO:
                        raise DocumentParsingError(
                            f"Archive '{filename}' rejected due to suspicious compression ratio in '{norm_name}'."
                        )

            if required_entry not in seen_names:
                raise DocumentParsingError(
                    f"File '{filename}' is not a valid document archive (missing '{required_entry}')."
                )

            # Stream-verify actual decompressed sizes to defeat forged central-directory headers
            for info in infos:
                if info.is_dir():
                    continue
                entry_count += 1
                total_compressed += max(0, info.compress_size)
                is_media = info.filename.startswith(("word/media/", "ppt/media/"))
                media_buf = bytearray() if is_media else None
                entry_actual_bytes = 0

                with zf.open(info, "r") as member_stream:
                    while True:
                        chunk = member_stream.read(ZIP_READ_CHUNK_BYTES)
                        if not chunk:
                            break
                        entry_actual_bytes += len(chunk)
                        total_uncompressed += len(chunk)

                        if entry_actual_bytes > MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
                            raise DocumentParsingError(
                                f"Archive entry '{info.filename}' in '{filename}' exceeds maximum uncompressed size."
                            )
                        if total_uncompressed > MAX_ZIP_TOTAL_UNCOMPRESSED_BYTES:
                            raise DocumentParsingError(
                                f"Archive '{filename}' exceeds maximum allowed decompressed size."
                            )
                        if entry_actual_bytes > MIN_RATIO_CHECK_UNCOMPRESSED_BYTES:
                            if (
                                info.compress_size <= 0
                                or (entry_actual_bytes / info.compress_size) > MAX_ZIP_COMPRESSION_RATIO
                            ):
                                raise DocumentParsingError(
                                    f"Archive '{filename}' rejected due to suspicious compression ratio in '{info.filename}'."
                                )
                        if media_buf is not None:
                            media_buf.extend(chunk)

                if is_media and media_buf is not None:
                    raw_media = bytes(media_buf)
                    width, height, mime, note = _inspect_raster_image_header(
                        raw_media, info.filename, filename
                    )
                    media_inventory[posixpath.normpath(info.filename)] = {
                        "sha256": hashlib.sha256(raw_media).hexdigest(),
                        "byte_size": len(raw_media),
                        "width": width,
                        "height": height,
                        "mime_type": mime,
                        "extraction_note": note,
                    }
    except DocumentParsingError:
        raise
    except zipfile.BadZipFile as exc:
        raise DocumentParsingError(
            f"File '{filename}' is corrupted or not a valid ZIP archive: {type(exc).__name__}"
        ) from exc
    except Exception as exc:
        raise DocumentParsingError(
            f"Failed to validate archive '{filename}': {type(exc).__name__}"
        ) from exc

    audit = {
        "entry_count": entry_count,
        "compressed_bytes": total_compressed,
        "uncompressed_bytes": total_uncompressed,
        "media_count": len(media_inventory),
    }
    return audit, media_inventory


# ---------------------------------------------------------------------------
# Deduplicated Image Inventory Helper
# ---------------------------------------------------------------------------


class _AssetRegistry:
    """Deduplicates identical binary images via SHA-256 while tracking ordered occurrences."""

    def __init__(self) -> None:
        self.assets: dict[str, ImageAssetInfo] = {}
        self.occurrences: list[ImageOccurrence] = []
        self._digest_to_id: dict[str, str] = {}

    def register_bytes(
        self,
        *,
        blob: bytes | None = None,
        digest: str | None = None,
        archive_member: str | None = None,
        mime_type: str | None = None,
        width: int | None = None,
        height: int | None = None,
        byte_size: int | None = None,
        page_or_slide: int | None = None,
        source_location: str,
        asset_type: str = "embedded_image",
        extraction_note: str | None = None,
    ) -> str:
        eff_digest = digest or hashlib.sha256(blob or source_location.encode("utf-8")).hexdigest()
        asset_id = self._digest_to_id.get(eff_digest)
        if asset_id is None:
            asset_id = f"img_{len(self.assets) + 1}"
            self._digest_to_id[eff_digest] = asset_id
            self.assets[asset_id] = ImageAssetInfo(
                asset_id=asset_id,
                sha256_digest=eff_digest,
                mime_type=mime_type,
                width=width,
                height=height,
                byte_size=byte_size if byte_size is not None else (len(blob) if blob is not None else None),
                archive_member=archive_member,
                extraction_note=extraction_note,
            )

        self.occurrences.append(
            ImageOccurrence(
                asset_id=asset_id,
                page_or_slide=page_or_slide,
                source_location=source_location,
                asset_type=asset_type,
                extraction_note=extraction_note,
            )
        )
        return asset_id


# ---------------------------------------------------------------------------
# PDF Structural Extraction
# ---------------------------------------------------------------------------


def _pdf_ref_key(raw_ref: Any, resolved_obj: Any = None) -> tuple[Any, ...]:
    """Return canonical PDF indirect-object identity `(idnum, generation)` with Python `id()` fallback."""
    for candidate in (
        raw_ref,
        getattr(raw_ref, "indirect_reference", None),
        getattr(resolved_obj, "indirect_reference", None),
    ):
        idnum = getattr(candidate, "idnum", None)
        generation = getattr(candidate, "generation", None)
        if isinstance(idnum, int) and isinstance(generation, int):
            return ("indirect", idnum, generation)
    target = resolved_obj if resolved_obj is not None else raw_ref
    return ("pyid", id(target))


def _inspect_pdf_page_images(
    page: Any,
    page_num: int,
    registry: _AssetRegistry,
) -> list[str]:
    """
    Inspect PDF page /XObject resources for image assets without decoding image pixels.
    Recurses into Form XObjects safely using PDF `(idnum, generation)` cycle tracking.
    """
    from pypdf.generic import DictionaryObject

    page_asset_ids: list[str] = []
    visited_refs: set[tuple[Any, ...]] = set()
    counter = 0

    def _walk_resources(resources: Any, depth: int = 0) -> None:
        nonlocal counter
        if depth > 4 or resources is None:
            return
        try:
            res_obj = resources.get_object() if hasattr(resources, "get_object") else resources
        except Exception:
            return
        if not isinstance(res_obj, (dict, DictionaryObject)):
            return

        xobj_container = res_obj.get("/XObject")
        if xobj_container is None:
            return
        try:
            xobjs = xobj_container.get_object() if hasattr(xobj_container, "get_object") else xobj_container
        except Exception:
            return
        if not isinstance(xobjs, (dict, DictionaryObject)):
            return

        for key in list(xobjs.keys()):
            try:
                raw_ref = xobjs.raw_get(key) if hasattr(xobjs, "raw_get") else xobjs[key]
                obj = raw_ref.get_object() if hasattr(raw_ref, "get_object") else raw_ref
            except Exception:
                continue

            ref_key = _pdf_ref_key(raw_ref, obj)
            if ref_key in visited_refs:
                continue
            visited_refs.add(ref_key)

            if not hasattr(obj, "get"):
                continue

            subtype = str(obj.get("/Subtype", ""))
            if subtype == "/Image":
                counter += 1
                width = obj.get("/Width")
                height = obj.get("/Height")
                raw_filter = obj.get("/Filter")
                filter_name = str(raw_filter) if raw_filter is not None else None
                raw_data = getattr(obj, "_data", None)
                byte_len = len(raw_data) if isinstance(raw_data, (bytes, bytearray)) else None
                digest = hashlib.sha256(
                    f"pdf_p{page_num}_xobj{counter}_{width}x{height}_{filter_name}_{byte_len}".encode("utf-8")
                ).hexdigest()
                if isinstance(raw_data, (bytes, bytearray)) and len(raw_data) <= MAX_ZIP_ENTRY_UNCOMPRESSED_BYTES:
                    digest = hashlib.sha256(bytes(raw_data)).hexdigest()

                asset_id = registry.register_bytes(
                    digest=digest,
                    mime_type=_pdf_filter_to_mime(filter_name),
                    width=int(width) if isinstance(width, int) else None,
                    height=int(height) if isinstance(height, int) else None,
                    byte_size=byte_len,
                    page_or_slide=page_num,
                    source_location=f"pdf_page:{page_num}/xobj:{counter}",
                    asset_type="pdf_image_xobject",
                )
                page_asset_ids.append(asset_id)
            elif subtype == "/Form":
                _walk_resources(obj.get("/Resources"), depth + 1)

    _walk_resources(page.get("/Resources"))
    return page_asset_ids


def _pdf_filter_to_mime(filter_name: str | None) -> str | None:
    if not filter_name:
        return None
    if "DCTDecode" in filter_name:
        return "image/jpeg"
    if "JPXDecode" in filter_name:
        return "image/jp2"
    if "CCITTFaxDecode" in filter_name:
        return "image/tiff"
    return "application/pdf-image-stream"


def _extract_pdf_structure(
    stream: BinaryIO,
    filename: str,
    *,
    allow_visual_only: bool = False,
) -> ExtractedDocument:
    """Extract PDF text page-by-page with [Page N] markers and image/page classifications."""
    stream.seek(0)
    magic = stream.read(4)
    if magic != b"%PDF":
        raise DocumentParsingError(
            f"File '{filename}' does not appear to be a valid PDF (invalid header)."
        )

    import pypdf

    stream.seek(0)
    try:
        reader = pypdf.PdfReader(stream)
        if len(reader.pages) == 0:
            raise DocumentParsingError(f"PDF file '{filename}' has no pages.")

        registry = _AssetRegistry()
        units: list[DocumentUnitInfo] = []
        page_blocks: list[str] = []
        scanned_pages = 0
        mixed_pages = 0

        for page_num, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            has_text = bool(text)
            image_ids = _inspect_pdf_page_images(page, page_num, registry)
            has_images = len(image_ids) > 0

            if has_text and has_images:
                classification: Literal["text_only", "image_only_scanned", "mixed_text_and_image", "blank"] = "mixed_text_and_image"
                mixed_pages += 1
            elif has_text:
                classification = "text_only"
            elif has_images:
                classification = "image_only_scanned"
                scanned_pages += 1
            else:
                classification = "blank"

            unit_limitations: list[str] = []
            if classification == "image_only_scanned":
                unit_limitations.append("Page contains image content with no extractable text (OCR/vision required).")
            elif classification == "mixed_text_and_image":
                unit_limitations.append("Page contains embedded images alongside text (vision may capture additional content).")

            units.append(
                DocumentUnitInfo(
                    unit_type="pdf_page",
                    index=page_num,
                    classification=classification,
                    has_text=has_text,
                    has_images=has_images,
                    image_asset_ids=image_ids,
                    limitations=unit_limitations,
                )
            )

            if has_text:
                page_blocks.append(f"[Page {page_num}]\n{text}")

        raw_text = "\n\n".join(page_blocks).strip()
        has_visual_content = len(registry.assets) > 0
        is_scanned_only = (not raw_text) and scanned_pages > 0
        requires_vision = scanned_pages > 0 or mixed_pages > 0

        limitations: list[str] = []
        if scanned_pages > 0:
            limitations.append(
                f"{scanned_pages} PDF page(s) contain images without extractable text."
            )
        if mixed_pages > 0:
            limitations.append(
                f"{mixed_pages} PDF page(s) mix extractable text with embedded images."
            )

        if not raw_text:
            if allow_visual_only and is_scanned_only:
                return ExtractedDocument(
                    filename=filename,
                    file_format="pdf",
                    text="",
                    unit_count=len(units),
                    units=units,
                    image_assets=registry.assets,
                    image_occurrences=registry.occurrences,
                    has_visual_content=has_visual_content,
                    requires_vision_processing=True,
                    is_scanned_only=True,
                    limitations=limitations,
                )
            if is_scanned_only:
                raise DocumentParsingError(
                    f"PDF file '{filename}' contains scanned or image-only pages without extractable text."
                )
            raise DocumentParsingError(
                f"PDF file '{filename}' contains no readable or extractable text."
            )

        sanitized = _sanitize_or_raise(raw_text)
        return ExtractedDocument(
            filename=filename,
            file_format="pdf",
            text=sanitized,
            unit_count=len(units),
            units=units,
            image_assets=registry.assets,
            image_occurrences=registry.occurrences,
            has_visual_content=has_visual_content,
            requires_vision_processing=requires_vision,
            is_scanned_only=False,
            limitations=limitations,
        )
    except DocumentParsingError:
        raise
    except Exception as exc:
        raise DocumentParsingError(
            f"Failed to parse PDF file '{filename}': {type(exc).__name__}"
        ) from exc


# ---------------------------------------------------------------------------
# DOCX Reading-Order, Nested Tables & Image Relationship Extraction
# ---------------------------------------------------------------------------


_BLIP_TAG = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
_IMAGEDATA_TAG = "{urn:schemas-microsoft-com:vml}imagedata"
_REL_EMBED_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
_REL_ID_ATTR = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _collect_docx_paragraph_images(
    paragraph: Any,
    part: Any,
    location: str,
    media_inventory: dict[str, dict[str, Any]],
    registry: _AssetRegistry,
    unit_image_ids: list[str],
    limitations: list[str],
) -> None:
    """Inspect DrawingML/VML image relationships in a DOCX paragraph without decoding pixels."""
    if part is None or not hasattr(part, "rels"):
        return

    rids: list[str] = []
    for node in paragraph._element.iter():
        if node.tag == _BLIP_TAG:
            rid = node.get(_REL_EMBED_ATTR)
            if rid:
                rids.append(rid)
        elif node.tag == _IMAGEDATA_TAG:
            rid = node.get(_REL_ID_ATTR)
            if rid:
                rids.append(rid)

    for rid in rids:
        rel = part.rels.get(rid)
        if rel is None:
            continue
        if getattr(rel, "is_external", False):
            limitations.append(f"Skipped external image link at {location}.")
            continue

        target_part = getattr(rel, "target_part", None)
        partname = str(getattr(target_part, "partname", "")).lstrip("/")
        norm_member = posixpath.normpath(partname) if partname else None
        meta = media_inventory.get(norm_member) if norm_member else None

        if meta is not None:
            asset_id = registry.register_bytes(
                digest=meta["sha256"],
                archive_member=norm_member,
                mime_type=meta.get("mime_type"),
                width=meta.get("width"),
                height=meta.get("height"),
                byte_size=meta.get("byte_size"),
                page_or_slide=None,
                source_location=location,
                extraction_note=meta.get("extraction_note"),
            )
            unit_image_ids.append(asset_id)
        else:
            blob = getattr(target_part, "blob", None)
            if isinstance(blob, (bytes, bytearray)):
                asset_id = registry.register_bytes(
                    blob=bytes(blob),
                    archive_member=norm_member,
                    mime_type=getattr(target_part, "content_type", None),
                    page_or_slide=None,
                    source_location=location,
                )
                unit_image_ids.append(asset_id)


def _extract_docx_container(
    container: Any,
    part: Any,
    loc_prefix: str,
    media_inventory: dict[str, dict[str, Any]],
    registry: _AssetRegistry,
    unit_image_ids: list[str],
    limitations: list[str],
    *,
    depth: int = 0,
    max_depth: int = 5,
) -> list[str]:
    """
    Recursively extract paragraphs and tables in exact XML document order
    using python-docx `iter_inner_content()`.
    """
    from docx.text.paragraph import Paragraph

    if depth > max_depth:
        limitations.append(f"DOCX nested table depth exceeded limit ({max_depth}) at {loc_prefix}.")
        return []

    blocks: list[str] = []
    block_idx = 0

    for item in container.iter_inner_content():
        block_idx += 1
        if isinstance(item, Paragraph):
            loc = f"{loc_prefix}:p{block_idx}"
            _collect_docx_paragraph_images(
                item,
                part,
                loc,
                media_inventory,
                registry,
                unit_image_ids,
                limitations,
            )
            cleaned = item.text.strip()
            if cleaned:
                blocks.append(cleaned)
        else:
            # Table block
            tbl_loc = f"{loc_prefix}:tbl{block_idx}"
            for r_idx, row in enumerate(item.rows, start=1):
                seen_tc: set[int] = set()
                cell_texts: list[str] = []
                for c_idx, cell in enumerate(row.cells, start=1):
                    tc_id = id(cell._tc)
                    if tc_id in seen_tc:
                        continue
                    seen_tc.add(tc_id)
                    nested_blocks = _extract_docx_container(
                        cell,
                        part,
                        f"{tbl_loc}/r{r_idx}c{c_idx}",
                        media_inventory,
                        registry,
                        unit_image_ids,
                        limitations,
                        depth=depth + 1,
                        max_depth=max_depth,
                    )
                    if nested_blocks:
                        cell_texts.append(" ".join(nested_blocks))
                if cell_texts:
                    blocks.append(" | ".join(cell_texts))

    return blocks


def _extract_docx_structure(
    stream: BinaryIO,
    filename: str,
    *,
    allow_visual_only: bool = False,
) -> ExtractedDocument:
    """Extract DOCX text in document order with ZIP bomb protection and image inventory."""
    audit, media_inventory = _validate_zip_archive(
        stream, filename, required_entry="word/document.xml"
    )

    import docx

    stream.seek(0)
    try:
        doc = docx.Document(stream)
        registry = _AssetRegistry()
        unit_image_ids: list[str] = []
        limitations: list[str] = []

        blocks = _extract_docx_container(
            doc,
            doc.part,
            "docx_body",
            media_inventory,
            registry,
            unit_image_ids,
            limitations,
        )

        raw_text = "\n\n".join(blocks).strip()
        if not raw_text:
            if allow_visual_only and registry.assets:
                unit = DocumentUnitInfo(
                    unit_type="docx_body",
                    index=1,
                    classification="image_only_scanned",
                    has_text=False,
                    has_images=True,
                    image_asset_ids=list(dict.fromkeys(unit_image_ids)),
                    limitations=list(limitations),
                )
                return ExtractedDocument(
                    filename=filename,
                    file_format="docx",
                    text="",
                    unit_count=1,
                    units=[unit],
                    image_assets=registry.assets,
                    image_occurrences=registry.occurrences,
                    has_visual_content=True,
                    requires_vision_processing=True,
                    is_scanned_only=True,
                    limitations=limitations,
                    archive_audit=audit,
                )
            if registry.assets:
                raise DocumentParsingError(
                    f"DOCX file '{filename}' contains embedded images but no extractable text."
                )
            raise DocumentParsingError(f"DOCX file '{filename}' contains no readable text.")

        sanitized = _sanitize_or_raise(raw_text)
        has_images = len(registry.assets) > 0
        classification: Literal["text_only", "image_only_scanned", "mixed_text_and_image", "blank"] = (
            "mixed_text_and_image" if has_images else "text_only"
        )
        unit = DocumentUnitInfo(
            unit_type="docx_body",
            index=1,
            classification=classification,
            has_text=True,
            has_images=has_images,
            image_asset_ids=list(dict.fromkeys(unit_image_ids)),
            limitations=list(limitations),
        )
        return ExtractedDocument(
            filename=filename,
            file_format="docx",
            text=sanitized,
            unit_count=1,
            units=[unit],
            image_assets=registry.assets,
            image_occurrences=registry.occurrences,
            has_visual_content=has_images,
            requires_vision_processing=has_images,
            is_scanned_only=False,
            limitations=limitations,
            archive_audit=audit,
        )
    except DocumentParsingError:
        raise
    except Exception as exc:
        raise DocumentParsingError(
            f"Failed to extract text from DOCX file '{filename}': {type(exc).__name__}"
        ) from exc


# ---------------------------------------------------------------------------
# PPTX Recursive GroupShape, Chart XML, Notes & Image Extraction
# ---------------------------------------------------------------------------


def _format_scalar_value(val: Any) -> str:
    if val is None:
        return "null"
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val)


def _extract_chart_summary(
    shape: Any, slide_num: int, source_location: str
) -> tuple[ChartSummary, str]:
    """
    Safely extract native PowerPoint chart title, type, categories/x-values, and series.
    Handles unsupported plot/series types (e.g. area3D, surface, stock) or missing caches cleanly.
    """
    chart = shape.chart
    title: str | None = None
    try:
        if chart.has_title:
            title_text = chart.chart_title.text_frame.text.strip()
            if title_text:
                title = title_text
    except Exception:
        title = None

    chart_type_label: str | None = None
    try:
        chart_type_label = str(chart.chart_type)
    except (ValueError, NotImplementedError, Exception):
        chart_type_label = None

    categories: list[str] = []
    series_list: list[dict[str, Any]] = []
    limitation_notes: list[str] = []

    try:
        plots = list(chart.plots)
    except (ValueError, NotImplementedError, Exception) as exc:
        limitation_notes.append(f"Unsupported plot XML structure ({type(exc).__name__}).")
        plots = []

    for plot in plots:
        if not categories:
            try:
                cats = plot.categories
                if cats is not None and len(cats) > 0:
                    try:
                        if getattr(cats, "depth", 1) > 1:
                            categories = [" / ".join(str(part) for part in tup) for tup in cats.flattened_labels]
                        else:
                            categories = [str(c) for c in cats]
                    except Exception:
                        categories = [str(c) for c in cats]
            except Exception:
                pass

        try:
            plot_series = list(plot.series)
        except (ValueError, NotImplementedError, Exception) as exc:
            limitation_notes.append(f"Unsupported series XML ({type(exc).__name__}).")
            plot_series = []

        for ser in plot_series:
            ser_name = (getattr(ser, "name", "") or "").strip() or f"Series {len(series_list) + 1}"
            values: list[str] = []
            x_values: list[str] = []

            try:
                raw_vals = getattr(ser, "values", ())
                values = [_format_scalar_value(v) for v in raw_vals]
            except Exception:
                values = []

            # For XY Scatter / Bubble plots, also check XML c:xVal points
            ser_elm = getattr(ser, "_element", None)
            if ser_elm is not None:
                try:
                    x_nodes = ser_elm.xpath("./c:xVal//c:pt/c:v/text()")
                    if x_nodes:
                        x_values = [str(v).strip() for v in x_nodes]
                except Exception:
                    pass

            entry: dict[str, Any] = {"name": ser_name}
            if x_values:
                entry["x_values"] = x_values
            if values:
                entry["values"] = values
            if not values and not x_values:
                limitation_notes.append(f"Series '{ser_name}' has no cached data points.")
            series_list.append(entry)

    # XML fallback if PlotFactory/SeriesFactory failed on a partially supported chart tag
    if not series_list:
        chart_space = getattr(chart, "_chartSpace", None)
        if chart_space is not None:
            try:
                ser_nodes = chart_space.xpath(".//c:ser")
                for idx, ser_elm in enumerate(ser_nodes, start=1):
                    tx_vals = ser_elm.xpath("./c:tx//c:pt/c:v/text()")
                    ser_name = tx_vals[0].strip() if tx_vals else f"Series {idx}"
                    cat_vals = [str(v).strip() for v in ser_elm.xpath("./c:cat//c:pt/c:v/text()")]
                    num_vals = [str(v).strip() for v in ser_elm.xpath("./c:val//c:pt/c:v/text()")]
                    if cat_vals and not categories:
                        categories = cat_vals
                    if num_vals or cat_vals:
                        series_list.append({"name": ser_name, "values": num_vals})
            except Exception:
                pass

    is_complete = bool(series_list) and not limitation_notes
    summary = ChartSummary(
        slide_number=slide_num,
        source_location=source_location,
        title=title,
        chart_type=chart_type_label,
        categories=categories,
        series=series_list,
        is_complete=is_complete,
        limitation="; ".join(limitation_notes) if limitation_notes else None,
    )

    # Render concise deterministic text block for the generation prompt
    header = f"[Chart: {title or 'Untitled'}]"
    detail_lines: list[str] = [header]
    if categories:
        detail_lines.append(f"Categories: {', '.join(categories)}")
    for entry in series_list:
        vals = entry.get("values") or []
        x_vals = entry.get("x_values") or []
        if x_vals and vals and len(x_vals) == len(vals):
            pairs = ", ".join(f"({x}, {y})" for x, y in zip(x_vals, vals))
            detail_lines.append(f"{entry['name']}: {pairs}")
        elif vals:
            detail_lines.append(f"{entry['name']}: {', '.join(vals)}")
        else:
            detail_lines.append(f"{entry['name']}: [no cached values]")
    if len(detail_lines) == 1:
        detail_lines.append("Chart data unavailable in XML; requires visual inspection.")

    return summary, "\n".join(detail_lines)


def _extract_pptx_shape(
    shape: Any,
    slide_num: int,
    loc_prefix: str,
    shape_texts: list[str],
    slide_image_ids: list[str],
    slide_charts: list[ChartSummary],
    slide_limitations: list[str],
    media_inventory: dict[str, dict[str, Any]],
    registry: _AssetRegistry,
    *,
    depth: int = 0,
    max_depth: int = 10,
) -> bool:
    """
    Recursively extract text, tables, native charts, and image metadata from PPTX shapes.
    Returns `True` if any visual content (picture or incomplete/ChartEx chart) was seen.
    """
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    saw_vision_candidate = False
    if depth > max_depth:
        slide_limitations.append(f"GroupShape nesting exceeded max depth ({max_depth}) at {loc_prefix}.")
        return False

    shape_type = getattr(shape, "shape_type", None)
    if shape_type == MSO_SHAPE_TYPE.GROUP or hasattr(shape, "shapes"):
        try:
            child_shapes = list(shape.shapes)
        except Exception:
            child_shapes = []
        for idx, child in enumerate(child_shapes, start=1):
            if _extract_pptx_shape(
                child,
                slide_num,
                f"{loc_prefix}/group:{idx}",
                shape_texts,
                slide_image_ids,
                slide_charts,
                slide_limitations,
                media_inventory,
                registry,
                depth=depth + 1,
                max_depth=max_depth,
            ):
                saw_vision_candidate = True
        return saw_vision_candidate

    if getattr(shape, "has_text_frame", False):
        for paragraph in shape.text_frame.paragraphs:
            text = paragraph.text.strip()
            if text:
                shape_texts.append(text)

    if getattr(shape, "has_table", False):
        for row in shape.table.rows:
            row_texts = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if row_texts:
                shape_texts.append(" | ".join(row_texts))

    if getattr(shape, "has_chart", False):
        chart_summary, chart_text = _extract_chart_summary(shape, slide_num, loc_prefix)
        slide_charts.append(chart_summary)
        shape_texts.append(chart_text)
        if not chart_summary.is_complete:
            saw_vision_candidate = True
            registry.register_bytes(
                digest=hashlib.sha256(f"{loc_prefix}_chart_{chart_summary.title}".encode("utf-8")).hexdigest(),
                page_or_slide=slide_num,
                source_location=loc_prefix,
                asset_type="chart_visual",
                extraction_note=chart_summary.limitation or "Incomplete native chart data.",
            )
        if chart_summary.limitation:
            slide_limitations.append(f"{loc_prefix}: {chart_summary.limitation}")

    # Detect ChartEx (modern Office charts not flagged by python-pptx shape.has_chart)
    elm = getattr(shape, "_element", None)
    if elm is not None and not getattr(shape, "has_chart", False):
        try:
            uris = elm.xpath(".//a:graphicData/@uri")
            if any(_CHARTEX_URI_FRAGMENT in str(u).lower() for u in uris):
                saw_vision_candidate = True
                note = "Extended Office ChartEx graphic (requires visual inspection)."
                slide_limitations.append(f"{loc_prefix}: {note}")
                shape_texts.append("[Chart: Extended chart format (requires visual inspection)]")
                chart_summary = ChartSummary(
                    slide_number=slide_num,
                    source_location=loc_prefix,
                    chart_type="ChartEx",
                    is_complete=False,
                    limitation=note,
                )
                slide_charts.append(chart_summary)
                registry.register_bytes(
                    digest=hashlib.sha256(f"{loc_prefix}_chartex".encode("utf-8")).hexdigest(),
                    page_or_slide=slide_num,
                    source_location=loc_prefix,
                    asset_type="chart_visual",
                    extraction_note=note,
                )
        except Exception:
            pass

    # Detect embedded picture shapes (including those nested inside GroupShape)
    if shape_type == MSO_SHAPE_TYPE.PICTURE or hasattr(shape, "image"):
        try:
            image = shape.image
        except (ValueError, Exception):
            image = None
        if image is not None:
            saw_vision_candidate = True
            partname = ""
            try:
                pic = getattr(shape, "_pic", None)
                rid = getattr(pic, "blip_rId", None) if pic is not None else None
                slide_part = getattr(shape, "part", None)
                if rid and slide_part is not None and hasattr(slide_part, "related_part"):
                    rel_part = slide_part.related_part(rid)
                    partname = str(getattr(rel_part, "partname", "")).lstrip("/")
            except Exception:
                partname = ""
            norm_member = posixpath.normpath(partname) if partname else None
            meta = media_inventory.get(norm_member) if norm_member else None
            blob = getattr(image, "blob", b"")
            digest = meta["sha256"] if meta else hashlib.sha256(blob).hexdigest()
            if norm_member is None:
                for m_path, m_meta in media_inventory.items():
                    if m_meta.get("sha256") == digest:
                        norm_member = m_path
                        meta = m_meta
                        break
            width = meta.get("width") if meta else None
            height = meta.get("height") if meta else None
            if width is None or height is None:
                try:
                    width, height = image.size
                except Exception:
                    pass

            asset_id = registry.register_bytes(
                blob=blob,
                digest=digest,
                archive_member=norm_member,
                mime_type=(meta.get("mime_type") if meta else None) or getattr(image, "content_type", None),
                width=width,
                height=height,
                byte_size=(meta.get("byte_size") if meta else None) or len(blob),
                page_or_slide=slide_num,
                source_location=loc_prefix,
                extraction_note=meta.get("extraction_note") if meta else None,
            )
            slide_image_ids.append(asset_id)

    return saw_vision_candidate


def _extract_pptx_structure(
    stream: BinaryIO,
    filename: str,
    *,
    allow_visual_only: bool = False,
) -> ExtractedDocument:
    """Extract PPTX text recursively across shapes/groups, charts, speaker notes & images."""
    audit, media_inventory = _validate_zip_archive(
        stream, filename, required_entry="ppt/presentation.xml"
    )

    import pptx

    stream.seek(0)
    try:
        prs = pptx.Presentation(stream)
        registry = _AssetRegistry()
        slide_blocks: list[str] = []
        units: list[DocumentUnitInfo] = []
        all_charts: list[ChartSummary] = []
        all_limitations: list[str] = []
        requires_vision = False

        for slide_num, slide in enumerate(prs.slides, start=1):
            shape_texts: list[str] = []
            slide_image_ids: list[str] = []
            slide_charts: list[ChartSummary] = []
            slide_limitations: list[str] = []

            for shape_idx, shape in enumerate(slide.shapes, start=1):
                if _extract_pptx_shape(
                    shape,
                    slide_num,
                    f"pptx_slide:{slide_num}/shape:{shape_idx}",
                    shape_texts,
                    slide_image_ids,
                    slide_charts,
                    slide_limitations,
                    media_inventory,
                    registry,
                ):
                    requires_vision = True

            has_notes = False
            if getattr(slide, "has_notes_slide", False):
                try:
                    notes_tf = slide.notes_slide.notes_text_frame
                    notes_text = notes_tf.text.strip() if notes_tf is not None else ""
                    if notes_text:
                        has_notes = True
                        shape_texts.append(f"[Notes]\n{notes_text}")
                except Exception:
                    pass

            has_text = bool(shape_texts)
            has_images = len(slide_image_ids) > 0
            if has_text and has_images:
                classification: Literal["text_only", "image_only_scanned", "mixed_text_and_image", "blank"] = "mixed_text_and_image"
            elif has_text:
                classification = "text_only"
            elif has_images:
                classification = "image_only_scanned"
            else:
                classification = "blank"

            units.append(
                DocumentUnitInfo(
                    unit_type="pptx_slide",
                    index=slide_num,
                    classification=classification,
                    has_text=has_text,
                    has_images=has_images,
                    image_asset_ids=list(dict.fromkeys(slide_image_ids)),
                    chart_count=len(slide_charts),
                    has_speaker_notes=has_notes,
                    limitations=slide_limitations,
                )
            )
            all_charts.extend(slide_charts)
            all_limitations.extend(slide_limitations)

            if shape_texts:
                slide_blocks.append(f"[Slide {slide_num}]\n" + "\n".join(shape_texts))

        raw_text = "\n\n".join(slide_blocks).strip()
        has_visual = bool(registry.assets) or any(not c.is_complete for c in all_charts)
        if not raw_text:
            if allow_visual_only and registry.assets:
                return ExtractedDocument(
                    filename=filename,
                    file_format="pptx",
                    text="",
                    unit_count=len(units),
                    units=units,
                    image_assets=registry.assets,
                    image_occurrences=registry.occurrences,
                    charts=all_charts,
                    has_visual_content=has_visual,
                    requires_vision_processing=True,
                    is_scanned_only=True,
                    limitations=all_limitations,
                    archive_audit=audit,
                )
            if registry.assets:
                raise DocumentParsingError(
                    f"PPTX file '{filename}' contains visual/image slides with no extractable text."
                )
            raise DocumentParsingError(f"PPTX file '{filename}' contains no readable text.")

        sanitized = _sanitize_or_raise(raw_text)
        return ExtractedDocument(
            filename=filename,
            file_format="pptx",
            text=sanitized,
            unit_count=len(units),
            units=units,
            image_assets=registry.assets,
            image_occurrences=registry.occurrences,
            charts=all_charts,
            has_visual_content=has_visual,
            requires_vision_processing=requires_vision or has_visual,
            is_scanned_only=False,
            limitations=all_limitations,
            archive_audit=audit,
        )
    except DocumentParsingError:
        raise
    except Exception as exc:
        raise DocumentParsingError(
            f"Failed to extract text from PPTX file '{filename}': {type(exc).__name__}"
        ) from exc


# ---------------------------------------------------------------------------
# Plain Text & Entrypoints
# ---------------------------------------------------------------------------


def _extract_txt(content: bytes, filename: str) -> str:
    """Extract text from raw text bytes, handling common encodings and binary detection."""
    if b"\x00" in content[:1024]:
        raise DocumentParsingError(
            f"File '{filename}' appears to be a binary file, not a valid plain text document."
        )

    for encoding in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            text = content.decode(encoding)
            cleaned = text.strip().lstrip("\ufeff").strip()
            if not cleaned:
                raise DocumentParsingError(
                    f"Text file '{filename}' is empty or contains only whitespace."
                )
            return cleaned
        except UnicodeDecodeError:
            continue

    raise DocumentParsingError(
        f"Unable to decode text file '{filename}'. Please provide UTF-8 encoded text."
    )


def _sanitize_or_raise(raw_text: str) -> str:
    try:
        return sanitize_document_text(raw_text)
    except ValueError as exc:
        raise DocumentParsingError(str(exc)) from exc


def extract_document_structure(
    content: bytes,
    filename: str,
    max_bytes: int | None = None,
    *,
    allow_visual_only: bool = False,
) -> ExtractedDocument:
    """
    Validate upload size/format/security constraints and extract structured text,
    reading order, charts, speaker notes, and deduplicated visual asset metadata.
    """
    if max_bytes is None:
        max_bytes = get_max_upload_size_bytes()

    _validate_file_size(content, max_bytes, filename)

    lower_name = filename.lower()
    stream = io.BytesIO(content)

    if lower_name.endswith(".pdf"):
        return _extract_pdf_structure(stream, filename, allow_visual_only=allow_visual_only)
    if lower_name.endswith(".docx"):
        return _extract_docx_structure(stream, filename, allow_visual_only=allow_visual_only)
    if lower_name.endswith(".pptx"):
        return _extract_pptx_structure(stream, filename, allow_visual_only=allow_visual_only)
    if lower_name.endswith(".txt"):
        raw_text = _extract_txt(content, filename)
        sanitized = _sanitize_or_raise(raw_text)
        unit = DocumentUnitInfo(
            unit_type="txt_body",
            index=1,
            classification="text_only",
            has_text=True,
            has_images=False,
        )
        return ExtractedDocument(
            filename=filename,
            file_format="txt",
            text=sanitized,
            unit_count=1,
            units=[unit],
        )

    raise DocumentParsingError(
        f"Unsupported file format for '{filename}'. Supported formats are: .pdf, .docx, .pptx, .txt"
    )


def extract_text_from_file(
    content: bytes,
    filename: str,
    max_bytes: int | None = None,
) -> str:
    """
    Backward-compatible extraction entrypoint returning clean document text.
    """
    extracted = extract_document_structure(content, filename, max_bytes=max_bytes)
    return extracted.text
