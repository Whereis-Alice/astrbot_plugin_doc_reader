"""多格式文档解析引擎：PDF (PyMuPDF + pymupdf4llm) / Word / Excel / PPT / 60+ 文本与代码格式。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger("astrbot_plugin_doc_reader.parsers")

TEXT_EXTENSIONS: set[str] = {
    ".txt", ".md", ".markdown", ".rst", ".tex", ".csv", ".tsv", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".xml", ".html", ".htm", ".css", ".scss", ".less",
    ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte",
    ".java", ".kt", ".kts", ".scala", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs",
    ".go", ".rs", ".rb", ".php", ".lua", ".pl", ".r", ".swift", ".dart", ".zig",
    ".sql", ".sh", ".bash", ".zsh", ".fish", ".bat", ".cmd", ".ps1",
    ".ini", ".cfg", ".conf", ".env", ".properties", ".log", ".srt", ".vtt",
    ".dockerfile", ".makefile", ".gitignore", ".editorconfig",
}

OFFICE_EXTENSIONS: dict[str, str] = {
    ".docx": "docx",
    ".xlsx": "xlsx",
    ".xlsm": "xlsx",
    ".pptx": "pptx",
}

SUPPORTED_EXTENSIONS: set[str] = {".pdf"} | set(OFFICE_EXTENSIONS.keys()) | TEXT_EXTENSIONS


def classify_extension(filename: str) -> tuple[str, str]:
    """返回 (ext, kind)。不支持的格式返回 (ext, 'unsupported')。"""
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        return ext, "pdf"
    if ext in OFFICE_EXTENSIONS:
        return ext, OFFICE_EXTENSIONS[ext]
    if ext in TEXT_EXTENSIONS:
        code_exts = {
            ".py", ".js", ".ts", ".tsx", ".jsx", ".java", ".c", ".cpp", ".h", ".hpp",
            ".go", ".rs", ".cs", ".php", ".rb", ".lua", ".sql", ".sh", ".ps1", ".html", ".css",
        }
        return ext, ("code" if ext in code_exts else "text")
    return ext, "unsupported"


def is_supported_document(filename: str) -> bool:
    _, kind = classify_extension(filename)
    return kind != "unsupported"


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk", "utf-16"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    try:
        import chardet  # type: ignore

        detected = chardet.detect(data[:65536])
        enc = detected.get("encoding") or "utf-8"
        return data.decode(enc, errors="replace")
    except Exception:
        return data.decode("utf-8", errors="replace")


def inspect_document(file_path: Path, kind: str) -> dict[str, Any]:
    """快速建立文档元数据索引：页数/分节数、目录大纲、各页视觉提示。"""
    if kind == "pdf":
        return _inspect_pdf(file_path)
    if kind == "docx":
        return _inspect_docx(file_path)
    if kind == "xlsx":
        return _inspect_xlsx(file_path)
    if kind == "pptx":
        return _inspect_pptx(file_path)
    return _inspect_text(file_path)


def _inspect_pdf(file_path: Path) -> dict[str, Any]:
    import fitz  # PyMuPDF

    doc = fitz.open(str(file_path))
    try:
        page_count = len(doc)
        toc_raw = doc.get_toc(simple=True) or []
        outline = [
            {"level": int(lv), "title": str(title).strip(), "page": int(pg)}
            for lv, title, pg in toc_raw[:200]
        ]
        page_stats: list[dict[str, Any]] = []
        for idx in range(page_count):
            page = doc[idx]
            text = page.get_text("text") or ""
            char_count = len(text.strip())
            img_count = len(page.get_images(full=False))
            # 判断是否疑似扫描页 / 纯图页 / 高公式或PPT图页
            needs_vision = (char_count < 80 and img_count > 0) or (img_count >= 3 and char_count < 250)
            page_stats.append(
                {
                    "page": idx + 1,
                    "chars": char_count,
                    "images": img_count,
                    "needs_vision": needs_vision,
                }
            )
        return {"page_count": page_count, "outline": outline, "page_stats": page_stats}
    finally:
        doc.close()


def _inspect_docx(file_path: Path) -> dict[str, Any]:
    from docx import Document

    doc = Document(str(file_path))
    outline: list[dict[str, Any]] = []
    paras = [p for p in doc.paragraphs if p.text.strip()]
    chunk_size = 40
    total_chunks = max(1, (len(paras) + chunk_size - 1) // chunk_size)
    for i, p in enumerate(paras):
        style_name = (p.style.name or "").lower() if p.style else ""
        if style_name.startswith("heading"):
            m = re.search(r"\d+", style_name)
            lv = int(m.group()) if m else 1
            outline.append({"level": lv, "title": p.text.strip()[:120], "page": (i // chunk_size) + 1})
    return {"page_count": total_chunks, "outline": outline[:200], "page_stats": []}


def _inspect_xlsx(file_path: Path) -> dict[str, Any]:
    from openpyxl import load_workbook

    wb = load_workbook(str(file_path), read_only=True, data_only=True)
    try:
        sheets = wb.sheetnames
        outline = [{"level": 1, "title": name, "page": idx + 1} for idx, name in enumerate(sheets)]
        return {"page_count": max(1, len(sheets)), "outline": outline, "page_stats": []}
    finally:
        wb.close()


def _inspect_pptx(file_path: Path) -> dict[str, Any]:
    from pptx import Presentation

    prs = Presentation(str(file_path))
    slides = list(prs.slides)
    outline: list[dict[str, Any]] = []
    for idx, slide in enumerate(slides, 1):
        title = ""
        if slide.shapes.title and slide.shapes.title.text:
            title = slide.shapes.title.text.strip().splitlines()[0][:100]
        outline.append({"level": 1, "title": title or f"第 {idx} 页幻灯片", "page": idx})
    return {"page_count": max(1, len(slides)), "outline": outline, "page_stats": []}


def _inspect_text(file_path: Path) -> dict[str, Any]:
    text = _decode_bytes(file_path.read_bytes())
    lines = text.splitlines()
    lines_per_page = 120
    page_count = max(1, (len(lines) + lines_per_page - 1) // lines_per_page)
    outline: list[dict[str, Any]] = []
    for idx, line in enumerate(lines):
        m = re.match(r"^(#{1,4})\s+(.+)$", line.strip())
        if m:
            outline.append(
                {
                    "level": len(m.group(1)),
                    "title": m.group(2).strip()[:120],
                    "page": (idx // lines_per_page) + 1,
                }
            )
    return {"page_count": page_count, "outline": outline[:200], "page_stats": []}


def extract_page_markdown(file_path: Path, kind: str, page_no: int) -> str:
    """提取指定页（1-based）的 Markdown / 文本内容。"""
    if kind == "pdf":
        return _extract_pdf_page(file_path, page_no)
    if kind == "docx":
        return _extract_docx_chunk(file_path, page_no)
    if kind == "xlsx":
        return _extract_xlsx_sheet(file_path, page_no)
    if kind == "pptx":
        return _extract_pptx_slide(file_path, page_no)
    return _extract_text_page(file_path, page_no)


def _extract_pdf_page(file_path: Path, page_no: int) -> str:
    import fitz

    idx = page_no - 1
    try:
        import pymupdf4llm  # type: ignore

        md = pymupdf4llm.to_markdown(str(file_path), pages=[idx])
        if isinstance(md, str) and md.strip():
            return md.strip()
    except Exception as exc:
        logger.debug("pymupdf4llm fallback to fitz on page %s: %s", page_no, exc)

    doc = fitz.open(str(file_path))
    try:
        if idx < 0 or idx >= len(doc):
            return ""
        return (doc[idx].get_text("text") or "").strip()
    finally:
        doc.close()


def _extract_docx_chunk(file_path: Path, page_no: int) -> str:
    from docx import Document

    doc = Document(str(file_path))
    paras = [p for p in doc.paragraphs if p.text.strip()]
    chunk_size = 40
    start = (page_no - 1) * chunk_size
    chunk = paras[start : start + chunk_size]
    lines: list[str] = []
    for p in chunk:
        style_name = (p.style.name or "").lower() if p.style else ""
        if style_name.startswith("heading"):
            m = re.search(r"\d+", style_name)
            lv = min(6, int(m.group())) if m else 1
            lines.append(f"{'#' * lv} {p.text.strip()}")
        else:
            lines.append(p.text.strip())
    if page_no == 1 and doc.tables:
        lines.append("\n### 文档表格")
        for t_idx, table in enumerate(doc.tables[:10], 1):
            lines.append(f"\n**表格 {t_idx}**")
            for r_idx, row in enumerate(table.rows[:30]):
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                lines.append("| " + " | ".join(cells) + " |")
                if r_idx == 0:
                    lines.append("| " + " | ".join(["---"] * len(cells)) + " |")
    return "\n\n".join(lines).strip()


def _extract_xlsx_sheet(file_path: Path, page_no: int) -> str:
    from openpyxl import load_workbook

    wb = load_workbook(str(file_path), read_only=True, data_only=True)
    try:
        idx = page_no - 1
        if idx < 0 or idx >= len(wb.sheetnames):
            return ""
        ws = wb[wb.sheetnames[idx]]
        lines = [f"### 工作表：{ws.title}"]
        row_count = 0
        for row in ws.iter_rows(values_only=True):
            if not any(v is not None and str(v).strip() != "" for v in row):
                continue
            vals = [("" if v is None else str(v).replace("\n", " ").strip()) for v in row[:20]]
            lines.append("| " + " | ".join(vals) + " |")
            if row_count == 0:
                lines.append("| " + " | ".join(["---"] * len(vals)) + " |")
            row_count += 1
            if row_count >= 120:
                lines.append("\n*（该工作表行数较多，已截断至前 120 行）*")
                break
        return "\n".join(lines).strip()
    finally:
        wb.close()


def _extract_pptx_slide(file_path: Path, page_no: int) -> str:
    from pptx import Presentation

    prs = Presentation(str(file_path))
    slides = list(prs.slides)
    idx = page_no - 1
    if idx < 0 or idx >= len(slides):
        return ""
    slide = slides[idx]
    parts = [f"### 幻灯片第 {page_no} 页"]
    for shape in slide.shapes:
        if getattr(shape, "has_text_frame", False) and shape.text_frame:
            txt = shape.text_frame.text.strip()
            if txt:
                parts.append(txt)
        if getattr(shape, "has_table", False) and shape.table:
            for r_idx, row in enumerate(shape.table.rows):
                cells = [c.text.strip().replace("\n", " ") for c in row.cells]
                parts.append("| " + " | ".join(cells) + " |")
                if r_idx == 0:
                    parts.append("| " + " | ".join(["---"] * len(cells)) + " |")
    if slide.has_notes_slide and slide.notes_slide and slide.notes_slide.notes_text_frame:
        notes = slide.notes_slide.notes_text_frame.text.strip()
        if notes:
            parts.append(f"> 备注：{notes}")
    return "\n\n".join(parts).strip()


def _extract_text_page(file_path: Path, page_no: int) -> str:
    text = _decode_bytes(file_path.read_bytes())
    lines = text.splitlines()
    lines_per_page = 120
    start = (page_no - 1) * lines_per_page
    chunk = lines[start : start + lines_per_page]
    return "\n".join(chunk)


def render_pdf_page_png(file_path: Path, page_no: int, output_path: Path, dpi: int = 160) -> Path:
    """将 PDF 指定页渲染为 PNG 图片（用于视觉识别或 WebUI 预览）。"""
    import fitz

    doc = fitz.open(str(file_path))
    try:
        idx = page_no - 1
        if idx < 0 or idx >= len(doc):
            raise ValueError(f"页码超出范围：请求第 {page_no} 页，总计 {len(doc)} 页")
        page = doc[idx]
        zoom = max(72, min(dpi, 300)) / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        pix.save(str(output_path))
        return output_path
    finally:
        doc.close()


def search_in_document(
    file_path: Path,
    kind: str,
    page_count: int,
    query: str,
    max_hits: int = 8,
) -> list[dict[str, Any]]:
    """在单份文档内检索关键词（大小写不敏感），返回命中页码与上下文片段。"""
    q = (query or "").strip()
    if not q:
        return []
    pattern = re.compile(re.escape(q), re.IGNORECASE)
    hits: list[dict[str, Any]] = []

    if kind == "pdf":
        import fitz

        doc = fitz.open(str(file_path))
        try:
            for idx in range(len(doc)):
                text = doc[idx].get_text("text") or ""
                m = pattern.search(text)
                if m:
                    s = max(0, m.start() - 80)
                    e = min(len(text), m.end() + 140)
                    snippet = re.sub(r"\s+", " ", text[s:e]).strip()
                    hits.append({"page": idx + 1, "snippet": snippet})
                    if len(hits) >= max_hits:
                        break
        finally:
            doc.close()
        return hits

    for p in range(1, max(1, page_count) + 1):
        text = extract_page_markdown(file_path, kind, p)
        m = pattern.search(text)
        if m:
            s = max(0, m.start() - 80)
            e = min(len(text), m.end() + 140)
            snippet = re.sub(r"\s+", " ", text[s:e]).strip()
            hits.append({"page": p, "snippet": snippet})
            if len(hits) >= max_hits:
                break
    return hits
