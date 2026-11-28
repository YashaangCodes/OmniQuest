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
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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

    def _evict_record_locked(self, doc_id: str) -> None:
        rec = self._records.pop(doc_id, None)
        if rec is None:
            return
        self._total_bytes = max(0, self._total_bytes - rec.byte_size)
        _safe_unlink(rec.file_path)

    def _cleanup_expired_locked(self, now: float | None = None) -> int:
        current = time.monotonic() if now is None else now
        expired_ids = [
            doc_id
            for doc_id, rec in self._records.items()
            if rec.expires_at <= current
        ]
        for doc_id in expired_ids:
            self._evict_record_locked(doc_id)
        return len(expired_ids)

    def cleanup_expired(self) -> int:
        """Remove all expired document records and unlink their backing files."""
        with self._lock:
            return self._cleanup_expired_locked()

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

        with self._lock:
            now = time.monotonic()
            self._cleanup_expired_locked(now)

            # Evict oldest records until both count and byte budgets allow storage
            while self._records and (
                len(self._records) >= self._max_docs
                or self._total_bytes + byte_size > self._max_total_bytes
            ):
                oldest_id = min(
                    self._records,
                    key=lambda did: self._records[did].created_at,
                )
                self._evict_record_locked(oldest_id)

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
            return document_id, document_token

    def _verify_access_locked(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
    ) -> TempDocumentRecord:
        self._cleanup_expired_locked()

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
        with self._lock:
            record = self._verify_access_locked(
                document_id, document_token, session_id=session_id
            )
            record.bound_session_id = session_id
            return record

    def get_bytes(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
    ) -> bytes:
        """Read stored original document bytes after verifying token & session ownership."""
        with self._lock:
            record = self._verify_access_locked(
                document_id, document_token, session_id=session_id
            )
            root = self._ensure_root_dir()
            resolved = record.file_path.resolve()
            if resolved.parent != root or not resolved.is_file():
                raise DocumentNotFoundError()
            return resolved.read_bytes()

    def get_metadata(
        self,
        document_id: str,
        document_token: str | None,
        session_id: str | None = None,
    ) -> TempDocumentRecord:
        """Return stored record metadata after verifying token & session ownership."""
        with self._lock:
            return self._verify_access_locked(
                document_id, document_token, session_id=session_id
            )

    def delete(self, document_id: str) -> bool:
        """Delete a stored document immediately and unlink its backing file."""
        with self._lock:
            existed = document_id in self._records
            self._evict_record_locked(document_id)
            return existed

    def count(self) -> int:
        with self._lock:
            self._cleanup_expired_locked()
            return len(self._records)

    def total_bytes(self) -> int:
        with self._lock:
            self._cleanup_expired_locked()
            return self._total_bytes

    def clear_all(self) -> None:
        """Remove all records and files (intended for tests and cleanup)."""
        with self._lock:
            for doc_id in list(self._records.keys()):
                self._evict_record_locked(doc_id)

    def shutdown(self) -> None:
        """Clean up temporary directory and all stored documents on process exit."""
        with self._lock:
            for doc_id in list(self._records.keys()):
                self._evict_record_locked(doc_id)
            if self._root_dir is not None and self._explicit_root is None:
                shutil.rmtree(self._root_dir, ignore_errors=True)
                self._root_dir = None


_default_store = TempDocumentStore()


def get_temp_document_store() -> TempDocumentStore:
    """Return the process-wide temporary document store."""
    return _default_store
