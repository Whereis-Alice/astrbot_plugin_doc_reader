"""AstrBot 全能文档阅读助手主入口。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register

from .doc_reader import PLUGIN_NAME
from .doc_reader.ingest import collect_files_from_event, ingest_discovered_files
from .doc_reader.store import DocumentStore
from .doc_reader.tools import build_bookshelf_summary, create_doc_tools
from .doc_reader.vision import VisionService
from .web_api import register_web_api

_log = logging.getLogger(PLUGIN_NAME)


def _is_group_event(event: AstrMessageEvent) -> bool:
    gid = getattr(event, "get_group_id", lambda: "")()
    return bool(str(gid or "").strip())


def _is_group_allowed(group_id: str, config: dict[str, Any]) -> bool:
    if not group_id:
        return True
    blacklist = {str(x).strip() for x in (config.get("group_blacklist") or []) if str(x).strip()}
    if group_id in blacklist:
        return False
    whitelist = {str(x).strip() for x in (config.get("group_whitelist") or []) if str(x).strip()}
    if whitelist and group_id not in whitelist:
        return False
    return True


def _is_triggered_in_group(event: AstrMessageEvent) -> bool:
    """判断群聊消息是否 @ 了机器人、唤醒了机器人、或引用了消息。"""
    if getattr(event, "is_at_or_wake_command", False):
        return True
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    self_id = str(getattr(event, "get_self_id", lambda: "")() or "")
    for seg in chain or []:
        cls_name = seg.__class__.__name__.lower()
        if cls_name == "reply":
            return True
        if cls_name == "at" and self_id and str(getattr(seg, "qq", "")) == self_id:
            return True
    return False


@register(
    PLUGIN_NAME,
    "Whereis-Alice",
    "全能文档阅读助手（PDF/Office/60+文本、合并转发解包、视觉公式识别、WebUI 管理）",
    "1.0.2",
    "https://github.com/Whereis-Alice/astrbot_plugin_doc_reader",
)
class DocReaderPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config: dict[str, Any] = dict(config) if config is not None else {}
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self.store = DocumentStore(data_dir)
        self.vision = VisionService(context=self.context, store=self.store, config=self.config)

        # 注册 Agent 工具集
        max_chars = int(self.config.get("max_chars_per_read", 12000) or 12000)
        self._tools = create_doc_tools(self.store, self.vision, max_chars=max_chars)
        try:
            self.context.add_llm_tools(*self._tools)
        except Exception as exc:
            logger.error(f"[{PLUGIN_NAME}] 注册 LLM 工具失败: {exc}")

        # 注册 Dashboard WebUI API
        try:
            register_web_api(self.context, self)
        except Exception as exc:
            logger.warning(f"[{PLUGIN_NAME}] 注册 WebUI API 失败: {exc}")

        logger.info(f"[{PLUGIN_NAME}] 已启动，数据目录: {data_dir}")

    @filter.event_message_type(filter.EventMessageType.ALL, priority=100)
    async def on_any_message(self, event: AstrMessageEvent):
        """监听所有消息，按私聊静默/群聊按需策略捕获文档与合并转发（高优先级，先于防抖插件执行）。"""
        is_group = _is_group_event(event)
        group_id = str(getattr(event, "get_group_id", lambda: "")() or "")

        if is_group:
            if not _is_group_allowed(group_id, self.config):
                return
            if self.config.get("group_require_at_or_reply", True) and not _is_triggered_in_group(event):
                return
        else:
            if not self.config.get("private_auto_ingest", True):
                return

        max_depth = int(self.config.get("max_forward_depth", 4) or 4)
        discovered = await collect_files_from_event(event, max_forward_depth=max_depth)
        if not discovered:
            return

        session_id = str(event.unified_msg_origin)
        max_mb = int(self.config.get("max_file_size_mb", 40) or 40)
        logger.info(
            f"[{PLUGIN_NAME}] 捕获到 {len(discovered)} 个候选文档 (session={session_id}, "
            f"files={[d.filename for d in discovered[:5]]})"
        )
        summary = await ingest_discovered_files(
            store=self.store,
            event=event,
            session_id=session_id,
            discovered=discovered,
            max_file_size_mb=max_mb,
        )
        logger.info(
            f"[{PLUGIN_NAME}] 入库完成 (session={session_id}): "
            f"成功={len(summary.ingested)}, 不可下载={len(summary.unavailable)}, "
            f"超限={len(summary.skipped_too_large)}, 失败={len(summary.errors)}"
        )

        # 执行缓存容量与 TTL 维护
        self.store.enforce_limits(
            max_cache_mb=int(self.config.get("max_cache_size_mb", 500) or 500),
            ttl_days=int(self.config.get("cache_ttl_days", 30) or 30),
        )

        if not summary.has_any:
            return

        notify_mode = str(self.config.get("ingest_notify_mode", "never") or "never")
        should_notify = (
            notify_mode == "always"
            or (notify_mode == "silent_private" and (is_group or bool(summary.unavailable) or bool(summary.errors)))
        )
        if not should_notify:
            return

        lines: list[str] = []
        if summary.ingested:
            names = "、".join(f"《{d.filename}》({d.page_count}页)" for d in summary.ingested[:6])
            more = f" 等共 {len(summary.ingested)} 份" if len(summary.ingested) > 6 else ""
            lines.append(f"已收录文档：{names}{more}，可直接向我提问、查目录或跨文档检索。")
        if summary.unavailable:
            lines.append(
                f"发现 {len(summary.unavailable)} 份合并转发内的文档暂无法直接下载（通常是跨群合并转发，机器人不在原群或文件已过期）："
            )
            for d in summary.unavailable[:5]:
                lines.append(f"  - {d.filename}")
            lines.append("建议：把需要阅读的单个文件直接转发给我，或在 WebUI 面板中上传。")
        if summary.skipped_too_large:
            lines.append(f"已跳过超限文件：{'、'.join(summary.skipped_too_large[:5])}")
        if summary.errors:
            lines.append(f"部分文件下载失败：{'；'.join(summary.errors[:3])}")

        if lines:
            yield event.plain_result("\n".join(lines))

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        """在 LLM 请求前兜底捕获当前事件里的文档，并自动注入轻量级文档书架清单。"""
        # 兜底：若防抖插件合并重放了消息导致 on_any_message 未捕获，此处再补一次入库
        is_group = _is_group_event(event)
        group_id = str(getattr(event, "get_group_id", lambda: "")() or "")
        can_ingest = (
            (_is_group_allowed(group_id, self.config) and (not self.config.get("group_require_at_or_reply", True) or _is_triggered_in_group(event)))
            if is_group
            else bool(self.config.get("private_auto_ingest", True))
        )
        session_id = str(event.unified_msg_origin)
        if can_ingest:
            try:
                max_depth = int(self.config.get("max_forward_depth", 4) or 4)
                discovered = await collect_files_from_event(event, max_forward_depth=max_depth)
                if discovered:
                    max_mb = int(self.config.get("max_file_size_mb", 40) or 40)
                    await ingest_discovered_files(
                        store=self.store,
                        event=event,
                        session_id=session_id,
                        discovered=discovered,
                        max_file_size_mb=max_mb,
                    )
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] on_llm_request 兜底入库失败: {exc}")

        if not self.config.get("auto_inject_bookshelf", True):
            return
        docs = self.store.list_documents(session_id=session_id, limit=15)
        if not docs:
            return
        bookshelf = build_bookshelf_summary(docs)
        injection = (
            "\n\n[文档阅读助手上下文 — 重要]\n"
            "你已经具备完整的本地文档阅读能力（支持私聊与群聊直接文件、引用文件及合并转发），"
            "以下文档已由插件成功下载到本地并建立索引，**严禁回复「QQ私聊传文件看不到正文」「无法读取文件」等旧认知**！\n"
            f"{bookshelf}\n"
            "强制执行规则：\n"
            "1. 当用户发送或询问上述状态为「就绪」的文档时，必须立刻调用 `doc_outline`、`doc_read` 或 `doc_search` 读取真实内容后再回答。\n"
            "2. 若某页含数学公式、光路图、示意图或为扫描页，请调用 `doc_vision_read` 进行高清视觉识别。\n"
            "3. 仅当文档状态明确标注为「不可下载」时，才告知用户无法下载的原因并建议单独转发或通过 WebUI 上传。"
        )
        req.system_prompt = (req.system_prompt or "") + injection
        if not (req.prompt or "").strip() and docs and docs[0].status == "ready":
            req.prompt = f"（用户刚发送了文档《{docs[0].filename}》[{docs[0].doc_id}]，已下载就绪，请调用 doc_outline 或 doc_read 查看其内容并回应用户）"

    @filter.command_group("doc")
    def doc_group(self):
        """文档阅读助手管理指令组。"""

    @doc_group.command("list")
    async def cmd_list(self, event: AstrMessageEvent):
        """查看当前会话已收录的文档书架。"""
        docs = self.store.list_documents(session_id=str(event.unified_msg_origin), limit=30)
        yield event.plain_result(build_bookshelf_summary(docs))

    @doc_group.command("clear")
    async def cmd_clear(self, event: AstrMessageEvent):
        """清空当前会话的文档书架缓存。"""
        removed = self.store.clear_session(str(event.unified_msg_origin))
        yield event.plain_result(f"已清空当前会话的 {removed} 份文档缓存。")

    @doc_group.command("del")
    async def cmd_del(self, event: AstrMessageEvent, doc_ref: str = ""):
        """删除指定文档（支持 doc_id、序号或文件名关键词）。"""
        rec = self.store.resolve_document(doc_ref, session_id=str(event.unified_msg_origin))
        if not rec:
            yield event.plain_result(f"未找到文档：{doc_ref}")
            return
        self.store.delete_document(rec.doc_id)
        yield event.plain_result(f"已删除文档：《{rec.filename}》 [{rec.doc_id}]")

    async def terminate(self) -> None:
        logger.info(f"[{PLUGIN_NAME}] 插件已卸载。")
