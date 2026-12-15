# MoeKoeMusic 智能推荐插件 — 设计与可行性文档

- 状态：草案 v0.1（等你评审后再定稿）
- 日期：2026-12-10（2026-12-15 修订：推荐配比调整为 15 探索 + 5 熟悉，共 20 首）
- 目标客户端：MoeKoeMusic 1.7.2（AUR `moekoemusic-bin`），插件规范：Chrome MV3 + `moekoe:*` 扩展字段
- 目标平台（一期）：Linux / Wayland / NVIDIA RTX 4060 8 GB + i7-13650HX
- 交付范围：**只出文档**，不含代码

---

## 0. 结论摘要

1. **可行**（Spike 1–5 已跑完，见 `SPIKES.md`）。插件规范允许 `content_scripts` 以 `world: "MAIN"` 注入主世界、允许通过 `window.kugouapi.request()` 直接调用客户端已封装的酷狗接口（无需开启 API 模式、无需额外权限）。**播放路由实测修正**：`#/share/?hash=` 在 Electron 下失效，改用 `PlayerControl.exposed.addSongToQueue(hash,name,img,author)`（需用户手势 + 版本指纹门禁）。区块式 UI（方案 B）不需要改动官方每日推荐。
2. **你的口味可用真实数据刻画**：客户端内置的 `KuGouMusicApi`（锁定提交 `43136d7`，v1.6.3）暴露约 240 个端点，其中 `/user/history`（`/playhistory/v1/get_songs`）、`/youth/playhistory/get` 给出真实听歌历史，`/song/url`（`/v5/url`）给出音频流，`/everyday/style/recommend`、`/recommend/songs`、`/playlist/similar`、`/rank/*`、`/top/playlist`、`/ai/recommend` 构成候选池。
3. **音频 embedding 是这套设计里唯一的“重资产”**：CLAP 级模型 + CUDA 推理 + 2000 首建库，首次约 1 GB 流量、GPU 数分钟（CPU 数十分钟）。它值不值，取决于离线验证中“同歌单内相似度 vs 跨歌单相似度”的分离度；文档给出了先验证再投入的顺序（第 13 节）。
4. **不需要先学推荐理论**。本场景实际只需要 5 个现成组件：多兴趣质心 + 余弦（内容）、歌单共现（伪协同）、时间衰减频率（行为）、MMR（多样性）、Thompson 采样（探索）。深度学习排序（LightGBM/item2vec/SASRec）在 300~2000 首单用户数据量下收益不确定，列为二期。
5. **最大风险不是算法，是维护**：播放/注入若走 Vue 私有对象会被版本锁定（真实插件用入口 bundle 的 SHA-256 做指纹门禁）；本方案刻意避开私有对象，只依赖公开路由 + DOM，把升级成本压到“选择器适配”。
6. **上架市场是二期目标**：`binaryContent=true`（nativeHost）、Linux-only 二进制会被标注，审核要求 `minversion ≥ 1.6.6`。自用阶段先把 Python + CUDA 跑通，上架前再决定是否移植到单文件 ONNX Runtime。

---

## 1. 需求与已确认决策

### 1.1 决策记录（问答结论）

| # | 问题 | 你的选择 | 含义 |
|---|---|---|---|
| 1 | 推荐出现在哪 | **B. 首页新增「算法推荐」区块** | 官方每日推荐保留，零侵入，主界面只加不删 |
| 2 | 数据来源 | **C. 两者结合** | 「我喜欢」做冷启动种子，插件自建播放日志做长期频率/衰减主信号 |
| 3 | 候选池 | **C. 全量捞取 + 统一打分** | 榜单/歌单/搜索/风格推荐都进池，算法统一排序 |
| 4 | 风格表示 | **C. 音频 embedding（CLAP/openL3 类）** | 接受模型体积与推理成本，追求“听起来像” |
| 5 | 计算时机 | **A. 闲时批量** | 新歌入库即算，推荐夜里批量生成，打开秒出 |
| 6 | 结果形态 | **C. 15 探索 + 5 熟悉，位置固定，探索位可跳过** | 每天固化 20 首快照，探索位有明确配额 |
| 7 | 反馈闭环 | **C. 隐式 + 显式 + 每卡一句理由** | 不做到权重面板 |
| 8 | 交付范围 | **D. 先自用，架构预留上架** | 一期允许 CUDA/Python 依赖 |
| 9 | 验收标准 | **D. 离线指标回归 + 主观裁决** | 留一法跑分 + 每日能听完 12/20 |
| 10 | 数据规模 | **C. 300~2000 首** | embedding 库 5~8 MB，一次建库可完成 |
| 11 | 本次交付 | **A. 只要 md 文档** | 本文档 |

### 1.2 目标

- 每天在首页产出一块 **20 首**的推荐（15 探索 + 5 熟悉），位置固定、当天不变、可手动换一批。
- 每张卡片一句可解释理由（来源：喜欢的歌 / 风格簇 / 探索）。
- 隐式学习：播放、跳过（<30s 切歌）、完播、循环；显式：不感兴趣、屏蔽歌手。
- 全部本地计算，不上传任何听歌数据。

### 1.3 非目标（一期明确不做）

- 不替换官方「每日推荐」列表，不改官方接口返回。
- 不做跨设备同步、不做多用户协同（没有其他用户数据）。
- 不做云端推理、不做 LLM 生成长文案。
- 不做 macOS/Windows 打包（架构保留，代码可移植）。

---

## 2. 插件平台能力边界（事实核查）

以下均来自 1.7.2 源码与在架插件实证，不是猜测。

### 2.1 插件模型

- 插件是 **Chrome Extension Manifest V3**，启动时由主进程 `session.defaultSession.extensions.loadExtension(path, { allowFileAccess: true })` 加载（`electron/extensions/extensionManager.js`）。
- 必需字段：`manifest_version: 3`、`name`、`version`；MoeKoe 扩展字段：`moekoe: true`、`plugin_id`、`minversion`。用 nativeHost 时要求 `minversion ≥ 1.6.6`。
- 插件目录：`<userData>/extensions/<plugin>/`，即 `~/.config/moekoemusic/extensions/`；设置 → 插件 → 打开插件目录 → 刷新插件可热重载。
- 权限：`permissions`（Chrome 原生，如 `storage`）+ `moekoe_permissions`（`moekoe:nativeHost`、`moekoe:apiMode`）。
- 市场审核只做静态检查（`MoeKoeMusic-Plugins` 仓库 README）：manifest 合法性、描述 ≤100 字符、仓库可公开访问、`minversion` 规则；**不执行插件代码**。

### 2.2 页面注入（可行，已有实证）

在架插件 `moekoe-multi-playlist` 1.0.8 的 manifest 片段：

```json
"content_scripts": [
  { "matches": ["http://127.0.0.1/*", "file:///*/resources/app.asar/dist/index.html*"],
    "js": ["capability-main.js"], "world": "MAIN", "run_at": "document_idle" },
  { "matches": ["http://127.0.0.1/*", "file:///*/resources/app.asar/dist/index.html*"],
    "css": ["panel.css"], "js": ["lists-bundle.js", "isolated.js"], "run_at": "document_idle" }
]
```

结论：Electron 的 MV3 实现支持 `world: "MAIN"`；主页面两种来源（开发 `http://127.0.0.1`、打包 `file://…/app.asar/dist/index.html`）都要写进 `matches`；歌词窗口是**同一个 HTML**（`#lyrics` 路由），必须在运行时排除。

### 2.3 数据通道：`window.kugouapi` 走 IPC，不是 HTTP

- 渲染层（`src/utils/request.js`）优先用 `window.kugouapi.request(path, payload)`，preload 注入 → IPC `kugouapi:request` → 主进程 `createRequest(path, payload)` → `kugoumusicapi` 模块。
- `createRequest` 用 `coventPath`（`/a/b` → `a_b`）查找模块，**没有路径白名单**，所以插件能用的端点数 ≈ 包内模块数 ≈ 240。
- 这正是“纯网络拦截无效”的原因：抓不到 fetch/XHR；但同时意味着**插件可以直接请求任何已封装端点**。
- 隔离世界（默认 content script）**访问不到** `kugouapi`，必须在 MAIN 世界调用；DOM 操作则在隔离世界做，两者用 `window.postMessage` 桥接（在架插件 `MoeKoe-Music-SearchTips` 已在用这套模式）。

### 2.4 播放触发：三条路，选最稳的

| 方式 | 做法 | 稳定性 | 结论（Spike 4 实测） |
|---|---|---|---|
| 公开分享路由 | `location.hash = '#/share/?hash=<hash>'`，Home 的 `handleShareRoute` 调 `/privilege/lite` 后 `playSong` | 源码首行 `if (window.electron) return;`，Electron 内直接返回 | **失败，弃用** |
| 组件暴露 API | MAIN 世界拿到 `PlayerControl.exposed.addSongToQueue(hash,name,img,author)` | 私有对象，随构建变化；实测有效，**需用户手势**（无手势 `playing=false`） | **采用**（附构建 SHA-256 指纹门禁） |
| 模拟点击官方卡片 | 触发原生 vnode 事件 | 最脆弱 | 不用 |

实测 `exposed` 形状（1.7.2）：`playing, pause, addSongToQueue, addLocalMusicToQueue, addLocalPlaylistToQueue, getPlaylistAllSongs, addPlaylistToQueue, addToNext, addCloudMusicToQueue, addCloudPlaylistToQueue, currentSong`。播放器用离屏 `new Audio()`，DOM 无 `<audio>`；播放日志需在 `document_start` 主世界 patch `HTMLMediaElement.prototype.play/pause`（Spike 5 已验证）。应用不更新 `navigator.mediaSession.playbackState`，不可用作状态信号。

### 2.5 nativeHost（本地程序通道）

- `moekoe_permissions: ["moekoe:nativeHost"]` + `moekoe_native_hosts[]`（`id`、`auto_start`、`bridge`、`platforms.{linux,win32,darwin}.{path,args}`，`path` 必须在插件目录内）。
- 协议：stdin/stdout **JSON Lines**，单条 ≤64 KB，stderr 写日志；应用退出/卸载发 `{"type":"shutdown"}`。
- 页面侧：`window.electronAPI.nativeHost.getStatus(id)` / `.send(id, payload)`；结果经 `bridge.html` + `chrome.runtime` 转发。
- 上限 64 KB 意味着：**embedding 不进插件，只回传 20 首快照（约 6~12 KB）**。

### 2.6 API 模式（与插件互斥的选项，本方案不用）

- `moekoe:apiMode` 才启动的本地 HTTP/WS 服务（默认 `127.0.0.1:6520`），用于外部程序读写播放状态；声明该权限且用户关闭 API 模式的插件**不会被加载**。
- 本方案不需要：数据走 `kugouapi`，播放走分享路由，计算走 nativeHost。

### 2.7 限制清单

| 限制 | 影响 | 规避 |
|---|---|---|
| `chrome.storage.local` 约 10 MB 级 | 不能存 embedding/大日志 | 只在插件侧存配置与快照；数据进 nativeHost SQLite |
| 后台 SW 会休眠 | 不能做常驻采集 | 采集在 content script（页面存活时）+ nativeHost 落盘 |
| 页面刷新才注入 | 装插件后需重开窗口 | 文档里写明；插件管理页已有“刷新插件” |
| 歌词窗口同 HTML | 误注入会报超时 | 运行时判断 `#lyrics` 路由 |
| 主进程无插件脚本执行权 | 无法直接改 IPC | 只走 `kugouapi` / nativeHost / DOM |

---

## 3. 数据可得性

### 3.1 接口核查（模块名 → 端点用途）

| 需要的数据 | 插件可调路径 | 底层网关 | 可靠性 |
|---|---|---|---|
| 官方每日推荐 | `/everyday/recommend` | 每日推荐 | 高（官方在用） |
| 风格推荐 | `/everyday/style/recommend` | `/everydayrec.service/everyday_style_recommend` | 中（形态未文档化） |
| 推荐歌曲 | `/recommend/songs` | `/everyday_song_recommend` | 中 |
| AI 推荐 | `/ai/recommend`、`/ai/recommend/song` | AI 推荐 | 低（可能是实验接口） |
| 听歌历史 | `/user/history` | `/playhistory/v1/get_songs` | 高（需登录态） |
| 概念版历史 | `/youth/playhistory/get` | `/playhistory/youth/v1/get_songs` | 中 |
| 音频流 | `/song/url`、`/song/url/new` | `/v5/url` | 中（VIP/版权受限） |
| 我喜欢/自建歌单 | `/user/playlist` → `/playlist/detail`、`/playlist/track/all` | 用户歌单 | 高 |
| 相似歌单 | `/playlist/similar` | 歌单相似 | 中 |
| 榜单 | `/rank/list`、`/rank/audio`、`/top/playlist` | 排行榜 | 高 |
| 搜索/标签 | `/search`、`/search/mixed`、`/playlist/tags` | 搜索 | 高 |
| 单曲详情 | `/privilege/lite`、`/album/audio` 等 | 曲目元数据 | 高 |
| 上传播放 | `/playhistory/upload` | 播放上报 | 仅记录，不建议写 |

> 说明：以上路径是“客户端路径”，由 `coventPath` 映射到 `KuGouMusicApi` 模块（1.6.3，锁定提交 `43136d7`）。接口返回结构未公开，需在 M1 阶段用真实账号打样固化。

### 3.2 插件自建播放日志（主信号）

事件模型（本地 SQLite，nativeHost 落盘）：

```json
{"hash":"...","title":"...","artist":"...","album":"...","cover":"...",
 "started_at":1765400000,"ms_played":183000,"duration":214000,
 "skipped":false,"completed":true,"repeat_index":0,
 "source":"smart|official|playlist|search","reason_id":"cluster:3"}
```

判定规则：

- `ms_played < 30s` 或 `ms_played/duration < 0.3` → `skipped=true`
- `ms_played/duration ≥ 0.9` → `completed=true`
- 同一 `hash` 在 4 小时内重复出现 → `repeat_index++`（循环信号）
- 采样点：patch 后的 `play/pause` 调用与 `playing/pause/ended/waiting/error` 事件 + `currentTime/duration`（`timeupdate` 每 5 s 取一次，避免高频）。`MediaSession` 不可用（应用不维护 `playbackState`）。
- 采集必须在页面存活的 content script 里做，SW 会休眠；写入通过 `postMessage` → 隔离世界 → （可选）`chrome.runtime.sendMessage` → 后台转 nativeHost，或直接在隔离世界调 nativeHost API。
- **实现方式（Spike 5 实测）**：content script 设 `world: "MAIN", run_at: "document_start"`，在应用创建 `Audio` 之前 patch `HTMLMediaElement.prototype.play/pause` 并包装 `window.Audio`。抓到的字段：`t, ev, src, currentTime, duration, paused`。`run_at` 必须 `document_start`。

### 3.3 音频流（CLAP 建库）

- `/song/url` 返回可播 URL 列表；VIP/无版权曲目可能返回试听或空 → 建库成功率需实测（Spike 2）。
- 建议只取 **128 kbps 档**、**10 s 中段**（CLAP 窗口即 10 s；从约 40% 处截取），48 kHz 单声道解码；单曲流下载约 0.16 MB（整段 3.4 MB）。Spike 3 实测 199 首 6 并发共 59 s。
- 只在内存/临时文件处理，落盘后立即删除；只保存 embedding 与元数据（版权与体积双重考虑）。
- 实测 `/song/url` 返回 `body` 直接为对象（`url[]`、`fileSize`、`bitRate`、`timeLength`、`extName`），不是 `body.data`；`/song/url` 的 URL 带时效 token，用时再取。

---

## 4. 候选池构建（方案 C：全量捞取）

### 4.1 来源与配额（每轮目标 1500~3000 候选）

| 来源 | 端点 | 配额 | 目的 |
|---|---|---|---|
| 榜单 | `/rank/audio` × 若干榜、`/top/playlist` | 600 | 流行度先验、跨圈层 |
| 风格推荐 | `/everyday/style/recommend` | 300 | 与官方风格体系对齐 |
| 推荐歌曲 | `/recommend/songs` | 200 | 平台侧协同信号 |
| 相似歌单 | `/playlist/similar`（以你喜欢的前 10 个歌单为种子） | 400 | 伪协同、风格邻域 |
| 标签/搜索 | `/playlist/tags` + `/search`（由 CLAP 文本塔生成的风格词） | 300 | 长尾探索 |
| 我喜欢/歌单 | `/playlist/track/all` | 全量 | 熟悉池（重排用） |
| AI 推荐 | `/ai/recommend` | 100（可关） | 实验性补充 |

### 4.2 硬过滤

- 去重：`hash` 唯一；同 `album_audio_id` 只留一个版本；同曲不同版本（Live/伴奏）按标题归一化去重。
- 时长：`90s ≤ duration ≤ 600s`。
- 可用性：`/privilege/lite` 批量核验，剔除无版权/试听不可播。
- 黑名单：显式「不感兴趣」的歌曲与歌手、近 7 天已跳过 ≥2 次的歌。
- 平台限制：`/user/history` 需登录；未登录时退化为“榜单 + 我喜欢（若有）”。

### 4.3 缓存与节流

- 每个来源的结果按 `(source, params)` 缓存 12~24 h，SQLite 表 `candidates`。
- 全局 QPS ≤ 2，失败指数退避（1s/4s/16s），连续 5 次失败本轮放弃该来源。
- 批量接口优先（`/privilege/lite` 支持批量 hash）。

---

## 5. 风格表示：音频 embedding

### 5.1 为什么选 CLAP 类

- 目标语义是“听起来像”，元数据（歌手/专辑/歌单）只能近似到“同一圈子”。
- CLAP 有**文本塔**，可以零样本打标签（“华语流行 / 钢琴 / 女声 / 1990s / 摇滚”），这些标签直接用于：探索簇命名、推荐理由、冷启动文本召回。
- 单用户、2000 首的量级不需要训练，只需要一个稳定的预训练音频编码器。

### 5.2 模型对比（参数与速度均为公开资料口径 / 估算，需实测确认）

| 模型 | 约参数量 | 输出维度 | 音乐专精 | 许可 | ONNX/部署 | 备注 |
|---|---|---|---|---|---|---|
| **LAION-CLAP**（music） | ~100 M | 512 | 通用音频 + 音乐 | 代码 MIT，权重需核对 | 有社区 ONNX 导出 | **首选**：文本塔可用、生态最全 |
| MS-CLAP 2023 | ~125 M | 1024 | 通用音频 | 研究用途 | 需自行导出 | 效果略强，部署麻烦 |
| MERT | 95 M / 330 M | 768 / 1024 | 音乐专精（RVQ 预训练） | CC-BY-NC | 需自行导出 | 音乐任务 SOTA 级，但无文本塔 |
| MusicFM | ~23 M | 1024 | 音乐专精 | 研究用途 | 需自行导出 | 轻量，适合 CPU 兜底 |
| OpenL3（music） | ~4.7 M | 512 | 环境/音乐通用 | MIT | 成熟 | 最快，但区分度弱于 CLAP |

> 结论：一期用 **LAION-CLAP music**；若离线评估显示中文流行区分度不足，二期换 MERT 做音频塔、保留 CLAP 文本塔做标签。

### 5.3 预处理

```
/song/url → 30s 中段 → ffmpeg -ss 0.25*d -t 30 -ar 16000 -ac 1 → f32 PCM
→ log-mel 128 × 256（HTSAT 口径）→ GPU 推理 → L2 归一化 512-d
```

- 推理批量 16~32 条，显存占用 < 500 MB。
- 失败重试 2 次；连续失败 3 次的歌标记 `no_audio`，退化为元数据向量。
- embedding 与 `metadata_hash` 一起存；元数据变化才重算。

### 5.4 文本塔的三种用法

1. **簇命名**：对每个 k-means 簇取中心向量，与 30~50 个候选标签文本算相似度，取 top-3 作为簇名（“华语流行·女声·抒情”）。
2. **冷启动召回**：把标签词送入 `/search` 与 `/playlist/tags`，无需行为数据即可组池。
3. **推荐理由**：`与《X》同属「华语流行·女声」`，比“因为你听过”更可读。

### 5.5 回退链

`CLAP embedding` → （无音频）元数据向量（歌手/专辑/歌单 TF-IDF）→ （无元数据）热度先验。每一级都保留 `embedding_source` 字段，便于评估。

---

## 6. 算法综述与选型

### 6.1 内容相似（必选，主力）

- Rocchio 相关反馈 / 用户质心：把喜欢的歌平均成向量，按余弦排序[^rocchio]。
- 单质心会糊掉多兴趣，改用 **k-means 多质心**（3~8 个），取 `max_j π_j·cos(v, μ_j)`。
- TF-IDF + 余弦是元数据回退的标准做法。
- **必须先做 embedding 去均值（中心化）再归一化**：Spike 3 原始 CLAP 余弦同组/跨组仅差 0.051（跨组 0.61，公共分量极强）；去均值后差 0.144（1-NN 54.8% vs 随机 20%），才达到继续门槛。白化/k>16 会掉分，不做。
- 可利用零成本元数据特征：`bpm`、`language`、`tagmap.genre0`（`/playlist/track/all` 已返回）。

### 6.2 协同过滤（单用户退化版，可选）

- 经典 CF：BPR-MF[^bpr]、隐式 ALS[^als] 需要“用户×物品”矩阵；这里只有一个用户，不可用。
- **退化方案**：用歌单/榜单的**共现图**代替用户矩阵——`item2vec`[^i2v] 在歌单序列上训练 64 维向量，等价于“经常被收进同一歌单”的协同信号。
- 在 300~2000 首规模，item2vec 的收益主要来自跨风格桥接；算力 1 分钟内，值得做。

### 6.3 序列模型（二期，数据不足）

- GRU4Rec[^gru]、SASRec[^sas]、BERT4Rec[^bert] 需要每用户上千条会话；单用户 2000 首、每天 20 首曝光，样本量差 2~3 个数量级。
- 一期只保留**会话内重排**（最近 20 次播放的转移概率，一阶马尔可夫），成本近乎为零。

### 6.4 上下文 bandit（探索位专用）

- 15 个探索位是天然的 bandit 问题：每个风格簇一个 `Beta(1+完播, 1+跳过)`，按 Thompson 采样[^ts] 选簇，再在簇内按内容相似取歌；优先覆盖不同簇，不足 15 个时在剩余候选中按采样分与簇内相似度补足。
- 冷启动用均匀先验；一周后自然收敛，且天然抑制“越推越窄”。

### 6.5 多样性重排（必选）

- MMR[^mmr]：`argmax[λ·rel(s) − (1−λ)·max_{t∈S} cos(v_s, v_t)]`，λ=0.7。
- 硬约束：同歌手最多 2 首、同专辑 1 首、同簇最多 8 首。
- 目标：20 首的 intra-list 平均余弦 < 0.55（用你自己的库校准）。

### 6.6 学习排序（二期）

- LightGBM `lambdarank`[^lgbm] 需要点击/跳过标签；一期日志积累 4~6 周后再评估。
- 特征：内容相似、频率分、共现分、热度、时长、语言、簇、新颖度、曝光位置。

### 6.7 工业实践参照

- YouTube 两阶段（召回 → 排序）[^yt]：本方案是它的微型版，召回=候选池，排序=线性打分。
- Spotify 的上下文 bandit（BaRT 系列）[^bart]：本方案只在探索位使用其思想。
- Spotify Annoy/HNSW[^annoy][^hnsw]：2000 首不需要 ANN，暴力点积即可（<10 ms）。

### 6.8 选型结论

| 组件 | 一期 | 二期 |
|---|---|---|
| 内容相似 | 多质心余弦（CLAP） | 同左 + 文本塔软标签 |
| 协同 | 歌单共现 item2vec（64d） | 加入排序特征 |
| 行为 | 指数衰减频率 + 跳过惩罚 | 同左 |
| 序列 | 一阶转移重排 | SASRec（若数据够） |
| 探索 | Thompson over 簇 | 同左 + 位置 bandit |
| 重排 | MMR + 硬约束 | 同左 |
| 排序 | 线性加权 | LightGBM lambdarank |

[^rocchio]: Rocchio, *Relevance Feedback in Information Retrieval*, 1971.
[^bpr]: Rendle et al., *BPR*, arXiv:1205.2618.
[^als]: Hu et al., *Collaborative Filtering for Implicit Feedback Datasets*, ICDM 2008, DOI 10.1109/ICDM.2008.22.
[^i2v]: Barkan & Koenigstein, *Item2Vec*, arXiv:1603.04259.
[^gru]: Hidasi et al., *GRU4Rec*, arXiv:1511.06939.
[^sas]: Kang & McAuley, *SASRec*, arXiv:1808.09781.
[^bert]: Sun et al., *BERT4Rec*, arXiv:1904.06690.
[^ts]: Chapelle & Li, *An Empirical Evaluation of Thompson Sampling*, arXiv:1111.1797.
[^mmr]: Carbonell & Goldstein, *MMR*, SIGIR 1998, DOI 10.1145/290941.291025.
[^lgbm]: Ke et al., *LightGBM*, NeurIPS 2017；`lambdarank` 目标见官方文档.
[^yt]: Covington et al., *Deep Neural Networks for YouTube Recommendations*, RecSys 2016, DOI 10.1145/2959100.2959190.
[^bart]: Spotify Engineering，BaRT（Bandits for Recommendations as Treatments）系列工程博客；只在探索位借用其思想。
[^annoy]: https://github.com/spotify/annoy
[^hnsw]: Malkov & Yashunin, *HNSW*, arXiv:1603.09320.

---

## 7. 推荐系统设计

### 7.1 架构

```mermaid
flowchart LR
  subgraph App["MoeKoeMusic 渲染层"]
    A1["首页 DOM"] --- A2["content script<br/>(isolated)"]
    A2 <-->|"postMessage"| A3["content script<br/>(MAIN world)"]
    A3 -->|"window.kugouapi.request"| A4["酷狗接口 IPC"]
    A2 -->|"读取/写入"| A5["chrome.storage<br/>配置 + 快照"]
  end
  subgraph Host["nativeHost (Python)"]
    H1["播放日志 SQLite"]
    H2["ffmpeg 切 30s"]
    H3["CLAP ONNX (CUDA)"]
    H4["打分 / 重排 / 快照"]
    H1 --> H4
    H2 --> H3 --> H4
  end
  A3 -->|"JSON Lines ≤64KB"| H1
  A2 -->|"requestRecommend"| H4
  H4 -->|"20 首快照"| A5
  A4 --> A3
```

### 7.2 用户画像

- 喜欢集合 $L$（来自 `/user/playlist` → `/playlist/track/all`）。
- 播放序列 $\{(s_k, t_k, c_k, \text{skip}_k)\}$。
- 多兴趣：对 $L$ 的 embedding 做 k-means，$K=\min(8, \lceil|L|/30\rceil)$，簇权重 $\pi_j$ 由近 30 天播放量归一化（无行为时均匀）。
- 每个簇用 CLAP 文本塔打 3 个标签。

### 7.3 打分公式

对候选 $s$：

$$
S(s)=\alpha\, sim(s)+\beta\, f(s)+\gamma\, co(s)+\delta\, pop(s)+\epsilon\, ex(s)-\eta\, sk(s)-\zeta\, rep(s)
$$

- 内容相似（多兴趣）：$sim(s)=\max_j \pi_j\cos(v_s,\mu_j)$
- 频率（半衰期 14 天，按完成率加权）：$f(s)=\sum_k 2^{-\Delta t_k/14}\,c_k\,(1-1.5\,\text{skip}_k)$，归一化到 [0,1]
- 共现：$co(s)=\sum_{p\ni s}1/|p|$，归一化
- 热度：$pop(s)=\log(1+\text{playcount})/\log(1+\max)$
- 探索：$ex(s)=1$ 若 $s$ 属于 Thompson 选中的簇且未播放过，否则 0
- 跳过惩罚：$sk(s)=\text{skip\_rate}_{30d}(s)$
- 重复惩罚：$rep(s)=1$ 若 7 天内播放 ≥3 次，否则 0

默认权重（可调，写在配置里）：$\alpha=0.35,\ \beta=0.20,\ \gamma=0.15,\ \delta=0.10,\ \epsilon=0.10,\ \eta=0.05,\ \zeta=0.05$。

### 7.4 探索位

1. 每个风格簇维护 `Beta(1+完播, 1+跳过)`，Thompson 采样排序；15 个探索位优先按采样序从不同簇各取 1 首，不足 15 个时在剩余探索候选中按 `0.5·theta + 簇内相似度` 补齐（允许同簇，仍受同簇≤8 约束）。
2. 簇内候选按 $sim$ 取 top-3，随机选 1（去偏）。
3. 探索曲不得是近 30 天播放过的歌。
4. 用户点击「跳过」→ 该簇 `Beta` 的失败计数 +1，并即时补位（当天快照允许局部修补）。

### 7.5 结果形态

- 20 首，前 5 为熟悉/相似，后 15 为探索（角标 `新`）。
- 顺序：MMR 重排后按分数分段交错，避免“前 10 首全是同一歌手”。
- 固化：每天 00:05 生成 `date` 快照；「换一批」用同一画像重算（不同随机种子 + 未曝光过滤）。

### 7.6 理由生成（模板 + 数据）

| 触发条件 | 文案模板 |
|---|---|
| 最近 30 天循环过种子歌 | 因为你在循环《{seed}》 |
| 同簇且簇标签可用 | 与你喜欢的「{cluster_label}」同味 |
| 歌手在喜欢集合 | 你收藏过 {artist} 的 {n} 首 |
| 歌单共现 | 常和《{seed}》出现在同一歌单 |
| 探索位 | 新风格试探：{cluster_label}（可跳过） |

### 7.7 快照与刷新

- 快照 JSON ≤ 12 KB（20 首 × 元数据 + 理由），满足 nativeHost 64 KB 上限。
- 插件启动/每小时读一次快照；首页区块渲染前本地缓存，避免闪烁。
- 生成失败时回退到最近一次快照，并在卡片区右上角提示「今日使用缓存」。

### 7.8 冷启动

| 阶段 | 数据 | 策略 |
|---|---|---|
| 安装当天 | 有「我喜欢」+ 历史 | 直接用历史画像；仅对历史 top-N 建 embedding |
| 无历史（新账号） | 空 | 榜单流行度 + 文本塔标签召回，探索位 100% |
| 日志 < 100 条 | 稀疏 | $\beta$ 降到 0.1，$\alpha$ 提到 0.45 |
| 日志 ≥ 500 条 | 可用 | 切默认权重 |

---

## 8. 技术栈

### 8.1 对比

**插件壳**

| 方案 | 优 | 劣 |
|---|---|---|
| 原生 ESM + Shadow DOM（无构建） | 零构建、审查看得懂、启动快 | 手写模板，状态管理靠手 |
| **Vite + Preact + Shadow DOM** | 组件化、构建产物小（~15 KB gzip）、开发体验好 | 需构建步骤，市场标注 `buildRequired` |
| Vue 3（与宿主同栈） | 生态一致 | 没必要为一块卡片引入框架，体积大 |

**计算侧**

| 方案 | 优 | 劣 | 结论 |
|---|---|---|---|
| **Python + uv + onnxruntime-gpu + ffmpeg + SQLite** | CLAP 生态最成熟、开发最快、CUDA 直接可用 | 打包难（PyInstaller 约 300 MB）、依赖系统 ffmpeg | **一期采用** |
| Rust + `ort` + symphonia | 单文件 20~40 MB、跨平台、无运行时依赖 | 需自己实现 log-mel、开发慢 2~3 倍 | 上架期候选 |
| Node + `onnxruntime-node` | 与插件同语言 | 音频预处理库弱、内存高 | 不选 |
| transformers.js（WASM，纯插件） | 零安装、跨平台 | 2000 首建库需数小时、内存 >1 GB | 只做演示，不选 |

**存储**

| 方案 | 容量 | 结论 |
|---|---|---|
| `chrome.storage.local` | ~10 MB，KV | 只存配置 + 快照 |
| **SQLite（nativeHost）** | 无实际限制 | 日志、embedding、候选缓存、快照历史 |

**调度**

| 方案 | 优 | 劣 |
|---|---|---|
| **systemd --user timer（03:30）** | 可靠、日志走 journald、开机补跑 | 仅 Linux（一期够用） |
| nativeHost 内置调度线程 | 跨平台 | 进程必须常驻，自管失败恢复 |
| `chrome.alarms` | 跨平台 | 最小 30s，SW 休眠，不能跑长任务 |

**音频**

| 方案 | 结论 |
|---|---|
| 系统 ffmpeg（`-ss/-t`） | 一期采用，稳定、零维护 |
| WASM 解码（ffmpeg.wasm） | 体积 30 MB+，慢，不用 |
| Node `fluent-ffmpeg` | 仍需系统 ffmpeg，无优势 |

### 8.2 推荐组合（一期）

```
插件（MV3）
├─ content_scripts: MAIN world  → kugouapi 代理 + 播放探测
├─ content_scripts: isolated    → DOM 区块（Preact + Shadow DOM）+ 事件上报
├─ background SW                → 消息中转、nativeHost 桥接
└─ popup（可选）                → 状态：建库进度 / 今日快照 / 手动换一批

nativeHost（Python 3.12 + uv）
├─ onnxruntime-gpu（CUDA EP，CPU 回退）
├─ SQLite（WAL）：plays / songs / embeddings / candidates / snapshots
├─ ffmpeg 子进程切 30s
└─ JSON Lines 协议：ping / ingest_play / build_index / recommend / feedback / status

调度：systemd --user timer 03:30 build_index + recommend
```

### 8.3 优劣势（这个组合）

**优**

- 开发最快：CLAP 预训练、ONNX 导出、k-means、SQLite 都是成熟件。
- 计算与 UI 解耦：上架时只换 nativeHost 的实现，插件壳不动。
- 失败面小：UI 只依赖 DOM 与快照；kugouapi 只在 MAIN world 用，坏了也不影响渲染（用缓存）。

**劣**

- 依赖链长：Python + CUDA + ffmpeg，任何一环升级都可能坏。
- 包大：上架需三平台二进制或改移植。
- 隐私叙事要写清楚：本地监听播放事件，用户会敏感。

### 8.4 上架路径（二期）

1. Rust/`ort` 重写 nativeHost（单文件 + CPU 回退 + 可选 GPU）。
2. 模型量化 int8（约 150 MB）或用 MusicFM（约 25 MB）做默认，CLAP 作为可选下载。
3. manifest：`minversion ≥ 1.6.6`、`moekoe_permissions: ["moekoe:nativeHost"]`、声明 `binaryContent`。
4. 市场审核：准备构建产物 + 三平台说明 + 隐私说明（只用本地数据）。

---

## 9. 性能与成本预算（估算，需实测校准）

| 项 | 数量 | 预算 |
|---|---|---|
| 首次建库（2000 首） | 2000 × 0.5 MB | 约 1 GB 流量 |
| ffmpeg 解码 | 2000 × 30 s | 约 2~4 min（20 线程并行 4） |
| CLAP 推理（GPU 4060） | 2000 条 | 约 2~4 min（30~80 ms/条） |
| CLAP 推理（CPU 兜底） | 2000 条 | 约 20~60 min |
| 每日重算（候选 3000） | 3000 × 8 簇 × 512d | 约 12 M 次乘加 → < 50 ms |
| 画像更新 | 每天 | < 1 s |
| embedding 存储 | 2000 × 512 × 4 B | 约 4 MB（+ 索引 < 8 MB） |
| 每日快照 | 20 首 | 6~12 KB |
| 插件渲染 | 20 卡片 | < 50 ms，无网络请求 |

CPU 占用集中在 03:30；GPU 显存峰值 < 1 GB，不影响游戏/视频。

---

## 10. 可行性风险

| 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|
| `/song/url` 对部分歌返回空/试听 | 高 | 建库覆盖率低 | 覆盖率 <60% 时对这批歌退元数据向量；建库只覆盖候选池 top-800 |
| 酷狗接口风控/限流 | 中 | 候选池缩水 | QPS ≤2、缓存 24h、失败退避、夜间跑批 |
| 账号被风控 | 低 | 影响使用 | 只用官方客户端同一通道与设备参数，不做高频写操作，不上报播放 |
| 客户端升级破坏 DOM/私有 API | 中 | 区块消失/播放失效 | 播放走 `PlayerControl.exposed`，用入口 bundle 名 + SHA-256 指纹门禁（参照 `moekoe-multi-playlist`）；不匹配则禁用播放并提示；语义选择器 + 启动自检 |
| 歌词窗口误注入 | 中 | 报超时/异常 | 运行时判 `#lyrics`，只对主窗口生效 |
| CLAP 对中文流行区分度不足 | 中 | 推荐“跑偏” | Spike 先验证；否则换 MERT 音频塔；文本塔标签补足 |
| 单用户协同信号稀疏 | 高 | 冷启动差 | 歌单共现 + 榜单先验 + 文本召回，不强依赖 CF |
| 上架审核（二进制/权限） | 中 | 无法上架 | 一期自用；二期 Rust 单文件 + 量化模型 + 完整说明 |
| 版权/合规 | 中 | 争议 | 只本地分析 30 s、不落盘完整音频、不再分发、不提供下载 |
| Python/CUDA 环境脆弱 | 中 | 建库失败 | `uv` 锁定版本；CPU EP 兜底；失败降级元数据 |

---

## 11. 验收与评估

### 11.1 离线（回归测试，每次改算法都跑）

- 数据切分：按时间留一法，隐藏最近 20% 的播放记录做测试集。
- 指标：
  - $\text{Recall@20}=\frac{|\text{推荐}\cap\text{测试集}|}{|\text{测试集}|}$
  - $\text{NDCG@20}$（按完播率加权）
  - Intra-list diversity：$1-\frac{2}{K(K-1)}\sum_{i<j}\cos(v_i,v_j)$
  - 重复率：近 7 天已播歌曲占比
  - 覆盖率：20 首中不同歌手/簇的数量
- 门槛（初版，跑完基线再定）：Recall@20 ≥ 0.35、diversity ≥ 0.45、重复率 ≤ 10%。

### 11.2 在线（主观对照，2 周）

- 记录每日：20 首中完播数、跳过数、探索位点击率。
- 对照：同一天官方每日推荐的完播率（插件可观测，因为播放都在同一 `<audio>`）。
- 判定：算法区块完播率不低于官方，且探索位完播率 ≥ 30%，即视为达标。

### 11.3 稳定性

- 连续 7 天快照生成成功；插件重载后区块 1 s 内出现；nativeHost 崩溃后 3 次重试恢复。

---

## 12. 里程碑

| 阶段 | 内容 | 产出 | 工作量（估算） |
|---|---|---|---|
| M0 | 插件骨架：manifest、注入、区块占位、nativeHost ping | 装得上、看得见、通得上 | 1~2 天 |
| M1 | 数据打通：kugouapi 打样、播放日志、我喜欢/历史拉取、SQLite schema | 有真实数据落库 | 3~4 天 |
| M2 | 建库：ffmpeg + CLAP ONNX + 批量推理 + 失败回退 | 2000 首 embedding | 3~5 天 |
| M3 | 召回与打分：候选池、过滤、多质心、MMR、快照 | 每天出 20 首 | 3~4 天 |
| M4 | UI：卡片、理由、探索位、跳过反馈、换一批 | 可用区块 | 2~3 天 |
| M5 | 调度与自愈：systemd timer、缓存、降级 | 无人值守 | 1~2 天 |
| M6 | 评估：留一法脚本、报表、调参 | 指标基线 | 2~3 天 |
| M7（可选） | 上架适配：Rust 单文件、量化模型、文档 | 可提审 | 5~10 天 |

---

## 13. Spike 结果（详见 `SPIKES.md`）

1. **kugouapi 主世界可调用** — ✅ 通过。`window.kugouapi` frozen 但 `request` 可调；需自拼 `Authorization`（来源 `localStorage['MoeData']`）；`/user/playlist`（我喜欢 436 首）、`/playlist/track/all`（含 bpm/language/tagmap）、`/user/history`（`pc` 播放次数、`ot` 时间戳、100/页）、`/privilege/lite`（逗号批量）、`/song/url`（`body` 直接是对象）、`/rank/list` + `/rank/audio`（hash 在 `audio_info.hash_128`）全部可用。
2. **流覆盖率** — ✅ 通过。299/299 = 100%，128 kbps mp3，平均 3.43 MB/首，URL 200 + Range 206。注意：测试账号为登录态（且多为特权曲目），未登录账号未测。
3. **CLAP 区分度** — ⚠️ 有条件通过。原始余弦 Δ=0.0506（< 0.1）；**去均值后 Δ=0.1441**（≥ 0.1）、1-NN 54.8%。模型：`Xenova/clap-htsat-unfused` audio ONNX（117 MB，CPU 0.1 s/首）。必须在 M2 用你自选的 5 个风格歌单复测（榜单噪声大，说唱先锋榜 within 仅 0.049）；不达标升级 MERT。
4. **播放路由** — ❌ 主路失败 / ✅ 兜底通过。`#/share/?hash=` 在 Electron 内被 `if (window.electron) return;` 短路；`PlayerControl.exposed.addSongToQueue` 可播，需用户手势，属私有 API → 需指纹门禁 + 版本适配。
5. **附加：播放日志钩子** — ✅ 通过。`document_start` 主世界 patch `HTMLMediaElement.prototype` + 包装 `window.Audio`，抓到播放/暂停/时长/进度事件。
6. **待做**：nativeHost 64 KB 协议与崩溃重启、systemd timer 调度、插件市场审核口径、M2 自选歌单复测。

---

## 14. 参考

- MoeKoeMusic 源码（1.7.2）：`electron/extensions/extensionManager.js`（加载）、`electron/services/kugouApiService.js`（IPC）、`electron/util/kugouapi/createRequest.js`（端点映射）、`src/utils/request.js`（渲染层通道）、`src/components/PlayerControl.vue`（`defineExpose`）、`src/router/router.js` + `src/views/Home.vue`（分享路由）。
- 插件规范：`MoeKoeMusic/MoeKoeMusic-Plugins` README（登记/审核/快照规则）、`https://music.moekoe.cn/guide/basic-plugin-development.html`、`.../advanced-plugin-development.html`。
- 在架插件实证：`moekoe-multi-playlist`（MAIN world + `matches` + Vue 私有对象 + 指纹门禁）、`MoeKoe-Music-SearchTips`（`kugouapi` 主世界桥接）。
- 接口包：`MakcRe/KuGouMusicApi` @ `43136d7`（模块 240+，`/playhistory/v1/get_songs`、`/v5/url` 等）。
- 算法：[^bpr] [^als] [^i2v] [^gru] [^sas] [^bert] [^ts] [^mmr] [^lgbm] [^yt] [^hnsw]；模型：LAION-CLAP（arXiv:2211.06687）、MS-CLAP（arXiv:2309.05767）、MERT（arXiv:2306.00107）、MusicFM（arXiv:2311.03318）、OpenL3（https://github.com/marl/openl3）。
