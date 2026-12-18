"""PDF 视觉看图/公式双模式解析服务：
1. vlm_provider（默认）：渲染指定页为高清 PNG，调用指定视觉模型 Provider 转为带 LaTeX 公式的 Markdown。
2. native_multimodal：渲染指定页为高清 PNG，返回图片路径与元数据供主 LLM 原生多模态查看。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from .parsers import render_pdf_page_png
from .store import DocRecord, DocumentStore

logger = logging.getLogger("astrbot_plugin_doc_reader.vision")


class VisionService:
    """封装 PDF 页面视觉渲染与 VLM 公式/图表解析。"""

    def __init__(self, context: Any, store: DocumentStore, config: dict[str, Any]) -> None:
        self.context = context
        self.store = store
        self.config = config

    def _get_dpi(self) -> int:
        try:
            return max(72, min(int(self.config.get("vision_render_dpi", 160)), 300))
        except (TypeError, ValueError):
            return 160

    def _get_mode(self, override_mode: str | None = None) -> str:
        mode = (override_mode or self.config.get("vision_mode") or "vlm_provider").strip().lower()
        return mode if mode in ("vlm_provider", "native_multimodal") else "vlm_provider"

    def _get_prompt(self, user_focus: str = "") -> str:
        base = str(
            self.config.get("vision_prompt")
            or "请精确提取这页文档的全部内容并输出为结构化 Markdown。所有数学公式必须使用规范的 LaTeX 语法（行内用 $...$，独立公式用 $$...$$）；如果页面包含示意图、光路图、坐标系、表格或流程图，请用清晰的中文描述其结构与含义。"
        ).strip()
        if user_focus.strip():
            return f"{base}\n\n用户特别关注的问题/区域：{user_focus.strip()}"
        return base

    def _resolve_provider(self, session_umo: str | None = None) -> Any | None:
        provider_id = str(self.config.get("vision_provider_id") or "").strip()
        if provider_id and hasattr(self.context, "get_provider_by_id"):
            prov = self.context.get_provider_by_id(provider_id)
            if prov is not None:
                return prov
        if hasattr(self.context, "get_using_provider"):
            try:
                return self.context.get_using_provider(umo=session_umo)
            except TypeError:
                return self.context.get_using_provider()
        return None

    async def render_page(self, rec: DocRecord, page_no: int, dpi: int | None = None) -> Path:
        if rec.kind != "pdf" or not rec.file_path:
            raise ValueError("只有已就绪的 PDF 文档支持页面渲染")
        use_dpi = dpi or self._get_dpi()
        out_path = self.store.renders_dir / f"{rec.doc_id}_p{page_no}_dpi{use_dpi}.png"
        if not out_path.exists():
            await asyncio.to_thread(render_pdf_page_png, Path(rec.file_path), page_no, out_path, use_dpi)
        return out_path

    async def read_page_with_vision(
        self,
        rec: DocRecord,
        page_no: int,
        user_focus: str = "",
        mode_override: str | None = None,
        session_umo: str | None = None,
        use_cache: bool = True,
    ) -> dict[str, Any]:
        """执行视觉阅读，返回包含 mode、image_path、markdown、cached 的结果字典。"""
        mode = self._get_mode(mode_override)
        img_path = await self.render_page(rec, page_no)

        if mode == "native_multimodal":
            return {
                "mode": "native_multimodal",
                "page": page_no,
                "image_path": str(img_path),
                "markdown": "",
                "cached": False,
                "note": (
                    f"已将《{rec.filename}》第 {page_no} 页渲染为高清图片：{img_path}。"
                    "当前处于原生多模态模式，请直接结合该页面图像进行分析。"
                ),
            }

        # vlm_provider 模式：优先命中页面视觉缓存（仅在无特殊 focus 时复用）
        if use_cache and not user_focus.strip():
            cached = self.store.get_page_cache(rec.doc_id, page_no, "vision_md")
            if cached:
                return {
                    "mode": "vlm_provider",
                    "page": page_no,
                    "image_path": str(img_path),
                    "markdown": cached,
                    "cached": True,
                }

        provider = self._resolve_provider(session_umo=session_umo)
        if provider is None:
            raise RuntimeError("未找到可用的视觉模型 Provider，请在插件配置中设置 vision_provider_id")

        prompt = self._get_prompt(user_focus)
        llm_resp = await provider.text_chat(
            prompt=prompt,
            image_urls=[str(img_path)],
        )
        markdown = (getattr(llm_resp, "completion_text", None) or str(llm_resp or "")).strip()
        if markdown and not user_focus.strip():
            self.store.set_page_cache(rec.doc_id, page_no, "vision_md", markdown)

        return {
            "mode": "vlm_provider",
            "page": page_no,
            "image_path": str(img_path),
            "markdown": markdown,
            "cached": False,
        }
