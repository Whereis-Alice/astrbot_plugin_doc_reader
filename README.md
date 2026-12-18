<div align="center">
  <img src="./logo.svg" alt="astrbot_plugin_doc_reader logo" width="128" height="128" />
  <h1>astrbot_plugin_doc_reader</h1>
  <p><strong>AstrBot 全能文档阅读助手 · 多格式解析 / QQ 合并转发批量解包 / 视觉公式识别 / Dashboard WebUI</strong></p>

  <p>
    <img src="https://img.shields.io/badge/AstrBot-%3E%3D4.16-6366f1?style=flat-square" alt="AstrBot >= 4.16" />
    <img src="https://img.shields.io/badge/Python-3.10%2B-38bdf8?style=flat-square" alt="Python 3.10+" />
    <img src="https://img.shields.io/badge/License-MIT-22c55e?style=flat-square" alt="MIT License" />
  </p>
</div>

---

## 为什么做这个插件？

在 QQ 群聊和私聊中使用 AI 阅读课件、论文、技术文档时，传统文件读取插件通常会遇到四大痛点：

1. **合并转发里的 PDF 读不到**：群友经常把一整套课程 PPT/PDF 打包成「合并转发聊天记录」发送，但 OneBot 适配器默认不展开 `forward` 节点，AI 完全看不见里面的文件。
2. **文件 13 天过期 + 一次发多份撑爆上下文**：直接把 5~10 份课件全文塞进对话，不仅瞬间耗光 Token，而且过几天 QQ 临时文件失效就再也读不到。
3. **理工科公式、光路图、扫描件乱码**：纯文本提取遇到微积分/光学公式、衍射光路图或 PPT 截图页时，公式严重丢失、图表完全不可见。
4. **跨群转发静默失败**：跨群转发的聊天记录里，如果机器人不在原群导致文件不可下载，普通插件要么没反应、要么让 AI 凭空编造内容。

**`astrbot_plugin_doc_reader` 就是为了彻底解决这些问题而生的全能本地文档阅读插件。**

---

## 核心特性

### 1. 全场景文档捕获与 QQ 合并转发递归解包
- 支持 **直接发送文件**、**引用回复文件**、**QQ 合并转发（含多层嵌套）** 以及 **引用合并转发**。
- **私聊自动静默入库**：私聊发来的文档或合并转发自动下载并建立索引，无需 `@` 或指令，后续提问直接可用。
- **群聊按需触发**：群聊默认仅在 `@机器人`、唤醒词或引用回复时才下载入库，配合群白名单/黑名单与单文件体积上限，防止刷盘。
- **多策略链接解析与精准诊断**：依次尝试消息直链 → 原群/当前群 `get_group_file_url` → `get_private_file_url` → 群根目录按名匹配；遇到跨群合并转发导致原群文件不可访问时，明确登记原因并提示用户单独转发或在 WebUI 上传，绝不让 AI 瞎编。

### 2. 多格式本地解析引擎（无第三方上传依赖）
- **PDF**：基于 `PyMuPDF` (`fitz`) + `pymupdf4llm` 按页提取结构化 Markdown，自动提取内置目录大纲（TOC），并自动探测**纯图页 / 扫描页 / 高公式密度页**。
- **Office 文档**：原生支持 Word (`.docx`)、Excel (`.xlsx` / `.xlsm`)、PowerPoint (`.pptx`)（含表格与幻灯片备注）。
- **60+ 文本与代码格式**：支持 `.md`、`.txt`、`.csv`、`.json`、`.yaml`、`.tex`、`.py`、`.js`、`.ts`、`.c/.cpp`、`.java`、`.go`、`.rs`、`.sql` 等 60 余种常见文本与源码格式，自动识别编码。
- **本地持久化书架**：基于 SQLite + `sha256` 内容去重落盘，按会话隔离管理，支持 TTL 与总容量 LRU 自动清理，彻底摆脱 QQ 13 天过期限制。

### 3. 双模式视觉看图 / 公式识别（专治理工科课件）
- **`vlm_provider`（默认）**：将指定 PDF 页面渲染为高清 PNG，调用你指定的视觉模型 Provider（`vision_provider_id`，留空则自动复用当前会话模型）转为带规范 **LaTeX 公式** 和 **图表/光路图说明** 的 Markdown，并按页持久化缓存。
- **`native_multimodal`（可选）**：渲染高清 PNG 并返回页面图像路径，供支持原生多模态的主模型直接查看。

### 4. Agent 按需阅读工具集（不灌全文、不炸 Token）
对话前自动向 LLM 注入轻量级「当前会话文档书架清单」，由 AI 按需调用以下 5 个标准 `FunctionTool`：

| 工具名 | 作用 |
| --- | --- |
| `doc_list` | 列出当前会话已收录的文档书架（编号、文件名、页数、状态、建议视觉识别页） |
| `doc_outline` | 查看指定文档的目录大纲（TOC）与页面统计，快速定位章节 |
| `doc_read` | 按页码/分节区间读取结构化 Markdown 正文（带单次字符上限保护） |
| `doc_search` | 支持单文档或**跨多份文档联合检索**关键词，直接返回命中文件名、页码与上下文片段 |
| `doc_vision_read` | 对 PDF 指定页执行高清视觉识别，攻克公式、图表与扫描件 |

### 5. 内置 Dashboard WebUI（文档阅读工作台）
插件自带 AstrBot Dashboard 页面 **「文档阅读工作台」**：
- 查看全局文档数量、就绪/不可下载状态、缓存页数、磁盘占用与视觉模式；
- 浏览所有会话的文档书架、目录大纲与逐页结构化正文；
- **PDF 页面高清图像预览** 与 **一键触发视觉公式识别**；
- 支持 **跨文档全文检索**、**浏览器直接上传文档入库**、单文档删除与过期缓存清理。

---

## 安装与部署

### 方式一：AstrBot 插件市场 / Git URL 安装（推荐）
在 AstrBot WebUI 的 **插件管理 → 安装插件** 中填入本仓库地址：

```text
https://github.com/Whereis-Alice/astrbot_plugin_doc_reader
```

### 方式二：手动克隆安装
```bash
cd /path/to/AstrBot/data/plugins
git clone https://github.com/Whereis-Alice/astrbot_plugin_doc_reader.git
```

安装完成后在 AstrBot 插件管理中**重载插件**即可生效，无需重启 AstrBot（若之前安装过基础文本读取插件如 `astrbot_plugin_filereader`，建议将其卸载以避免重复处理文件）。

---

## 配置说明

所有配置均可在 AstrBot Dashboard 插件配置页可视化修改：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `private_auto_ingest` | `true` | 私聊收到文档或合并转发时自动静默下载入库 |
| `group_require_at_or_reply` | `true` | 群聊仅在 `@` 机器人、唤醒词或引用回复时触发下载 |
| `ingest_notify_mode` | `never` | 入库回执模式：`never`（默认完全静默，由 AI 自然回答）/ `silent_private` / `always` |
| `vision_mode` | `vlm_provider` | 视觉识别模式：`vlm_provider`（转 LaTeX Markdown）或 `native_multimodal` |
| `vision_provider_id` | `""` | 指定视觉模型（支持在配置页直接下拉选择 AstrBot 已配置的模型），留空则使用当前会话默认模型 |
| `vision_render_dpi` | `160` | PDF 页面渲染分辨率（建议 140~220） |
| `max_file_size_mb` | `40` | 单文件最大下载体积（MB） |
| `max_cache_size_mb` | `500` | 本地文档缓存总容量上限（MB），超限按 LRU 自动清理 |
| `cache_ttl_days` | `30` | 文档缓存保留天数 |
| `auto_inject_bookshelf` | `true` | 请求 LLM 前自动注入轻量级会话文档书架清单 |
| `group_whitelist` / `group_blacklist` | `[]` | 群聊白名单 / 黑名单 |

---

## 常用指令

- `/doc list`：查看当前会话已收录的文档书架
- `/doc del <序号/关键词/doc_id>`：删除指定文档缓存
- `/doc clear`：清空当前会话的文档书架缓存

---

## 项目结构

```text
astrbot_plugin_doc_reader/
├── main.py                  # AstrBot 插件入口、事件监听、书架注入与指令
├── web_api.py               # Dashboard WebUI 后端 API 路由
├── metadata.yaml            # 插件元数据
├── _conf_schema.json        # 插件配置项定义
├── logo.svg                 # 插件 SVG Logo
├── requirements.txt         # Python 依赖声明
├── doc_reader/
│   ├── store.py             # SQLite 索引、sha256 去重落盘与 LRU 缓存管理
│   ├── parsers.py           # PDF / Office / 60+ 文本多格式解析与检索引擎
│   ├── ingest.py            # 合并转发递归解包、多策略直链解析与下载管线
│   ├── vision.py            # 双模式 PDF 视觉渲染与 VLM 公式识别服务
│   └── tools.py             # AstrBot Dataclass FunctionTool 工具集
├── pages/library/           # Dashboard WebUI 前端页面（HTML/CSS/JS）
└── tests/                   # 单元测试
```

---

## License

本项目基于 [MIT License](./LICENSE) 开源。
