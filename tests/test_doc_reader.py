"""核心模块单元测试：存储、PDF/文本解析、合并转发解包与跨群诊断、视觉双模式。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from doc_reader.ingest import collect_files_from_event, ingest_discovered_files, ingest_local_bytes
from doc_reader.parsers import classify_extension, extract_page_markdown, search_in_document
from doc_reader.store import DocumentStore
from doc_reader.vision import VisionService


def test_classify_extension() -> None:
    assert classify_extension("第五章 光全息术.pdf") == (".pdf", "pdf")
    assert classify_extension("report.docx") == (".docx", "docx")
    assert classify_extension("data.xlsx") == (".xlsx", "xlsx")
    assert classify_extension("slides.pptx") == (".pptx", "pptx")
    assert classify_extension("main.py") == (".py", "code")
    assert classify_extension("notes.md") == (".md", "text")
    assert classify_extension("archive.zip") == (".zip", "unsupported")


def test_store_and_text_search(tmp_path: Path) -> None:
    store = DocumentStore(tmp_path)
    content = "# 第一章 标量衍射\n\n角谱理论描述了光波在自由空间中的传播。\n\n## 全息术\n记录振幅与相位。".encode("utf-8")
    rec = asyncio.run(ingest_local_bytes(store, "sess:1", "optics.md", content))
    assert rec.status == "ready"
    assert rec.page_count == 1
    assert len(rec.outline) == 2

    md = extract_page_markdown(Path(rec.file_path), rec.kind, 1)
    assert "角谱理论" in md

    hits = search_in_document(Path(rec.file_path), rec.kind, rec.page_count, "全息术")
    assert len(hits) == 1
    assert hits[0]["page"] == 1

    found = store.resolve_document("optics", session_id="sess:1")
    assert found is not None and found.doc_id == rec.doc_id


def test_forward_unpack_and_cross_group_unavailable(tmp_path: Path) -> None:
    class FakeBot:
        async def call_action(self, action: str, **kwargs):
            if action == "get_forward_msg":
                return {
                    "messages": [
                        {
                            "group_id": 284840486,
                            "user_id": 137898066,
                            "sender": {"nickname": "small"},
                            "message": [
                                {
                                    "type": "file",
                                    "data": {
                                        "file": "第五章 光全息术.pdf",
                                        "file_id": "abc_123",
                                        "file_size": 5702512,
                                        "url": "",
                                        "file_hash": "",
                                    },
                                }
                            ],
                        }
                    ]
                }
            raise RuntimeError("group file url failed: 文件不存在")

    class Forward:
        def __init__(self, id: str) -> None:
            self.id = id

    event = SimpleNamespace(
        bot=FakeBot(),
        unified_msg_origin="aiocqhttp:FriendMessage:2127074778",
        get_group_id=lambda: "",
        get_sender_id=lambda: "2127074778",
        get_sender_name=lambda: "狐狸",
        message_obj=SimpleNamespace(message=[Forward("res_001")], raw_message={}),
    )

    discovered = asyncio.run(collect_files_from_event(event))
    assert len(discovered) == 1
    assert discovered[0].filename == "第五章 光全息术.pdf"
    assert discovered[0].source_group_id == "284840486"

    store = DocumentStore(tmp_path)
    summary = asyncio.run(ingest_discovered_files(store, event, "aiocqhttp:FriendMessage:2127074778", discovered))
    assert len(summary.unavailable) == 1
    assert "跨群合并转发" in summary.unavailable[0].status_detail


def test_vision_dual_mode_on_pdf(tmp_path: Path) -> None:
    fitz = pytest.importorskip("fitz")
    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Optical Holography E = mc^2")
    doc.save(str(pdf_path))
    doc.close()

    store = DocumentStore(tmp_path / "store")
    rec = asyncio.run(ingest_local_bytes(store, "sess:pdf", "sample.pdf", pdf_path.read_bytes()))
    assert rec.kind == "pdf" and rec.page_count == 1

    class FakeProvider:
        async def text_chat(self, prompt: str, image_urls: list[str]):
            assert len(image_urls) == 1 and Path(image_urls[0]).exists()
            return SimpleNamespace(completion_text="$$E = mc^2$$")

    fake_ctx = SimpleNamespace(get_using_provider=lambda umo=None: FakeProvider())
    vision = VisionService(fake_ctx, store, {"vision_mode": "vlm_provider"})

    res_vlm = asyncio.run(vision.read_page_with_vision(rec, 1))
    assert res_vlm["mode"] == "vlm_provider"
    assert "E = mc^2" in res_vlm["markdown"]

    res_native = asyncio.run(vision.read_page_with_vision(rec, 1, mode_override="native_multimodal"))
    assert res_native["mode"] == "native_multimodal"
    assert Path(res_native["image_path"]).exists()
