"""
Short-lived server-side temporary document store for OmniQuest v1.0.

Stores validated uploaded document bytes securely using opaque server-generated
identifiers paired with high-entropy per-upload ownership tokens, explicit TTL
expiration, total storage quotas, and session binding for Phase 5 visual processing.
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import os
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from fastapi import HTTPException

DEFAULT_TEMP_DOC_TTL_SECONDS: int = 1800  # 30 minutes
DEFAULT_TEMP_DOC_MAX_COUNT: int = 50
DEFAULT_TEMP_DOC_MAX_BYTES: int = 200 * 1024 * 1024  # 200 MB


class DocumentNotFoundError(HTTPException):
    """Raised when a document reference does not exist or has expired."""

    def __init__(self, detail: str = "Referenced document was not found or has expired."):
        super().__init__(status_code=404, detail=detail)


class DocumentAccessError(HTTPException):
    """Raised when a caller fails ownership or session validation for a document."""

    def __init__(self, detail: str = "Access denied for the referenced document."):
        super().__init__(status_code=403, detail=detail)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _safe_unlink(path: Path) -> None:
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass


VisionCacheStatus = Literal[
    "not_processed",
    "processing",
    "completed",
    "partially_completed",
    "failed",
]


@dataclass
class TempDocumentRecord:
    """In-memory descriptor for a stored temporary document upload."""

    document_id: str
    token_hash: str
    file_path: Path
    file_format: str
    byte_size: int
    created_at: float
    expires_at: float
    bound_session_id: str | None = None
    extracted_doc: Any | None = None
    vision_status: VisionCacheStatus = "not_processed"
    vision_result: Any | None = None
    unified_context: Any | None = None
    vision_error: str | None = None
    vision_started_at: float | None = None
    vision_completed_at: float | None = None
    evicted: bool = False
    processing_cond: threading.Condition = field(
        default_factory=threading.Condition, repr=False, compare=False
    )


class TempDocumentStore:
    """
    Thread-safe, bounded short-lived temporary file store for uploaded documents.

    - Uses opaque server-generated filenames (client filenames never touch disk).
    - Requires matching per-upload `document_token` (constant-time SHA-256 check).
    - Supports single-session association checks and automatic TTL/LRU eviction.
    """

    def __init__(
        self,
        root_dir: Path | str | None = None,
        ttl_seconds: float = DEFAULT_TEMP_DOC_TTL_SECONDS,
        max_docs: int = DEFAULT_TEMP_DOC_MAX_COUNT,
        max_total_bytes: int = DEFAULT_TEMP_DOC_MAX_BYTES,
        base_temp_dir: Path | str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._explicit_root = Path(root_dir) if root_dir is not None else None
        self._base_temp_dir = (
            Path(base_temp_dir).resolve()
            if base_temp_dir is not None
            else Path(tempfile.gettempdir()).resolve()
        )
        self._root_dir: Path | None = None
        self._ttl_seconds = float(ttl_seconds)
        self._max_docs = max_docs
        self._max_total_bytes = max_total_bytes
        self._records: dict[str, TempDocumentRecord] = {}
        self._total_bytes = 0
        self._atexit_registered = False

        if self._explicit_root is None:
            self.cleanup_stale_directories()

    @staticmethod
    def _is_directory_stale(directory: Path, *, now: float, stale_after: float) -> bool:
        """Return True iff `directory` and all non-symlink descendants are older than `stale_after`."""
        try:
            dir_stat = os.lstat(directory)
        except OSError:
            return False

        if (now - dir_stat.st_mtime) <= stale_after:
            return False

        stack = [directory]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as it:
                    children = list(it)
            except OSError:
                return False

            for child in children:
                try:
                    if child.is_symlink():
                        return False
                    child_stat = os.lstat(child.path)
                    if (now - child_stat.st_mtime) <= stale_after:
                        return False
                    if child.is_dir(follow_symlinks=False):
                        stack.append(Path(child.path))
                except OSError:
                    return False

        return True

    def cleanup_stale_directories(self) -> int:
        """
        Safely remove stale crashed `omniquest_docs_*` directories inside `_base_temp_dir`.
        Never follows symlinks or deletes outside `_base_temp_dir`, and preserves any directory
        with activity within `max(ttl_seconds * 2, 3600)` seconds.
        """
        stale_after = max(self._ttl_seconds * 2.0, 3600.0)
        now = time.time()
        removed = 0

        try:
            base_dir = self._base_temp_dir
            if not base_dir.is_dir():
                return 0
            with os.scandir(base_dir) as entries:
                candidates = list(entries)
        except OSError:
            return 0

        for entry in candidates:
            try:
                if not entry.name.startswith("omniquest_docs_"):
                    continue
                if entry.is_symlink():
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue

                candidate_path = Path(entry.path).resolve()
                if candidate_path.parent != base_dir:
                    continue
                if self._root_dir is not None and candidate_path == self._root_dir:
                    continue

                if self._is_directory_stale(candidate_path, now=now, stale_after=stale_after):
                    shutil.rmtree(candidate_path)
                    removed += 1
            except OSError:
                continue

        return removed

    def _ensure_root_dir(self) -> Path:
        if self._root_dir is None:
            if self._explicit_root is not None:
                self._explicit_root.mkdir(parents=True, exist_ok=True)
                self._root_dir = self._explicit_root.resolve()
            else:
                created = Path(
                    tempfile.mkdtemp(prefix="omniquest_docs_", dir=self._base_temp_dir)
                ).resolve()
                try:
                    os.chmod(created, 0o700)
                except OSError:
                    pass
                self._root_dir = created
                if not self._atexit_registered:
                    atexit.register(self.shutdown)
                    self._atexit_registered = True
        return self._root_dir

    @staticmethod
    def _notify_evicted_records(records: list[TempDocumentRecord]) -> None:
        """Wake waiters on evicted records after releasing `self._lock` to keep locks disjoint."""
        for rec in records:
            with rec.processing_cond:
                rec.processing_cond.notify_all()

    def _evict_record_locked(self, doc_id: str) -> TempDocumentRecord | None:
        rec = self._records.pop(doc_id, None)
        if rec is None:
            return None
        rec.evicted = True
        self._total_bytes = max(0, self._total_bytes - rec.byte_size)
        _safe_unlink(rec.file_path)
        return rec

    def _cleanup_expired_locked(
        self,
        now: float | None = None,
        evicted_out: list[TempDocumentRecord] | None = None,
    ) -> int:
        current = time.monotonic() if now is None else now
        expired_ids = [
            doc_id
            for doc_id, rec in self._records.items()
            if rec.expires_at <= current
        ]
        for doc_id in expired_ids:
            evicted = self._evict_record_locked(doc_id)
            if evicted is not None and evicted_out is not None:
                evicted_out.append(evicted)
        return len(expired_ids)

    def cleanup_expired(self) -> int:
        """Remove all expired document records and unlink their backing files."""
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            count = self._cleanup_expired_locked(evicted_out=evicted)
        self._notify_evicted_records(evicted)
        return count

    def put(
        self,
        content: bytes,
        file_format: str,
        extracted_doc: Any | None = None,
        ttl_seconds: float | None = None,
    ) -> tuple[str, str]:
        """Store validated document bytes and return `(document_id, document_token)`."""
        byte_size = len(content)
        if byte_size > self._max_total_bytes:
            raise ValueError("Document exceeds temporary storage quota.")

        effective_ttl = self._ttl_seconds if ttl_seconds is None else float(ttl_seconds)
        evicted: list[TempDocumentRecord] = []

        with self._lock:
            now = time.monotonic()
            self._cleanup_expired_locked(now, evicted_out=evicted)

            # Evict oldest records until both count and byte budgets allow storage
            while self._records and (
                len(self._records) >= self._max_docs
                or self._total_bytes + byte_size > self._max_total_bytes
            ):
                oldest_id = min(
                    self._records,
                    key=lambda did: self._records[did].created_at,
                )
                evicted_rec = self._evict_record_locked(oldest_id)
                if evicted_rec is not None:
                    evicted.append(evicted_rec)

            root = self._ensure_root_dir()
            document_id = secrets.token_urlsafe(16)
            document_token = secrets.token_urlsafe(32)
            target_path = (root / f"{document_id}.bin").resolve()
            if target_path.parent != root:
                raise ValueError("Resolved storage path escaped temporary root directory.")

            try:
                target_path.write_bytes(content)
            except Exception:
                _safe_unlink(target_path)
                self._notify_evicted_records(evicted)
                raise

            record = TempDocumentRecord(
                document_id=document_id,
                token_hash=_hash_token(document_token),
                file_path=target_path,
                file_format=file_format,
                byte_size=byte_size,
                created_at=now,
                expires_at=now + max(0.0, effective_ttl),
                extracted_doc=extracted_doc,
            )
            self._records[document_id] = record
            self._total_bytes += byte_size
        self._notify_evicted_records(evicted)
        return document_id, document_token

    def _verify_access_locked(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
        evicted_out: list[TempDocumentRecord] | None = None,
    ) -> TempDocumentRecord:
        self._cleanup_expired_locked(evicted_out=evicted_out)

        if not document_id or not isinstance(document_id, str):
            raise DocumentNotFoundError()

        record = self._records.get(document_id)
        if record is None:
            raise DocumentNotFoundError()

        if not document_token or not isinstance(document_token, str):
            raise DocumentAccessError()

        if not hmac.compare_digest(record.token_hash, _hash_token(document_token)):
            raise DocumentAccessError()

        if record.bound_session_id is not None and (
            not session_id or not hmac.compare_digest(record.bound_session_id, session_id)
        ):
            raise DocumentAccessError(
                "Document reference is already associated with a different session."
            )

        return record

    def verify_and_bind_session(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str,
    ) -> TempDocumentRecord:
        """
        Verify ownership token for `document_id` and bind it to `session_id`
        so other sessions cannot reuse the reference.
        """
        evicted: list[TempDocumentRecord] = []
        try:
            with self._lock:
                record = self._verify_access_locked(
                    document_id,
                    document_token,
                    session_id=session_id,
                    evicted_out=evicted,
                )
                record.bound_session_id = session_id
                return record
        finally:
            self._notify_evicted_records(evicted)

    def get_bytes(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
    ) -> bytes:
        """Read stored original document bytes after verifying token & session ownership."""
        evicted: list[TempDocumentRecord] = []
        try:
            with self._lock:
                record = self._verify_access_locked(
                    document_id,
                    document_token,
                    session_id=session_id,
                    evicted_out=evicted,
                )
                root = self._ensure_root_dir()
                resolved = record.file_path.resolve()
                if resolved.parent != root or not resolved.is_file():
                    raise DocumentNotFoundError()
                return resolved.read_bytes()
        finally:
            self._notify_evicted_records(evicted)

    def get_metadata(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
    ) -> TempDocumentRecord:
        """Return stored record metadata after verifying token & session ownership."""
        evicted: list[TempDocumentRecord] = []
        try:
            with self._lock:
                return self._verify_access_locked(
                    document_id,
                    document_token,
                    session_id=session_id,
                    evicted_out=evicted,
                )
        finally:
            self._notify_evicted_records(evicted)

    def get_or_process_unified_context(
        self,
        document_id: str,
        document_token: str | None,
        processor_fn: Callable[[bytes, Any], tuple[Any | None, Any]],
        *,
        session_id: str | None = None,
    ) -> tuple[Any, bool]:
        """
        Return cached or newly computed UnifiedDocumentContext for a document reference.

        Uses per-document coordination (`record.processing_cond`) so the global store
        lock is never held while running Gemini Vision calls, duplicate concurrent calls
        on the same document coalesce onto a single execution, and failures or
        in-flight evictions/expirations clean up and notify waiters deterministically.

        Returns `(unified_context, cache_hit)`.
        """
        evicted_initial: list[TempDocumentRecord] = []
        try:
            with self._lock:
                record = self._verify_access_locked(
                    document_id,
                    document_token,
                    session_id=session_id,
                    evicted_out=evicted_initial,
                )
                cond = record.processing_cond
        finally:
            self._notify_evicted_records(evicted_initial)

        with cond:
            while (
                record.vision_status == "processing"
                and not record.evicted
                and time.monotonic() < record.expires_at
            ):
                wait_seconds = min(1.0, max(0.0, record.expires_at - time.monotonic()))
                if wait_seconds <= 0.0:
                    break
                cond.wait(timeout=wait_seconds)

            if record.evicted or time.monotonic() >= record.expires_at:
                raise DocumentNotFoundError()

            if (
                record.unified_context is not None
                and record.vision_status in ("completed", "partially_completed", "not_processed")
            ):
                return record.unified_context, True

            # Claim single execution slot on this document record
            record.vision_status = "processing"
            record.vision_error = None
            record.vision_started_at = time.monotonic()
            record.vision_completed_at = None

        # Read bytes, run processor_fn without holding locks, then verify record is still active
        evicted_during: list[TempDocumentRecord] = []
        try:
            try:
                with self._lock:
                    active_record = self._verify_access_locked(
                        document_id,
                        document_token,
                        session_id=session_id,
                        evicted_out=evicted_during,
                    )
                    if active_record is not record or record.evicted:
                        raise DocumentNotFoundError()
                    raw_bytes = active_record.file_path.read_bytes()
                    extracted_doc = active_record.extracted_doc
            finally:
                self._notify_evicted_records(evicted_during)

            vision_result, unified_context = processor_fn(raw_bytes, extracted_doc)

            # Re-verify record was neither evicted nor expired while processor_fn executed
            evicted_after: list[TempDocumentRecord] = []
            try:
                with self._lock:
                    current_record = self._verify_access_locked(
                        document_id,
                        document_token,
                        session_id=session_id,
                        evicted_out=evicted_after,
                    )
                    if (
                        current_record is not record
                        or record.evicted
                        or time.monotonic() >= record.expires_at
                    ):
                        raise DocumentNotFoundError()
            finally:
                self._notify_evicted_records(evicted_after)
        except BaseException as exc:
            with cond:
                record.vision_status = "failed"
                record.vision_result = None
                record.unified_context = None
                record.vision_error = type(exc).__name__
                record.vision_completed_at = time.monotonic()
                cond.notify_all()
            raise

        result_status: VisionCacheStatus = getattr(unified_context, "status", None) or (
            getattr(vision_result, "status", None) if vision_result is not None else "not_processed"
        )
        if result_status not in (
            "not_processed",
            "completed",
            "partially_completed",
            "failed",
        ):
            result_status = "completed"

        with cond:
            if record.evicted or time.monotonic() >= record.expires_at:
                record.vision_status = "failed"
                record.vision_result = None
                record.unified_context = None
                record.vision_error = "DocumentNotFoundError"
                record.vision_completed_at = time.monotonic()
                cond.notify_all()
                raise DocumentNotFoundError()
            record.vision_status = result_status
            record.vision_result = vision_result
            record.unified_context = unified_context
            record.vision_error = (
                "VisionExtractionFailed" if result_status == "failed" else None
            )
            record.vision_completed_at = time.monotonic()
            cond.notify_all()

        return unified_context, False

    def delete(self, document_id: str) -> bool:
        """Delete a stored document immediately and unlink its backing file."""
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            existed = document_id in self._records
            rec = self._evict_record_locked(document_id)
            if rec is not None:
                evicted.append(rec)
        self._notify_evicted_records(evicted)
        return existed

    def count(self) -> int:
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            self._cleanup_expired_locked(evicted_out=evicted)
            cnt = len(self._records)
        self._notify_evicted_records(evicted)
        return cnt

    def total_bytes(self) -> int:
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            self._cleanup_expired_locked(evicted_out=evicted)
            total = self._total_bytes
        self._notify_evicted_records(evicted)
        return total

    def clear_all(self) -> None:
        """Remove all records and files (intended for tests and cleanup)."""
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            for doc_id in list(self._records.keys()):
                rec = self._evict_record_locked(doc_id)
                if rec is not None:
                    evicted.append(rec)
        self._notify_evicted_records(evicted)

    def shutdown(self) -> None:
        """Clean up temporary directory and all stored documents on process exit."""
        evicted: list[TempDocumentRecord] = []
        with self._lock:
            for doc_id in list(self._records.keys()):
                rec = self._evict_record_locked(doc_id)
                if rec is not None:
                    evicted.append(rec)
            if self._root_dir is not None and self._explicit_root is None:
                shutil.rmtree(self._root_dir, ignore_errors=True)
                self._root_dir = None
        self._notify_evicted_records(evicted)


_default_store = TempDocumentStore()


def get_temp_document_store() -> TempDocumentStore:
    """Return the process-wide temporary document store."""
    return _default_store
