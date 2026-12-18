"""文档存储与索引层（SQLite + 本地持久化文件缓存 + LRU 清理）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class DocRecord:
    """单份文档的索引记录。"""

    doc_id: str
    session_id: str
    filename: str
    ext: str
    kind: str  # pdf / docx / xlsx / pptx / text / code
    size_bytes: int
    sha256: str
    file_path: str
    status: str = "ready"  # ready / unavailable / error
    status_detail: str = ""
    page_count: int = 0
    outline: list[dict[str, Any]] = field(default_factory=list)
    page_stats: list[dict[str, Any]] = field(default_factory=list)
    source_type: str = "direct"  # direct / reply / forward / upload
    source_group_id: str = ""
    sender_name: str = ""
    sender_id: str = ""
    created_at: float = 0.0
    last_accessed_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class DocumentStore:
    """线程安全的本地文档仓库，管理文件落盘、SQLite 索引、页面文本缓存与视觉识别缓存。"""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.files_dir = self.data_dir / "files"
        self.renders_dir = self.data_dir / "renders"
        self.db_path = self.data_dir / "doc_index.sqlite3"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.renders_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    ext TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT '',
                    file_path TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready',
                    status_detail TEXT NOT NULL DEFAULT '',
                    page_count INTEGER NOT NULL DEFAULT 0,
                    outline_json TEXT NOT NULL DEFAULT '[]',
                    page_stats_json TEXT NOT NULL DEFAULT '[]',
                    source_type TEXT NOT NULL DEFAULT 'direct',
                    source_group_id TEXT NOT NULL DEFAULT '',
                    sender_name TEXT NOT NULL DEFAULT '',
                    sender_id TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_docs_session ON documents(session_id, last_accessed_at DESC);
                CREATE INDEX IF NOT EXISTS idx_docs_sha ON documents(sha256);

                CREATE TABLE IF NOT EXISTS page_cache (
                    doc_id TEXT NOT NULL,
                    page_no INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (doc_id, page_no, mode)
                );
                """
            )

    @staticmethod
    def compute_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def make_doc_id(session_id: str, filename: str, sha256: str = "") -> str:
        raw = f"{session_id}|{filename}|{sha256 or time.time_ns()}"
        return "doc_" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]

    def save_blob(self, data: bytes, ext: str) -> tuple[str, Path]:
        """按内容 sha256 去重落盘，返回 (sha256, path)。"""
        digest = self.compute_sha256(data)
        safe_ext = ext if ext.startswith(".") else (f".{ext}" if ext else ".bin")
        safe_ext = "".join(ch for ch in safe_ext.lower() if ch.isalnum() or ch == ".")[:16] or ".bin"
        target = self.files_dir / f"{digest}{safe_ext}"
        if not target.exists():
            tmp = self.files_dir / f"{digest}.tmp.{time.time_ns()}"
            tmp.write_bytes(data)
            tmp.replace(target)
        return digest, target

    def upsert_document(self, rec: DocRecord) -> DocRecord:
        now = time.time()
        if not rec.created_at:
            rec.created_at = now
        rec.last_accessed_at = now
        with self._lock, self._connect() as conn:
            # 同一会话下若已有相同 sha256 且状态 ready 的文档，直接复用 doc_id 并更新元信息
            if rec.sha256:
                row = conn.execute(
                    "SELECT doc_id, created_at FROM documents WHERE session_id = ? AND sha256 = ? LIMIT 1",
                    (rec.session_id, rec.sha256),
                ).fetchone()
                if row:
                    rec.doc_id = row["doc_id"]
                    rec.created_at = row["created_at"]
            conn.execute(
                """
                INSERT INTO documents (
                    doc_id, session_id, filename, ext, kind, size_bytes, sha256, file_path,
                    status, status_detail, page_count, outline_json, page_stats_json,
                    source_type, source_group_id, sender_name, sender_id, created_at, last_accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    filename=excluded.filename,
                    ext=excluded.ext,
                    kind=excluded.kind,
                    size_bytes=excluded.size_bytes,
                    sha256=excluded.sha256,
                    file_path=excluded.file_path,
                    status=excluded.status,
                    status_detail=excluded.status_detail,
                    page_count=excluded.page_count,
                    outline_json=excluded.outline_json,
                    page_stats_json=excluded.page_stats_json,
                    source_type=excluded.source_type,
                    source_group_id=excluded.source_group_id,
                    sender_name=excluded.sender_name,
                    sender_id=excluded.sender_id,
                    last_accessed_at=excluded.last_accessed_at
                """,
                (
                    rec.doc_id,
                    rec.session_id,
                    rec.filename,
                    rec.ext,
                    rec.kind,
                    rec.size_bytes,
                    rec.sha256,
                    rec.file_path,
                    rec.status,
                    rec.status_detail,
                    rec.page_count,
                    json.dumps(rec.outline, ensure_ascii=False),
                    json.dumps(rec.page_stats, ensure_ascii=False),
                    rec.source_type,
                    rec.source_group_id,
                    rec.sender_name,
                    rec.sender_id,
                    rec.created_at,
                    rec.last_accessed_at,
                ),
            )
        return rec

    def _row_to_record(self, row: sqlite3.Row) -> DocRecord:
        return DocRecord(
            doc_id=row["doc_id"],
            session_id=row["session_id"],
            filename=row["filename"],
            ext=row["ext"],
            kind=row["kind"],
            size_bytes=row["size_bytes"],
            sha256=row["sha256"],
            file_path=row["file_path"],
            status=row["status"],
            status_detail=row["status_detail"],
            page_count=row["page_count"],
            outline=json.loads(row["outline_json"] or "[]"),
            page_stats=json.loads(row["page_stats_json"] or "[]"),
            source_type=row["source_type"],
            source_group_id=row["source_group_id"],
            sender_name=row["sender_name"],
            sender_id=row["sender_id"],
            created_at=row["created_at"],
            last_accessed_at=row["last_accessed_at"],
        )

    def get_document(self, doc_id: str, touch: bool = True) -> DocRecord | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not row:
                return None
            if touch:
                conn.execute(
                    "UPDATE documents SET last_accessed_at = ? WHERE doc_id = ?",
                    (time.time(), doc_id),
                )
            return self._row_to_record(row)

    def resolve_document(self, doc_ref: str, session_id: str | None = None) -> DocRecord | None:
        """支持按 doc_id、序号（如 1 / #1）或文件名模糊匹配查找文档。"""
        ref = (doc_ref or "").strip()
        if not ref:
            docs = self.list_documents(session_id=session_id, limit=1)
            return docs[0] if docs else None
        # 1. 精确 doc_id
        rec = self.get_document(ref, touch=True)
        if rec:
            return rec
        # 2. 按会话列表序号（1-based）
        docs = self.list_documents(session_id=session_id, limit=100)
        num_str = ref.lstrip("#")
        if num_str.isdigit():
            idx = int(num_str) - 1
            if 0 <= idx < len(docs):
                return self.get_document(docs[idx].doc_id, touch=True)
        # 3. 文件名包含匹配
        lower = ref.lower()
        for item in docs:
            if lower in item.filename.lower():
                return self.get_document(item.doc_id, touch=True)
        return None

    def list_documents(
        self,
        session_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[DocRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM documents {where} ORDER BY last_accessed_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def get_page_cache(self, doc_id: str, page_no: int, mode: str) -> str | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT content FROM page_cache WHERE doc_id = ? AND page_no = ? AND mode = ?",
                (doc_id, page_no, mode),
            ).fetchone()
            return row["content"] if row else None

    def set_page_cache(self, doc_id: str, page_no: int, mode: str, content: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO page_cache (doc_id, page_no, mode, content, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(doc_id, page_no, mode) DO UPDATE SET
                    content=excluded.content,
                    updated_at=excluded.updated_at
                """,
                (doc_id, page_no, mode, content, time.time()),
            )

    def delete_document(self, doc_id: str) -> bool:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT sha256, file_path FROM documents WHERE doc_id = ?", (doc_id,)).fetchone()
            if not row:
                return False
            sha = row["sha256"]
            fpath = row["file_path"]
            conn.execute("DELETE FROM page_cache WHERE doc_id = ?", (doc_id,))
            conn.execute("DELETE FROM documents WHERE doc_id = ?", (doc_id,))
            # 若无其他文档引用同一 sha256，则删除物理文件
            if sha and fpath:
                other = conn.execute(
                    "SELECT 1 FROM documents WHERE sha256 = ? LIMIT 1", (sha,)
                ).fetchone()
                if not other:
                    try:
                        Path(fpath).unlink(missing_ok=True)
                    except OSError:
                        pass
            # 删除关联的渲染图
            for img in self.renders_dir.glob(f"{doc_id}_p*.png"):
                try:
                    img.unlink(missing_ok=True)
                except OSError:
                    pass
            return True

    def clear_session(self, session_id: str) -> int:
        docs = self.list_documents(session_id=session_id, limit=500)
        count = 0
        for d in docs:
            if self.delete_document(d.doc_id):
                count += 1
        return count

    def enforce_limits(self, max_cache_mb: int = 500, ttl_days: int = 30) -> int:
        """按 TTL 与总容量上限（LRU）清理旧文档。"""
        removed = 0
        now = time.time()
        cutoff = now - max(1, ttl_days) * 86400
        with self._lock, self._connect() as conn:
            expired = conn.execute(
                "SELECT doc_id FROM documents WHERE last_accessed_at < ?", (cutoff,)
            ).fetchall()
        for row in expired:
            if self.delete_document(row["doc_id"]):
                removed += 1

        max_bytes = max(10, max_cache_mb) * 1024 * 1024
        while self.total_disk_bytes() > max_bytes:
            with self._lock, self._connect() as conn:
                oldest = conn.execute(
                    "SELECT doc_id FROM documents ORDER BY last_accessed_at ASC LIMIT 1"
                ).fetchone()
            if not oldest:
                break
            if self.delete_document(oldest["doc_id"]):
                removed += 1
            else:
                break
        return removed

    def total_disk_bytes(self) -> int:
        total = 0
        for folder in (self.files_dir, self.renders_dir):
            if folder.exists():
                for p in folder.iterdir():
                    if p.is_file():
                        try:
                            total += p.stat().st_size
                        except OSError:
                            pass
        return total

    def stats(self) -> dict[str, Any]:
        with self._lock, self._connect() as conn:
            total_docs = conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            ready_docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE status = 'ready'"
            ).fetchone()[0]
            unavailable_docs = conn.execute(
                "SELECT COUNT(*) FROM documents WHERE status != 'ready'"
            ).fetchone()[0]
            sessions = conn.execute("SELECT COUNT(DISTINCT session_id) FROM documents").fetchone()[0]
            cached_pages = conn.execute("SELECT COUNT(*) FROM page_cache").fetchone()[0]
        return {
            "total_docs": total_docs,
            "ready_docs": ready_docs,
            "unavailable_docs": unavailable_docs,
            "sessions": sessions,
            "cached_pages": cached_pages,
            "disk_bytes": self.total_disk_bytes(),
        }
