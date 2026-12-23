"""AstrBot v4.5.7+ Dataclass FunctionTool 工具集：供 Agent 按需浏览、检索、阅读与视觉解析文档。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from pydantic import Field
from pydantic.dataclasses import dataclass

from astrbot.api import FunctionTool

from .parsers import extract_page_markdown, search_in_document
from .store import DocRecord, DocumentStore
from .vision import VisionService


def _session_id_from_context(context: Any) -> str | None:
    inner = getattr(context, "context", None)
    event = getattr(inner, "event", None) if inner is not None else None
    if event is None:
        event = getattr(context, "event", None)
    if event is not None:
        umo = getattr(event, "unified_msg_origin", None)
        if umo:
            return str(umo)
    return None


def _format_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / 1024 / 1024:.2f} MB"


def build_bookshelf_summary(docs: list[DocRecord]) -> str:
    """生成轻量级文档书架清单，供 LLM 上下文注入或 doc_list 返回。"""
    if not docs:
        return "当前会话暂无已收录的文档。"
    lines = ["当前会话已收录文档书架（按最近使用排序）："]
    for idx, d in enumerate(docs, 1):
        status_tag = "就绪" if d.status == "ready" else f"不可下载: {d.status_detail}"
        unit = "页" if d.kind == "pdf" else ("工作表" if d.kind == "xlsx" else ("张" if d.kind == "pptx" else "节"))
        vision_pages = [s["page"] for s in d.page_stats if s.get("needs_vision")]
        v_hint = f" | 建议视觉识别页: {vision_pages[:6]}" if vision_pages else ""
        lines.append(
            f"{idx}. [{d.doc_id}] 《{d.filename}》 ({d.kind.upper()}, {d.page_count}{unit}, {_format_size(d.size_bytes)}, 来源:{d.source_type}, 状态:{status_tag}{v_hint})"
        )
    return "\n".join(lines)


@dataclass
class DocListTool(FunctionTool):
    name: str = "doc_list"
    description: str = "列出当前会话已收录的所有文档（PDF/Word/Excel/PPT/文本/代码），包含 doc_id、文件名、页数、状态与视觉识别建议。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "最多返回的文档数量，默认 30。",
                }
            },
        }
    )
    store: Any = Field(default=None, repr=False, exclude=True)

    async def call(self, context: Any, limit: int = 30) -> str:
        sid = _session_id_from_context(context)
        docs = self.store.list_documents(session_id=sid, limit=max(1, min(int(limit or 30), 100)))
        return build_bookshelf_summary(docs)


@dataclass
class DocOutlineTool(FunctionTool):
    name: str = "doc_outline"
    description: str = "查看指定文档的目录大纲（TOC）、总页数以及哪些页包含大量图片/公式建议使用视觉阅读。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "doc_ref": {
                    "type": "string",
                    "description": "文档标识：支持 doc_id、书架序号（如 '1'）或文件名关键词；留空则默认最近一份文档。",
                }
            },
        }
    )
    store: Any = Field(default=None, repr=False, exclude=True)

    async def call(self, context: Any, doc_ref: str = "") -> str:
        sid = _session_id_from_context(context)
        rec = self.store.resolve_document(doc_ref, session_id=sid)
        if not rec:
            return f"未找到匹配的文档：{doc_ref or '(最近文档)'}。请先调用 doc_list 查看可用文档。"
        if rec.status != "ready":
            return f"文档《{rec.filename}》当前不可读取：{rec.status_detail}"
        lines = [
            f"文档：《{rec.filename}》 [{rec.doc_id}]",
            f"类型：{rec.kind.upper()} | 总页/节数：{rec.page_count} | 大小：{_format_size(rec.size_bytes)}",
        ]
        if rec.outline:
            lines.append("\n目录大纲：")
            for item in rec.outline[:80]:
                indent = "  " * max(0, int(item.get("level", 1)) - 1)
                lines.append(f"{indent}- {item.get('title', '')} (第 {item.get('page', 1)} 页)")
        else:
            lines.append("\n（该文档无内置书签目录，可直接用 doc_read 按页读取或 doc_search 检索关键词）")
        vision_pages = [s["page"] for s in rec.page_stats if s.get("needs_vision")]
        if vision_pages:
            lines.append(f"\n检测到疑似扫描/多图/公式密集页：{vision_pages[:20]}，建议使用 doc_vision_read 查看。")
        return "\n".join(lines)


@dataclass
class DocReadTool(FunctionTool):
    name: str = "doc_read"
    description: str = "按页码或分节区间读取指定文档的结构化 Markdown 正文。适合精读某几页或某个章节。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "doc_ref": {
                    "type": "string",
                    "description": "文档标识（doc_id、序号或文件名关键词），留空默认最近文档。",
                },
                "start_page": {
                    "type": "integer",
                    "description": "起始页码（从 1 开始），默认 1。",
                },
                "end_page": {
                    "type": "integer",
                    "description": "结束页码（含，默认与 start_page 相同，单次最多读取 8 页）。",
                },
            },
        }
    )
    store: Any = Field(default=None, repr=False, exclude=True)
    max_chars: int = Field(default=12000, repr=False, exclude=True)

    async def call(
        self,
        context: Any,
        doc_ref: str = "",
        start_page: int = 1,
        end_page: int | None = None,
    ) -> str:
        sid = _session_id_from_context(context)
        rec = self.store.resolve_document(doc_ref, session_id=sid)
        if not rec:
            return f"未找到匹配的文档：{doc_ref or '(最近文档)'}。"
        if rec.status != "ready" or not rec.file_path:
            return f"文档《{rec.filename}》不可读取：{rec.status_detail}"

        total = max(1, rec.page_count)
        sp = max(1, min(int(start_page or 1), total))
        ep = sp if end_page is None else max(sp, min(int(end_page), total))
        if ep - sp >= 8:
            ep = sp + 7

        chunks: list[str] = [f"《{rec.filename}》 [{rec.doc_id}] 第 {sp}-{ep} / {total} 页："]
        used_chars = len(chunks[0])
        truncated = False
        stats_map = {int(s["page"]): s for s in rec.page_stats if "page" in s}

        for p in range(sp, ep + 1):
            cached = self.store.get_page_cache(rec.doc_id, p, "text_md")
            if cached is None:
                cached = await asyncio.to_thread(extract_page_markdown, Path(rec.file_path), rec.kind, p)
                self.store.set_page_cache(rec.doc_id, p, "text_md", cached)
            header = f"\n--- 第 {p} 页 ---"
            if stats_map.get(p, {}).get("needs_vision"):
                header += " [提示：本页含较多图片/疑似扫描或公式，如文本不完整请调用 doc_vision_read]"
            body = cached or "（本页无纯文本，可能是图片/扫描页，请调用 doc_vision_read 查看）"
            piece = f"{header}\n{body}"
            if used_chars + len(piece) > self.max_chars:
                remain = max(200, self.max_chars - used_chars)
                chunks.append(piece[:remain] + "\n...[内容过长已截断，请缩小页码范围继续读取]")
                truncated = True
                break
            chunks.append(piece)
            used_chars += len(piece)

        if not truncated and ep < total:
            chunks.append(f"\n（还有后续页面：第 {ep + 1}-{total} 页，可继续调用 doc_read）")
        return "\n".join(chunks)


@dataclass
class DocSearchTool(FunctionTool):
    name: str = "doc_search"
    description: str = "在单份文档或当前会话的全部文档中跨文档检索关键词，返回命中文件名、页码与上下文片段。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要检索的关键词或短语。",
                },
                "doc_ref": {
                    "type": "string",
                    "description": "可选：限定在某份文档内检索；留空则跨当前会话所有就绪文档联合检索。",
                },
            },
            "required": ["query"],
        }
    )
    store: Any = Field(default=None, repr=False, exclude=True)

    async def call(self, context: Any, query: str, doc_ref: str = "") -> str:
        sid = _session_id_from_context(context)
        q = (query or "").strip()
        if not q:
            return "请提供要检索的关键词 query。"

        if doc_ref.strip():
            rec = self.store.resolve_document(doc_ref, session_id=sid)
            targets = [rec] if rec and rec.status == "ready" else []
        else:
            targets = [d for d in self.store.list_documents(session_id=sid, status="ready", limit=30) if d.file_path]

        if not targets:
            return "当前会话没有可供检索的就绪文档。"

        lines = [f"关键词「{q}」的跨文档检索结果："]
        total_hits = 0
        for rec in targets:
            hits = await asyncio.to_thread(
                search_in_document, Path(rec.file_path), rec.kind, rec.page_count, q, 5
            )
            if hits:
                lines.append(f"\n《{rec.filename}》 [{rec.doc_id}]：")
                for h in hits:
                    lines.append(f"  - 第 {h['page']} 页：{h['snippet']}")
                    total_hits += 1

        if total_hits == 0:
            return f"在 {len(targets)} 份文档中未检索到「{q}」。如果是图片/扫描件或复杂公式，可先用 doc_outline 定位章节再用 doc_vision_read 识图。"
        return "\n".join(lines)


@dataclass
class DocVisionReadTool(FunctionTool):
    name: str = "doc_vision_read"
    description: str = "对 PDF 指定页进行高清渲染与视觉识别（默认调用视觉模型转为带 LaTeX 公式的 Markdown，也支持原生多模态模式），专门解决数学公式、光路图、图表与扫描件问题。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "doc_ref": {
                    "type": "string",
                    "description": "PDF 文档标识（doc_id、序号或文件名关键词），留空默认最近文档。",
                },
                "page": {
                    "type": "integer",
                    "description": "要视觉识别的页码（从 1 开始）。",
                },
                "focus": {
                    "type": "string",
                    "description": "可选：希望视觉模型重点关注的问题、公式或图表区域。",
                },
                "mode": {
                    "type": "string",
                    "enum": ["vlm_provider", "native_multimodal"],
                    "description": "可选：临时覆盖视觉模式（默认按插件配置）。",
                },
            },
            "required": ["page"],
        }
    )
    store: Any = Field(default=None, repr=False, exclude=True)
    vision: Any = Field(default=None, repr=False, exclude=True)

    async def call(
        self,
        context: Any,
        page: int,
        doc_ref: str = "",
        focus: str = "",
        mode: str = "",
    ) -> str:
        sid = _session_id_from_context(context)
        rec = self.store.resolve_document(doc_ref, session_id=sid)
        if not rec:
            return f"未找到匹配的文档：{doc_ref or '(最近文档)'}。"
        if rec.status != "ready" or rec.kind != "pdf":
            return f"文档《{rec.filename}》不支持视觉识别（仅就绪状态的 PDF 支持页面视觉解析）。"

        try:
            res = await self.vision.read_page_with_vision(
                rec=rec,
                page_no=int(page),
                user_focus=focus,
                mode_override=mode or None,
                session_umo=sid,
            )
        except Exception as exc:
            return f"视觉识别《{rec.filename}》第 {page} 页失败：{exc}"

        if res["mode"] == "native_multimodal":
            return res["note"]

        cache_tag = "（命中缓存）" if res.get("cached") else ""
        return (
            f"《{rec.filename}》第 {page} 页视觉解析结果{cache_tag}：\n\n"
            f"{res.get('markdown') or '（视觉模型未返回内容）'}"
        )


def create_doc_tools(store: DocumentStore, vision: VisionService, max_chars: int = 12000) -> list[FunctionTool]:
    return [
        DocListTool(store=store),
        DocOutlineTool(store=store),
        DocReadTool(store=store, max_chars=max_chars),
        DocSearchTool(store=store),
        DocVisionReadTool(store=store, vision=vision),
    ]
