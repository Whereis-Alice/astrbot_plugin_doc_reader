"""全场景文件提取、QQ 合并转发递归解包、多策略链接解析与下载入库引擎。"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

from .parsers import classify_extension, inspect_document, is_supported_document
from .store import DocRecord, DocumentStore

logger = logging.getLogger("astrbot_plugin_doc_reader.ingest")


@dataclass
class DiscoveredFile:
    """从消息或合并转发中发现的单个文档候选。"""

    filename: str
    url: str = ""
    file_id: str = ""
    file_hash: str = ""
    busid: int | None = None
    size_bytes: int = 0
    source_type: str = "direct"  # direct / reply / forward
    source_group_id: str = ""
    source_user_id: str = ""
    sender_name: str = ""
    sender_id: str = ""


@dataclass
class IngestSummary:
    """单次消息入库结果汇总。"""

    ingested: list[DocRecord] = field(default_factory=list)
    unavailable: list[DocRecord] = field(default_factory=list)
    skipped_too_large: list[str] = field(default_factory=list)
    skipped_unsupported: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def has_any(self) -> bool:
        return bool(
            self.ingested
            or self.unavailable
            or self.skipped_too_large
            or self.errors
        )


def _extract_bot(event: Any) -> Any | None:
    bot = getattr(event, "bot", None)
    if bot is not None:
        return bot
    return None


async def _call_onebot_action(bot: Any, action: str, **params: Any) -> Any:
    """兼容 aiocqhttp / OneBot 客户端的 call_action 调用。"""
    if bot is None:
        return None
    api = getattr(bot, "api", None)
    if api is not None and hasattr(api, "call_action"):
        return await api.call_action(action, **params)
    if hasattr(bot, "call_action"):
        return await bot.call_action(action, **params)
    return None


async def collect_files_from_event(
    event: Any,
    max_forward_depth: int = 4,
) -> list[DiscoveredFile]:
    """从当前消息事件（含直接文件、引用消息、直接/引用合并转发）中递归提取所有文档候选。"""
    results: list[DiscoveredFile] = []
    visited_forwards: set[str] = set()
    bot = _extract_bot(event)
    default_group_id = str(getattr(event, "get_group_id", lambda: "")() or "")
    default_user_id = str(getattr(event, "get_sender_id", lambda: "")() or "")
    default_sender_name = str(getattr(event, "get_sender_name", lambda: "")() or "")

    async def _walk_chain(chain: list[Any], source_type: str, depth: int) -> None:
        for seg in chain or []:
            cls_name = seg.__class__.__name__.lower()
            # 1. File 组件
            if cls_name == "file":
                name = (
                    getattr(seg, "name", "")
                    or getattr(seg, "file", "")
                    or "document"
                )
                url = getattr(seg, "url", "") or ""
                file_path = getattr(seg, "file", "") or ""
                if not url and isinstance(file_path, str) and file_path.startswith(("http://", "https://")):
                    url = file_path
                results.append(
                    DiscoveredFile(
                        filename=str(name),
                        url=str(url),
                        source_type=source_type,
                        source_group_id=default_group_id,
                        source_user_id=default_user_id,
                        sender_name=default_sender_name,
                        sender_id=default_user_id,
                    )
                )
            # 2. Reply 组件（递归检查引用链）
            elif cls_name == "reply":
                reply_chain = getattr(seg, "chain", None)
                if reply_chain:
                    await _walk_chain(reply_chain, "reply", depth)
                else:
                    # 某些情况下 reply 没有展开 chain，尝试通过 get_msg 拉取原始消息
                    reply_id = getattr(seg, "id", None)
                    if reply_id and bot is not None:
                        try:
                            raw_msg = await _call_onebot_action(bot, "get_msg", message_id=int(reply_id))
                            if isinstance(raw_msg, dict):
                                await _walk_onebot_segments(
                                    raw_msg.get("message") or [],
                                    source_type="reply",
                                    group_id=str(raw_msg.get("group_id") or default_group_id),
                                    user_id=str(raw_msg.get("user_id") or default_user_id),
                                    sender_name=str((raw_msg.get("sender") or {}).get("nickname") or ""),
                                    depth=depth,
                                )
                        except Exception as exc:
                            logger.debug("get_msg for reply %s failed: %s", reply_id, exc)
            # 3. Forward 组件
            elif cls_name == "forward":
                fwd_id = str(getattr(seg, "id", "") or getattr(seg, "res_id", "") or "")
                if fwd_id:
                    await _expand_forward(fwd_id, depth)

    async def _expand_forward(fwd_id: str, depth: int) -> None:
        if depth > max_forward_depth or not fwd_id or fwd_id in visited_forwards or bot is None:
            return
        visited_forwards.add(fwd_id)
        try:
            resp = await _call_onebot_action(bot, "get_forward_msg", id=fwd_id)
        except Exception as exc:
            logger.warning("get_forward_msg(%s) failed: %s", fwd_id, exc)
            return
        if not isinstance(resp, dict):
            return
        nodes = resp.get("messages") or resp.get("message") or []
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_group_id = str(node.get("group_id") or "")
            sender = node.get("sender") if isinstance(node.get("sender"), dict) else {}
            node_user_id = str(node.get("user_id") or sender.get("user_id") or "")
            node_sender_name = str(sender.get("card") or sender.get("nickname") or node.get("nickname") or "")
            raw_segs = node.get("message") or node.get("content") or []
            if isinstance(raw_segs, list):
                await _walk_onebot_segments(
                    raw_segs,
                    source_type="forward",
                    group_id=node_group_id or default_group_id,
                    user_id=node_user_id or default_user_id,
                    sender_name=node_sender_name,
                    depth=depth + 1,
                )

    async def _walk_onebot_segments(
        segments: list[Any],
        source_type: str,
        group_id: str,
        user_id: str,
        sender_name: str,
        depth: int,
    ) -> None:
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = str(seg.get("type") or "")
            data = seg.get("data") if isinstance(seg.get("data"), dict) else {}
            if seg_type == "file":
                filename = str(
                    data.get("name")
                    or data.get("file_name")
                    or data.get("file")
                    or "document"
                )
                file_id = str(data.get("file_id") or data.get("id") or "")
                url = str(data.get("url") or "")
                file_hash = str(data.get("file_hash") or "")
                busid_raw = data.get("busid")
                busid = int(busid_raw) if str(busid_raw or "").isdigit() else None
                size_raw = data.get("file_size") or data.get("size") or 0
                try:
                    size_bytes = int(size_raw)
                except (TypeError, ValueError):
                    size_bytes = 0
                results.append(
                    DiscoveredFile(
                        filename=filename,
                        url=url,
                        file_id=file_id,
                        file_hash=file_hash,
                        busid=busid,
                        size_bytes=size_bytes,
                        source_type=source_type,
                        source_group_id=group_id,
                        source_user_id=user_id,
                        sender_name=sender_name,
                        sender_id=user_id,
                    )
                )
            elif seg_type == "forward":
                nested_id = str(data.get("id") or data.get("res_id") or data.get("forward_id") or "")
                if nested_id:
                    await _expand_forward(nested_id, depth)

    # 优先走 AstrBot 解析好的消息链
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None) if msg_obj is not None else None
    if chain:
        await _walk_chain(chain, "direct", 0)

    # 补充检查原始 OneBot message，仅当消息链未提取到任何文件且无 forward 时作为兜底
    raw_msg = getattr(msg_obj, "raw_message", None) if msg_obj is not None else None
    if isinstance(raw_msg, dict) and isinstance(raw_msg.get("message"), list):
        has_forward_in_chain = any(seg.__class__.__name__.lower() == "forward" for seg in (chain or []))
        if not results and not has_forward_in_chain:
            await _walk_onebot_segments(
                raw_msg["message"],
                source_type="direct",
                group_id=default_group_id,
                user_id=default_user_id,
                sender_name=default_sender_name,
                depth=0,
            )

    # 按 (filename, url or file_id) 去重
    deduped: list[DiscoveredFile] = []
    seen: set[tuple[str, str]] = set()
    for item in results:
        key = (item.filename, item.url or item.file_id)
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return deduped


async def resolve_file_url(bot: Any, item: DiscoveredFile, current_group_id: str = "") -> tuple[str, str]:
    """多策略解析文件下载直链，返回 (url, error_reason)。"""
    if item.url and item.url.startswith(("http://", "https://")):
        return item.url, ""

    if bot is None or not item.file_id:
        return "", "缺少可用的文件直链或 file_id"

    errors: list[str] = []

    # 策略 1：优先使用文件来源群号调用 get_group_file_url
    candidate_groups: list[str] = []
    for gid in (item.source_group_id, current_group_id):
        if gid and gid.isdigit() and gid not in candidate_groups:
            candidate_groups.append(gid)

    for gid in candidate_groups:
        try:
            params: dict[str, Any] = {"group_id": int(gid), "file_id": item.file_id}
            if item.busid is not None:
                params["busid"] = item.busid
            resp = await _call_onebot_action(bot, "get_group_file_url", **params)
            if isinstance(resp, dict) and resp.get("url"):
                return str(resp["url"]), ""
        except Exception as exc:
            errors.append(f"群({gid})获取链接失败: {exc}")

    # 策略 2：尝试私聊文件接口 get_private_file_url
    if item.file_hash or item.source_user_id:
        try:
            params = {"file_id": item.file_id}
            if item.source_user_id and item.source_user_id.isdigit():
                params["user_id"] = int(item.source_user_id)
            if item.file_hash:
                params["file_hash"] = item.file_hash
            resp = await _call_onebot_action(bot, "get_private_file_url", **params)
            if isinstance(resp, dict) and resp.get("url"):
                return str(resp["url"]), ""
        except Exception as exc:
            errors.append(f"私聊获取链接失败: {exc}")

    # 策略 3：如果当前在群聊中，兜底按文件名在群根目录文件列表里查找匹配
    if current_group_id and current_group_id.isdigit():
        try:
            root_resp = await _call_onebot_action(
                bot, "get_group_root_files", group_id=int(current_group_id)
            )
            files = (root_resp or {}).get("files") if isinstance(root_resp, dict) else []
            for f in files or []:
                if isinstance(f, dict) and f.get("file_name") == item.filename and f.get("file_id"):
                    resp = await _call_onebot_action(
                        bot,
                        "get_group_file_url",
                        group_id=int(current_group_id),
                        file_id=str(f["file_id"]),
                    )
                    if isinstance(resp, dict) and resp.get("url"):
                        return str(resp["url"]), ""
        except Exception as exc:
            errors.append(f"群文件目录匹配失败: {exc}")

    # 给出精准可读的失败诊断（专治跨群合并转发）
    if item.source_group_id and item.source_group_id != current_group_id:
        return (
            "",
            f"跨群合并转发文件不可访问（原群 {item.source_group_id} 机器人不在群内或文件已过期，请直接转发单个文件或将文件上传到当前会话）",
        )
    return "", "; ".join(errors) or "无法解析文件下载链接（可能已过期或无权访问）"


async def download_bytes(url: str, max_bytes: int, timeout_sec: int = 60) -> bytes:
    """流式下载文件字节，严格限制体积上限。"""
    timeout = aiohttp.ClientTimeout(total=timeout_sec)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(f"文件超过大小限制 ({max_bytes // (1024 * 1024)} MB)")
                chunks.append(chunk)
            return b"".join(chunks)


async def ingest_local_bytes(
    store: DocumentStore,
    session_id: str,
    filename: str,
    data: bytes,
    source_type: str = "upload",
    source_group_id: str = "",
    sender_name: str = "",
    sender_id: str = "",
) -> DocRecord:
    """将本地字节数据入库并建立索引（供 QQ 下载与 WebUI 上传共用）。"""
    ext, kind = classify_extension(filename)
    if kind == "unsupported":
        raise ValueError(f"不支持的文件格式: {ext or filename}")
    sha256, saved_path = await asyncio.to_thread(store.save_blob, data, ext)
    meta = await asyncio.to_thread(inspect_document, saved_path, kind)
    rec = DocRecord(
        doc_id=store.make_doc_id(session_id, filename, sha256),
        session_id=session_id,
        filename=filename,
        ext=ext,
        kind=kind,
        size_bytes=len(data),
        sha256=sha256,
        file_path=str(saved_path),
        status="ready",
        status_detail="",
        page_count=int(meta.get("page_count", 1)),
        outline=list(meta.get("outline", [])),
        page_stats=list(meta.get("page_stats", [])),
        source_type=source_type,
        source_group_id=source_group_id,
        sender_name=sender_name,
        sender_id=sender_id,
    )
    return store.upsert_document(rec)


async def ingest_discovered_files(
    store: DocumentStore,
    event: Any,
    session_id: str,
    discovered: list[DiscoveredFile],
    max_file_size_mb: int = 40,
) -> IngestSummary:
    """批量下载、索引并记录所有发现的文件（包括无法下载的跨群转发文件）。"""
    summary = IngestSummary()
    bot = _extract_bot(event)
    current_group_id = str(getattr(event, "get_group_id", lambda: "")() or "")
    max_bytes = max(1, max_file_size_mb) * 1024 * 1024

    for item in discovered:
        ext, kind = classify_extension(item.filename)
        if not is_supported_document(item.filename):
            summary.skipped_unsupported.append(item.filename)
            continue
        if item.size_bytes and item.size_bytes > max_bytes:
            summary.skipped_too_large.append(f"{item.filename} ({item.size_bytes / 1024 / 1024:.1f} MB)")
            continue

        url, reason = await resolve_file_url(bot, item, current_group_id=current_group_id)
        if not url:
            rec = DocRecord(
                doc_id=store.make_doc_id(session_id, item.filename, item.file_id or item.filename),
                session_id=session_id,
                filename=item.filename,
                ext=ext,
                kind=kind,
                size_bytes=item.size_bytes,
                sha256="",
                file_path="",
                status="unavailable",
                status_detail=reason,
                source_type=item.source_type,
                source_group_id=item.source_group_id,
                sender_name=item.sender_name,
                sender_id=item.sender_id,
            )
            store.upsert_document(rec)
            summary.unavailable.append(rec)
            continue

        try:
            data = await download_bytes(url, max_bytes=max_bytes)
            rec = await ingest_local_bytes(
                store=store,
                session_id=session_id,
                filename=item.filename,
                data=data,
                source_type=item.source_type,
                source_group_id=item.source_group_id,
                sender_name=item.sender_name,
                sender_id=item.sender_id,
            )
            summary.ingested.append(rec)
        except Exception as exc:
            logger.warning("Download/ingest failed for %s: %s", item.filename, exc)
            summary.errors.append(f"{item.filename}: {exc}")

    return summary
