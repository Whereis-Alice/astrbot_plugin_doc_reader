"""AstrBot Dashboard Plugin Page Web API 路由。"""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
from typing import Any

from .doc_reader import PLUGIN_NAME
from .doc_reader.ingest import ingest_local_bytes
from .doc_reader.parsers import extract_page_markdown, search_in_document


def _encode_png_data_uri(path: Path) -> str:
    raw = path.read_bytes()
    return "data:image/png;base64," + base64.b64encode(raw).decode("ascii")


def register_web_api(context: Any, plugin: Any) -> bool:
    """向 AstrBot Dashboard 注册 /astrbot_plugin_doc_reader/* 路由。"""
    register = getattr(context, "register_web_api", None)
    if not callable(register):
        return False

    from quart import jsonify, request  # type: ignore

    prefix = f"/{PLUGIN_NAME}"

    async def api_status() -> Any:
        st = plugin.store.stats()
        return jsonify(
            {
                "ok": True,
                "plugin": PLUGIN_NAME,
                "stats": st,
                "config": {
                    "private_auto_ingest": bool(plugin.config.get("private_auto_ingest", True)),
                    "group_require_at_or_reply": bool(plugin.config.get("group_require_at_or_reply", True)),
                    "vision_mode": str(plugin.config.get("vision_mode", "vlm_provider")),
                    "vision_provider_id": str(plugin.config.get("vision_provider_id", "")),
                    "vision_render_dpi": int(plugin.config.get("vision_render_dpi", 160) or 160),
                    "max_file_size_mb": int(plugin.config.get("max_file_size_mb", 40) or 40),
                    "max_cache_size_mb": int(plugin.config.get("max_cache_size_mb", 500) or 500),
                    "cache_ttl_days": int(plugin.config.get("cache_ttl_days", 30) or 30),
                },
            }
        )

    async def api_docs() -> Any:
        session_id = str(request.args.get("session_id", "")).strip() or None
        status = str(request.args.get("status", "")).strip() or None
        docs = plugin.store.list_documents(session_id=session_id, status=status, limit=200)
        return jsonify({"ok": True, "items": [d.to_dict() for d in docs]})

    async def api_doc_detail() -> Any:
        doc_id = str(request.args.get("doc_id", "")).strip()
        rec = plugin.store.get_document(doc_id, touch=False)
        if not rec:
            return jsonify({"ok": False, "error": "文档不存在"}), 404
        return jsonify({"ok": True, "doc": rec.to_dict()})

    async def api_doc_page() -> Any:
        doc_id = str(request.args.get("doc_id", "")).strip()
        page_no = max(1, int(request.args.get("page", "1") or 1))
        rec = plugin.store.get_document(doc_id, touch=True)
        if not rec or rec.status != "ready" or not rec.file_path:
            return jsonify({"ok": False, "error": "文档不存在或不可读取"}), 404
        text_md = plugin.store.get_page_cache(rec.doc_id, page_no, "text_md")
        if text_md is None:
            text_md = await asyncio.to_thread(extract_page_markdown, Path(rec.file_path), rec.kind, page_no)
            plugin.store.set_page_cache(rec.doc_id, page_no, "text_md", text_md)
        vision_md = plugin.store.get_page_cache(rec.doc_id, page_no, "vision_md") or ""
        image_data_uri = ""
        if rec.kind == "pdf":
            try:
                img_path = await plugin.vision.render_page(rec, page_no, dpi=130)
                image_data_uri = await asyncio.to_thread(_encode_png_data_uri, img_path)
            except Exception:
                image_data_uri = ""
        return jsonify(
            {
                "ok": True,
                "doc_id": rec.doc_id,
                "page": page_no,
                "page_count": rec.page_count,
                "text_md": text_md,
                "vision_md": vision_md,
                "image_data_uri": image_data_uri,
            }
        )

    async def api_doc_vision() -> Any:
        body = await request.get_json(silent=True) or {}
        doc_id = str(body.get("doc_id", "")).strip()
        page_no = max(1, int(body.get("page", 1) or 1))
        focus = str(body.get("focus", "")).strip()
        mode = str(body.get("mode", "")).strip() or None
        force = bool(body.get("force", False))
        rec = plugin.store.get_document(doc_id, touch=True)
        if not rec or rec.status != "ready" or rec.kind != "pdf":
            return jsonify({"ok": False, "error": "仅就绪状态的 PDF 支持视觉识别"}), 400
        try:
            res = await plugin.vision.read_page_with_vision(
                rec=rec,
                page_no=page_no,
                user_focus=focus,
                mode_override=mode,
                session_umo=rec.session_id,
                use_cache=not force,
            )
            return jsonify({"ok": True, "result": res})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 500

    async def api_doc_search() -> Any:
        body = await request.get_json(silent=True) or {}
        query = str(body.get("query", "")).strip()
        session_id = str(body.get("session_id", "")).strip() or None
        doc_id = str(body.get("doc_id", "")).strip() or None
        if not query:
            return jsonify({"ok": False, "error": "请输入搜索关键词"}), 400
        if doc_id:
            rec = plugin.store.get_document(doc_id, touch=False)
            targets = [rec] if rec and rec.status == "ready" else []
        else:
            targets = [
                d for d in plugin.store.list_documents(session_id=session_id, status="ready", limit=50) if d.file_path
            ]
        results = []
        for rec in targets:
            hits = await asyncio.to_thread(
                search_in_document, Path(rec.file_path), rec.kind, rec.page_count, query, 6
            )
            if hits:
                results.append({"doc_id": rec.doc_id, "filename": rec.filename, "hits": hits})
        return jsonify({"ok": True, "query": query, "results": results})

    async def api_doc_upload() -> Any:
        body = await request.get_json(silent=True) or {}
        filename = str(body.get("filename", "")).strip()
        session_id = str(body.get("session_id", "")).strip() or "webui:default"
        content_b64 = str(body.get("content_base64", "")).strip()
        if not filename or not content_b64:
            return jsonify({"ok": False, "error": "缺少文件名或文件内容"}), 400
        try:
            raw = base64.b64decode(content_b64)
            rec = await ingest_local_bytes(
                store=plugin.store,
                session_id=session_id,
                filename=filename,
                data=raw,
                source_type="upload",
                sender_name="WebUI",
            )
            return jsonify({"ok": True, "doc": rec.to_dict()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

    async def api_doc_delete() -> Any:
        body = await request.get_json(silent=True) or {}
        doc_id = str(body.get("doc_id", "")).strip()
        if not doc_id:
            return jsonify({"ok": False, "error": "缺少 doc_id"}), 400
        deleted = plugin.store.delete_document(doc_id)
        return jsonify({"ok": deleted})

    async def api_cache_cleanup() -> Any:
        removed = plugin.store.enforce_limits(
            max_cache_mb=int(plugin.config.get("max_cache_size_mb", 500) or 500),
            ttl_days=int(plugin.config.get("cache_ttl_days", 30) or 30),
        )
        return jsonify({"ok": True, "removed": removed, "stats": plugin.store.stats()})

    routes = [
        (f"{prefix}/status", api_status, ["GET"], "文档阅读助手状态与配置"),
        (f"{prefix}/docs", api_docs, ["GET"], "文档书架列表"),
        (f"{prefix}/doc/detail", api_doc_detail, ["GET"], "单份文档详情与目录"),
        (f"{prefix}/doc/page", api_doc_page, ["GET"], "读取指定页文本与渲染预览"),
        (f"{prefix}/doc/vision", api_doc_vision, ["POST"], "触发指定页视觉公式/图表识别"),
        (f"{prefix}/doc/search", api_doc_search, ["POST"], "跨文档全文检索"),
        (f"{prefix}/doc/upload", api_doc_upload, ["POST"], "通过 WebUI 上传文档入库"),
        (f"{prefix}/doc/delete", api_doc_delete, ["POST"], "删除指定文档缓存"),
        (f"{prefix}/cache/cleanup", api_cache_cleanup, ["POST"], "执行缓存容量与 TTL 清理"),
    ]
    for route, handler, methods, desc in routes:
        register(route, handler, methods, desc)
    return True
