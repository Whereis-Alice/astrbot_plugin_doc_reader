const bridge = window.AstrBotPluginPage;
const $ = (id) => document.getElementById(id);

let docsCache = [];
let currentDoc = null;
let currentPage = 1;

function toast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 3200);
}

function fmtBytes(n) {
  const v = Number(n || 0);
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${(v / 1024).toFixed(1)} KB`;
  return `${(v / 1024 / 1024).toFixed(2)} MB`;
}

function switchTab(name) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${name}`));
}

async function loadStatus() {
  const res = await bridge.apiGet("status");
  if (!res.ok) return;
  const s = res.stats || {};
  const c = res.config || {};
  $("stat-total").textContent = s.total_docs ?? 0;
  $("stat-ready").textContent = `${s.ready_docs ?? 0} / ${s.unavailable_docs ?? 0}`;
  $("stat-pages").textContent = s.cached_pages ?? 0;
  $("stat-disk").textContent = fmtBytes(s.disk_bytes);
  $("stat-vision").textContent = c.vision_mode === "native_multimodal" ? "原生多模态" : "VLM 转 LaTeX";
}

async function loadDocs() {
  const res = await bridge.apiGet("docs");
  if (!res.ok) return;
  docsCache = res.items || [];
  $("doc-count").textContent = docsCache.length;
  const box = $("doc-list");
  box.innerHTML = "";
  if (!docsCache.length) {
    box.innerHTML = `<div class="muted">暂无文档，可在 QQ 发送/转发文档或点击右上角上传。</div>`;
    return;
  }
  for (const d of docsCache) {
    const div = document.createElement("div");
    div.className = "doc-item" + (currentDoc && currentDoc.doc_id === d.doc_id ? " active" : "");
    div.innerHTML = `
      <div class="name">${d.filename}</div>
      <div class="meta">${d.kind.toUpperCase()} · ${d.page_count} 页 · ${fmtBytes(d.size_bytes)} · ${d.source_type}</div>
      ${d.status !== "ready" ? `<div class="warn">${d.status_detail || "不可下载"}</div>` : ""}
    `;
    div.onclick = () => selectDoc(d);
    box.appendChild(div);
  }
}

async function selectDoc(doc) {
  currentDoc = doc;
  currentPage = 1;
  $("viewer-empty").classList.add("hidden");
  $("viewer-body").classList.remove("hidden");
  $("v-title").textContent = doc.filename;
  $("v-meta").textContent = `[${doc.doc_id}] ${doc.kind.toUpperCase()} · ${doc.page_count} 页 · ${fmtBytes(doc.size_bytes)} · 会话: ${doc.session_id}`;
  renderOutline(doc.outline || []);
  await loadDocs();
  if (doc.status === "ready") {
    await loadPage(1);
  } else {
    $("v-text").textContent = `该文档当前不可读取：${doc.status_detail}`;
    $("v-vision").textContent = "不可读取";
    $("v-img").classList.add("hidden");
  }
}

function renderOutline(outline) {
  const box = $("v-outline");
  box.innerHTML = "";
  if (!outline.length) {
    box.innerHTML = `<div class="muted">该文档无内置目录大纲。</div>`;
    return;
  }
  for (const item of outline) {
    const el = document.createElement("div");
    el.className = "outline-item";
    el.style.paddingLeft = `${10 + Math.max(0, (item.level || 1) - 1) * 16}px`;
    el.textContent = `${item.title} (第 ${item.page} 页)`;
    el.onclick = () => {
      switchTab("text");
      loadPage(item.page || 1);
    };
    box.appendChild(el);
  }
}

async function loadPage(page) {
  if (!currentDoc) return;
  currentPage = Math.max(1, Math.min(page, Math.max(1, currentDoc.page_count || 1)));
  $("v-page-indicator").textContent = `${currentPage} / ${Math.max(1, currentDoc.page_count || 1)}`;
  const res = await bridge.apiGet(`doc/page?doc_id=${encodeURIComponent(currentDoc.doc_id)}&page=${currentPage}`);
  if (!res.ok) {
    toast(res.error || "读取失败");
    return;
  }
  $("v-text").textContent = res.text_md || "（本页无纯文本，可尝试视觉识图/公式）";
  $("v-vision").textContent = res.vision_md || "尚未执行视觉识别，点击右上角「视觉识图/公式」即可解析本页。";
  if (res.image_data_uri) {
    $("v-img").src = res.image_data_uri;
    $("v-img").classList.remove("hidden");
    $("v-img-empty").classList.add("hidden");
  } else {
    $("v-img").classList.add("hidden");
    $("v-img-empty").classList.remove("hidden");
  }
}

async function runVision() {
  if (!currentDoc || currentDoc.kind !== "pdf") {
    toast("仅 PDF 文档支持视觉识图/公式");
    return;
  }
  toast(`正在视觉解析第 ${currentPage} 页...`);
  const res = await bridge.apiPost("doc/vision", { doc_id: currentDoc.doc_id, page: currentPage });
  if (!res.ok) {
    toast(`视觉解析失败: ${res.error}`);
    return;
  }
  const r = res.result || {};
  $("v-vision").textContent = r.markdown || r.note || "解析完成";
  switchTab("vision");
  toast("视觉解析完成");
}

async function doSearch() {
  const q = $("search-input").value.trim();
  if (!q) return;
  const res = await bridge.apiPost("doc/search", { query: q });
  const box = $("search-results");
  box.classList.remove("hidden");
  if (!res.ok || !res.results.length) {
    box.innerHTML = `<div class="muted">未检索到「${q}」。</div>`;
    return;
  }
  box.innerHTML = res.results
    .map(
      (r) =>
        `<div><strong>${r.filename}</strong><ul>${r.hits
          .map((h) => `<li>第 ${h.page} 页：${h.snippet}</li>`)
          .join("")}</ul></div>`
    )
    .join("");
}

$("file-upload").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    const b64 = String(reader.result || "").split(",")[1] || "";
    const res = await bridge.apiPost("doc/upload", { filename: file.name, content_base64: b64 });
    if (res.ok) {
      toast(`已上传并索引：${file.name}`);
      await loadStatus();
      await loadDocs();
    } else {
      toast(`上传失败: ${res.error}`);
    }
  };
  reader.readAsDataURL(file);
  e.target.value = "";
});

document.querySelectorAll(".tab").forEach((b) => (b.onclick = () => switchTab(b.dataset.tab)));
$("btn-prev").onclick = () => loadPage(currentPage - 1);
$("btn-next").onclick = () => loadPage(currentPage + 1);
$("btn-vision").onclick = runVision;
$("btn-search").onclick = doSearch;
$("btn-refresh").onclick = async () => { await loadStatus(); await loadDocs(); toast("已刷新"); };
$("btn-cleanup").onclick = async () => {
  const res = await bridge.apiPost("cache/cleanup", {});
  toast(`清理完成，移除 ${res.removed || 0} 份旧文档`);
  await loadStatus();
  await loadDocs();
};
$("btn-delete").onclick = async () => {
  if (!currentDoc) return;
  await bridge.apiPost("doc/delete", { doc_id: currentDoc.doc_id });
  toast(`已删除 ${currentDoc.filename}`);
  currentDoc = null;
  $("viewer-body").classList.add("hidden");
  $("viewer-empty").classList.remove("hidden");
  await loadStatus();
  await loadDocs();
};

loadStatus();
loadDocs();
