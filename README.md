# MoeKoe 智能推荐插件 — M0 / M1 / M2 / M3 实现说明

- **M0**：插件骨架（MV3 + `moekoe:*`）、首页「算法推荐」占位区块、nativeHost `ping` 闭环、构建指纹门禁 + 版本适配、播放钩子注入。
- **M1**：主世界 `kugouapi` 代理、我喜欢/歌单/历史拉取（限速 + 分块上传）、本地 SQLite schema、实时播放会话日志 `ingest_play`。
- **M2**：FFmpeg 10 s 中段片段（内存管道，不落盘）+ CLAP audio ONNX（`Xenova/clap-htsat-unfused`，CUDA EP 优先 + CPU 回退）+ 批量推理 + 失败重试/`no_audio` 回退 + `embeddings` 表；5 个精选风格歌单复测。
- **M3**：多来源候选池、多兴趣质心画像（k-means）、多维线性打分、Thompson 探索、MMR 重排、每日 20 首快照（5 熟悉 + 15 探索）与最小列表 UI；元数据回退链。

- 目标客户端：MoeKoeMusic 1.7.2 / 1.7.3（当前实测 1.7.3，Electron 42.11.18）
- 当前版本：插件 0.4.0 / host 0.4.0 / schema v3；下一步 M4（卡片式 UI、理由/探索位角标、跳过/不感兴趣反馈、换一批）
- 设计与调研依据：`DESIGN.md`、`SPIKES.md`、`M2_VALIDATION.md`

## 目录结构

```
moekoe-smart-recommend/
├── plugin/                     # 插件源码（install.sh 会复制到扩展目录）
│   ├── manifest.json           # MV3 + moekoe + nativeHost 声明（v0.4.0）
│   ├── content-main.js         # MAIN world，document_start：播放钩子 + 能力探测 + 构建指纹 + kugouapi 代理
│   ├── content-isolated.js     # 隔离世界：Shadow DOM 区块、路由挂载、诊断、ping、数据/候选同步、播放会话、embedding 构建、M3 快照
│   ├── background.js           # Service Worker：请求路由（bridge → HTTP 回退）
│   ├── bridge.html / bridge.js # 隐藏桥接页：window.electronAPI.nativeHost 中转
│   ├── icon128.png
│   └── nativehost/
│       ├── run-host.sh         # 启动器：优先用数据目录 venv 的 python3.12，缺失时退回系统 python3
│       ├── host.py             # nativeHost：JSON Lines(stdio) + 本地 HTTP RPC 回退 + SQLite + embedding/M3 RPC
│       ├── embedder.py         # ffmpeg 取片段（内存）+ CLAP ONNX 批量推理 + L2 归一化
│       ├── clap_features.py    # numpy 版 CLAP 特征提取（64-mel / 10 s / 48 kHz，与 Spike 3 对齐）
│       ├── recommender.py      # M3：多兴趣画像、打分、Thompson 探索、MMR、每日 20 首快照
│       └── requirements.txt    # numpy / onnxruntime-gpu / websocket-client
├── scripts/
│   ├── setup_host_env.sh       # 建 venv + 安装 CUDA 13 pip 库 + 下载 CLAP 模型（117 MB，sha256 校验）
│   ├── install.sh              # 安装到 ~/.config/moekoemusic/extensions/moekoe-smart-recommend
│   ├── m0_smoke.py             # M0 端到端烟雾测试
│   ├── m1_smoke.py             # M1 数据落库 + 播放日志端到端测试
│   ├── m2_smoke.py             # M2 embedding 建库 + 失败重试 + UI 重建环回测试
│   ├── m2_validate.py          # M2 风格歌单复测（Δ / 1-NN / silhouette / 邻域纯度）
│   └── m3_smoke.py             # M3 推荐器单测 + live 快照/约束/UI 端到端测试
├── M2_VALIDATION.md            # 5 个风格歌单复测结果
├── spikes/                     # Spike 1–5 脚本与结果 + m2_validation.json
├── DESIGN.md
└── SPIKES.md
```

## 快速开始

```bash
cd ~/Work/moekoe-smart-recommend

# 1) M2 运行环境（首次一次即可；--cpu 可跳过可选 CUDA pip 库）
./scripts/setup_host_env.sh
#    等价于：uv venv --python 3.12 ~/.local/share/moekoe-smart-recommend/venv
#            uv pip install numpy onnxruntime-gpu websocket-client + CUDA 13 pip 库
#            下载 audio_model.onnx 到 ~/.local/share/moekoe-smart-recommend/models/clap-htsat-unfused/

# 2) 安装/更新插件文件到 MoeKoeMusic 扩展目录
./scripts/install.sh

# 3) 重启 MoeKoeMusic（推荐；带调试端口便于烟雾测试）
moekoemusic --remote-debugging-port=9222 &

# 4) 授权本地程序（首次需要）：设置 → 插件 → 智能推荐 → 授权本地程序 engine
#    或者让烟雾脚本自动调用 setNativeHostAuthorization（授权记录持久化）
uv run --with websocket-client python3 scripts/m0_smoke.py
uv run --with websocket-client python3 scripts/m1_smoke.py
uv run --with websocket-client python3 scripts/m2_smoke.py
uv run --with websocket-client python3 scripts/m3_smoke.py

# 5) 可选：M2 风格歌单复测（200 首，QPS<=2，约 2–3 分钟）
~/.local/share/moekoe-smart-recommend/venv/bin/python scripts/m2_validate.py
```

在首页「算法推荐」区块的诊断面板中：`同步数据` 拉取喜欢/歌单/历史；`同步候选` 拉取多来源候选池；`构建特征库` 批量提取 CLAP embedding（进度、数量、设备实时显示）；`生成推荐` 固化今天 20 首快照（若有待向量化候选会先尝试补齐特征库，失败则走元数据回退）；`刷新` 重新检测。

M3 典型流程：`同步数据` → `同步候选` → `生成推荐`（内部自动补齐待嵌入候选；本机 378 首新候选已全部完成 CLAP 嵌入，最终 `874/877` 有向量、`pending=0`；`/song/url` 风控插曲见下方说明）。

## M2 已实现内容

| 项 | 实现 | 验证 |
|---|---|---|
| 运行环境 | `scripts/setup_host_env.sh`：Python 3.12 venv（`~/.local/share/moekoe-smart-recommend/venv`）+ `numpy 2.5.5` + `onnxruntime-gpu 1.32.0` + CUDA 13 pip 库（`nvidia-cublas/cudnn-cu13/cuda-runtime/cufft/curand`）+ `websocket-client`；CLAP 模型 `Xenova/clap-htsat-unfused` `onnx/audio_model.onnx`（117,528,416 B，sha256 `a1c2b43c…8957`） | `ort.preload_dlls()` 后 `CUDAExecutionProvider` 激活；无 CUDA 库时自动回退 `CPUExecutionProvider`；`MOEKOE_SMART_RECOMMEND_DEVICE=cpu` 可强制 CPU |
| 特征提取（无 PyTorch） | `clap_features.py` 按 Spike 3 的 `ClapFeatureExtractor` 参数用 numpy 复刻（slaney 64-mel、1024 FFT、480 hop、10 s/48 kHz、repeatpad）；实测与 `transformers.audio_utils` 参考实现最大差 `3.8e-6`、单条 ~0.011 s | 与 Spike 3 旧管线同音频 cosine ≈ 0.994（音频源/版本微差），不安装 PyTorch |
| 音频片段 | 插件主世界调 `/song/url`（`quality=128`，`ppage_id=356753938`，QPS ≤2），把带时效 URL 交给 host；host 用 `ffmpeg -ss <40% 处> -t 10 -i <url> -ar 48000 -ac 1 -f f32le pipe:1` 直接管道读入内存，不写临时/完整音频文件 | `embed_batch` 实测 `clip_start_ms=113904`；临时文件零落盘 |
| 批量推理 | `embed_batch`（≤16 条/批，host 内部 8 条一小批）：并发 ffmpeg 取片段（最多 12 并发）→ 批量 log-mel → ONNX `input_features [B,1,1001,64]` → `audio_embeds [B,512]` → L2 归一化（fp32 2048 B BLOB） | `m2_smoke.py` host 单测：dim=512, norm=1.0, source=`clap`, provider=CUDA（或 CPU） |
| 失败回退 | URL 缺失/ffmpeg 失败记入 `embedding_failures.attempts`，待处理队列重新排队重试；连续 3 次失败标记 `no_audio` 并移出待处理；失败不写入 embeddings，不阻断同批其他歌曲 | `m2_smoke.py`：3 次 `no_url` → attempts 1→2→3，`no_audio=1`，`pending=0` |
| SQLite schema v2 | 在 v1 基础上自动迁移新增：`embeddings(hash PK, dim, vec BLOB, source, model, model_version, metadata_hash, clip_start_ms, created_at, updated_at)`、`embedding_failures(hash PK, attempts, last_error, updated_at)`；`meta.schema_version=2` | 现有 M1 库（499 首）自动建新表；`embed_status` 计数与 SQLite 一致 |
| 构建编排 | 隔离世界按钮「构建特征库」：`embed_status` 检查环境 → 循环 `embed_pending(limit 32)` → 逐首 `kgRequestLimited('/song/url')`（与上一批 `embed_batch` 流水线重叠，隐藏 URL 限速等待）→ `embed_batch` → 刷新 `embed_status`；每 8 首落库，可中途停止/重启后续跑（剩余 pending 继续） | 全库 499 首构建完成（见验证记录）；SQLite 500 首≈1.3 s/批→实测约 6 s/批（URL QPS≤2 + 推理） |
| 诊断 UI / dataset | 徽标 M2；诊断新增「特征库」「向量构建」行、按钮「构建特征库」；显示进度/已处理/无音频/重试/设备；dataset 增加 `embedStatus/embedLoaded/embedRuntimeAvailable/embedProvider/embedDevice/embedModel/embedDim/embedTotal/embedClap/embedPending/embedFailedRetryable/embedNoaudio/embedProgress/embedError/embedLastAt` | `m2_smoke.py` 步骤 4：删 1 行 → 刷新 pending=1 → 构建恢复 clap 计数 |
| 新 RPC 方法 | `embed_status` / `embed_pending {limit}` / `embed_batch {items}`（stdio 与 HTTP 回退均可用） | host 单测 + live UI 双通道 |

### M2 RPC 方法

| 方法 | 说明 |
|---|---|
| `embed_status {}` | 返回 `runtime`（`available/deps_ok/model_present/ffmpeg/loaded/provider/active_providers/model_id/model_version/dim/device`）、`counts`（`total_songs/embedded_clap/embedded_total/pending/failed_retryable/no_audio`）、`last_embed_at`、`last_embed_provider`；不主动加载 ONNX 模型（除非已加载） |
| `embed_pending {limit≤64}` | 按 `attempts ASC`、喜欢列表顺序、hash 返回待向量化歌曲（`songs LEFT JOIN embeddings/failures`，排除已嵌入与 attempts≥3）及 `total_pending` |
| `embed_batch {items:[{hash,url,duration_ms}]}` | 校验歌曲存在；并发 ffmpeg 取片段 → CLAP 推理 → 事务写 `embeddings`、清失败记录、更新 `meta.last_embed_at/last_embed_provider`；逐条返回 `ok/error/attempts/dim/clip_start_ms`；单批 ≤16 条 |

### M2 SQLite schema v2 新增

```sql
embeddings(
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  dim INTEGER NOT NULL,                 -- 512
  vec BLOB NOT NULL,                    -- float32 little-endian, 2048 bytes, L2-normalized raw CLAP
  source TEXT NOT NULL DEFAULT 'clap',  -- 预留 metadata/热度回退
  model TEXT, model_version TEXT,
  metadata_hash TEXT,                   -- sha256(title,artist,album,duration_ms)[:32]
  clip_start_ms INTEGER,
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
)
embedding_failures(
  hash TEXT PRIMARY KEY REFERENCES songs(hash) ON DELETE CASCADE,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT, updated_at INTEGER NOT NULL
)
```

- 存**原始归一化 CLAP 向量**；M3/M2 评估做去均值（`E - mean`）再归一化（Spike 3 结论：必须去均值，Δ 0.051 → 0.144）。`source` 预留后续元数据/热度回退。
- `metadata_hash` 用于以后检测元数据变更（`embedder.metadata_hash`）；模型版本 `audio_model_fp32_v1` 便于未来换 MERT/量化模型时区分。
- 数据/模型目录：`~/.local/share/moekoe-smart-recommend/`（`recommend.db`、`venv/`、`models/clap-htsat-unfused/audio_model.onnx`）；可用 `MOEKOE_SMART_RECOMMEND_DATA_DIR`、`MOEKOE_SMART_RECOMMEND_VENV`、`MOEKOE_SMART_RECOMMEND_MODEL_DIR`、`MOEKOE_SMART_RECOMMEND_DEVICE=cpu` 覆盖。

## M3 已实现内容

| 项 | 实现 | 验证 |
|---|---|---|
| 候选池（多来源） | 隔离世界「同步候选」按 QPS≤2 顺序拉取：其他歌单 `/playlist/track/all`、`/everyday/recommend`、`/everyday/style/recommend`、`/recommend/songs`、`/ai/recommend`（种子来自 `liked_seeds`）、8 个榜单 `/rank/audio`（TOP500/飙升/内地/民谣/纯音乐/电音/摇滚/说唱先锋）；按 hash 合并去重，记录 `sources`、`groups`（榜单/推荐列表/歌单成员关系）、`best_rank`、`popularity`（榜单名次衰减 + 来源权重）；`sync_begin/chunk/commit kind='candidates'` 分块落库 `candidates` + `candidate_groups` 并把候选歌曲 upsert 进 `songs` | 本机实测：416 首唯一候选、16 个分组、新增 378 首候选歌曲（已全部补全 CLAP 嵌入）；`m3_smoke.py` 校验候选/分组 > 0 |
| 画像（多兴趣） | 全局去均值 + L2 归一化的 CLAP 向量（存原始向量，查询时按全库均值中心化）；对喜欢集合（有向量的 434 首）做球面 k-means（k-means++，cosine k-means，`K=min(8, ceil(|L|/30))`=8）；簇标签用元数据启发式（多数语种 + 占比 ≥25% 的主导歌手，如「国语 · 周杰伦」「英语系」「纯音乐」；未下载 500 MB 文本塔）；簇权重 `π_j` = 0.05 先验 + 簇内衰减频率和（14 天半衰期，来自 `plays` + `history` 的 `pc/ot` 冷启动伪频率） | 快照 profile：k=8、seed_count=434、簇权重归一、标签正常 |
| 打分公式 | `S = 0.35·sim + 0.20·f + 0.15·co + 0.10·pop + 0.10·ex − 0.05·sk − 0.05·rep`。`sim=max_j π_j·cos(v,μ_j)` 归一化（无 CLAP 向量者用元数据回退：各簇语种/风格/歌手分布匹配，置信折扣 0.70）；`f`=衰减频率+历史伪频率归一；`co`=候选分组+喜欢组 `Σ1/|g|` 归一；`pop`=来源热度归一；`sk`=近 30 天跳过率；`rep`=近 7 天同曲播放≥3 次置 1 | `m3_smoke.py` 校验得分/理由/约束；当前快照 875 首参与打分 |
| 硬过滤与约束 | 时长为空或 90–600 s 外剔除；同 hash 去重；探索曲排除喜欢/历史/近 30 天播放；MMR 选择与探索均执行同歌手≤2、同专辑≤1、同簇≤8（极小 K 时簇上限放宽到 `max(8, ceil(20/K))` 以保 20 首） | 实时库副本按 m3-v2 重算：艺术家约束满足（林俊杰 2、周杰伦 2、许嵩 2、耳朵不打样 2，共 16 位不同艺术家/组合）；簇分布 c5=6、c2=5、c0=4、其余各 1 |
| 熟悉 5（MMR） | `argmax [0.7·rel_norm(s) − 0.3·max cos(v_s, v_t)]` 贪心选 5；`rel_norm` 为综合得分 min-max 归一；MMR 后用 `centroid·v` 记录簇内相似 | 实时库副本按 m3-v2 重算：5 首熟悉全部为 CLAP 向量（`src=clap`），整榜 intra-list 余弦 **0.0788**（<0.55 目标），多样性 **0.9212**（≥0.45） |
| 探索 15（Thompson） | 每簇 `Beta(1+完播, 1+跳过)` 从 `plays` 统计（无播放时均匀先验），按种子 `seed` 采样排序；优先不同簇各取 1 首，不足 15 个时按 `0.5·theta + 簇内相似度` 安全补齐；无 CLAP 向量候选可用元数据回退（`src=metadata`） | 实时库副本按 m3-v2 重算：15 首探索均为未喜欢/未历史歌曲（`m3_smoke.py` 校验）、全部 `src=clap`、覆盖全部 8 个簇（c5=6、c2=5、c0=4、其余各 1） |
| 每日快照与理由 | `snapshots(date PK, generated_at, algorithm, seed, payload)`；`recommend_build {force, seed}` 当天有快照默认返回缓存（`cached=true`），`force=true` 用新随机种子重算覆盖；算法版本 `m3-v2`（旧版本快照自动失效重建）；payload 含 20 项（位置/标题/歌手/专辑/封面/时长/探索标记/簇/相似度/得分/理由）与 profile/stats；每卡理由按模板：循环种子歌 / 收藏过歌手 / 歌单共现 / 同簇风格 / 探索提示 | 实时库副本按 m3-v2 重算：快照 8716 B（≤12 KB）；seed=20261215；`m3_smoke.py`：缓存二次调用 `generated_at` 不变，force seed=54321 重建成功 |
| 最小列表 UI（M3） | 区块徽标 M3；有快照时占位区渲染 20 行紧凑列表（编号、歌名-歌手、理由、探索「新」角标），无快照保留占位说明；诊断面板新增「候选池」「推荐快照」行与「同步候选 / 生成推荐」按钮；dataset 增加 `candStatus/candCount/candGroups/recommendStatus/snapDate/snapItems/snapFamiliar/snapExplore/snapDiversity/snapCosine/snapCandidates/snapClusters/snapArtists/snapSeed` | `m3_smoke.py`：UI 期望渲染 20 行（15 explore、badge M3），点击「生成推荐」缓存命中 |

### M3 SQLite schema v3 新增

```sql
candidates(hash PK REFERENCES songs, sources TEXT, source_best_rank INTEGER,
           popularity REAL, synced_at INTEGER)
candidate_groups(group_key, hash REFERENCES songs, position INTEGER, PRIMARY KEY(group_key, hash))
snapshots(date PK, generated_at INTEGER, algorithm TEXT, seed INTEGER, payload TEXT)
```

### M3 RPC 方法

| 方法 | 说明 |
|---|---|
| `playlist_seeds {limit≤20}` | 返回非「我喜欢」且 `m_count>0` 的用户歌单（候选取种） |
| `liked_seeds {limit≤20}` | 返回喜欢列表前 N 首含 `mixsongid` 的歌曲（`/ai/recommend` 种子） |
| `recommend_info {}` | 候选/分组/喜欢/embedding/播放计数 + 最新快照摘要（date/generated_at/seed/items_count/stats/profile） |
| `get_snapshot {date?}` | 返回指定日期或最新快照完整 payload + meta |
| `recommend_build {force?, seed?}` | 运行 M3 推荐器并落库；当天缓存优先，`force` 重算 |
| `sync_* kind='candidates'` | 分块上传候选池快照（替换 `candidates`/`candidate_groups`，upsert `songs`） |

### M3 实测结果（本机 2026-12-15，最终态）

- 候选池：`candidates=416`、`candidate_groups=16`；参与打分 `candidates_scored=875`（候选 ∪ 喜欢 ∪ 历史，时长过滤后）。
- 特征库：`songs=877`（499 原有 + 378 新候选）、`embeddings_clap=874`、`pending=0`、`no_audio=3`（仅原有的 3 首林俊杰曲目）；候选歌曲已全部补嵌入成功（CUDA）。
- 画像：`K=8`，喜欢种子 434 首；簇标签：英语系 ×1、国语·周杰伦 ×3、国语系 ×3、纯音乐 ×1。
- 快照（当前实时库副本按 `m3-v2` 重算）：日期 `2026-12-15`、seed `20261215`、大小 `8716 B`、`5 熟悉 + 15 探索`、16 位不同艺术家/组合、平均余弦 `0.0788`、多样性 `0.9212`；20 首全部 `src=clap`。
- 约束：同歌手最多 2（林俊杰 2、周杰伦 2、许嵩 2、耳朵不打样 2）、同专辑最多 1、同簇实际最多 6（c5=6、c2=5、c0=4、其余各 1；上限 8）。
- 理由示例：`因为你在循环《...》`、`新风格试探：国语系（可跳过）`；`m3_smoke.py` 单测（临时 DB 合成 512-d 向量）覆盖 20 首/约束/缓存/force/12KB。

> **`/song/url` 风控插曲（已恢复并修复）**：M3 同步候选后第一次批量补嵌入 378 首新候选时，酷狗 `/song/url` 曾返回 `HTTP 502 / errcode 20028「本次请求需要验证」`（`/song/url/new`、`/song/url/auth` 同时被拦，`/privilege/lite` 正常）。当时插件未识别该错误，把 378 首误记成 `no audio url` 并重试到 3 次；已修复并清理误记失败行（恢复待处理），随后风控解除后 UI「构建特征库」将 378 首全部嵌入成功（`874/877`，1 次重试后成功，最终 `pending=0`）。修复保留：`fetchBatchUrls` 遇到 `502/20028 或 验证/风控/频繁` 会抛错中止本轮嵌入，不再消耗 `no_audio` 次数；`startRecommendBuild` 在补嵌入失败时继续用 M3 **元数据回退**生成快照（不阻塞出推荐）。风控解除后已用 `recommend_build {force:true}` 重算快照，20 首全部升级为 CLAP 向量。

## M0 / M1 已实现内容（摘要）

- **注入与指纹门禁**：MAIN world `document_start` + isolated `document_idle`；匹配 `file:///*/app.asar/dist/index.html*` 等路径，排除 `#lyrics`；入口 bundle SHA-256 门禁（当前 1.7.3 `3ea79a95…2d48` → matched；已登记 1.7.2 `5a10f849…`、1.7.3 `fbf01072…`），未知打包构建 `gate.playback=false`。
- **环境诊断**：`kugouapi` 可用、`PlayerControl.exposed` 11 项、DOM dataset / 诊断面板实时显示。
- **nativeHost 双通道**：bridge（`electronAPI.nativeHost`）优先，Electron 42.11.18 偶发 extension 页面无 preload 时 SW 回退 `POST http://127.0.0.1:47610/rpc`（token + Origin 校验）；宿主仍由 MoeKoeMusic nativeHostManager 授权/启动/停止。stdio JSON Lines 协议完整可用（≤64 KB）。
- **M1 数据同步**：`/user/playlist`、`/playlist/track/all`（pagesize 100）、`/user/history`（API 各页重复返回同一批 100 首，按 `mxid` 去重并最多 3 页提前停止）；全局 QPS≤2；`sync_begin/chunk/commit/abort` 分块（≤28 KB/块）落库。
- **M1 播放日志**：media hook（`el.src` 优先识别新音源）→ 隔离世界会话累加（`playing` 期间实际时长，单段上限 15 s）→ `pause/ended/切换/error` 收尾 → `ingest_play`（`event_id` 幂等、`skipped/completed` host 计算、4 h 内 `repeat_index`）。
- **M1 真实库**：`songs=499, liked_songs=437, playlists=6, history_entries=100`（「我喜欢」接口 `m_count=438`，hash 去重 437）。

## 验证记录（本机 1.7.3）

### M0 / M1

`m0_smoke.py` 与 `m1_smoke.py` 均 ALL PASS（详见前次记录；M1 单测覆盖 chunk sync / ingest_play skip/complete/repeat/dedupe；live 2.6 s 播放→暂停落库 `ms_played≈2605`）。

### M2

- **全库构建（本机真实库）**：`songs=499` → `embedded_clap=496`、`no_audio=3`（3 首林俊杰曲目 `/song/url` 无可用 URL，重试 3 次后标记）、`pending=0`；`provider=CUDA`（`CUDAExecutionProvider` 激活，失败自动回退 CPU）；每首 512-d float32、2048 B、L2 范数 1.0。
  - 3 首无音频：`林俊杰 - 关键词`、`林俊杰 - 黑夜问白天`、`林俊杰 - 交换余生`（`last_error='no audio url'`，attempts=3）。
  - 构建耗时：首次 104 首约 12 s/批（8 首/批），优化为 URL 流水线重叠 + host 12 并发 ffmpeg 后约 6–7 s/批；中途停顿/重启后可继续（按 pending 续跑）。
- **`scripts/m2_smoke.py`：ALL PASS**（host 单测 + live SQLite + UI 重建环回）：
  - host 单测（临时 DB，真实 URL）：`provider=CUDA`，`clip_start_ms=128198`，`vector_norm=1.0`，3 次 `no_url` 重试 `attempts=[1,2,3]` → `no_audio=1`、`pending=0`。
  - live：`counts={'total_songs': 499, 'embedded_clap': 496, 'embedded_total': 496, 'pending': 0, 'failed_retryable': 0, 'no_audio': 3}`；样例 `JVKE - her` dim=512 norm=1.0 clip_start_ms=68723。
  - UI 重建环回：删除 1 条 embedding → 刷新贡献 pending=1 → 点击「构建特征库」→ 恢复 `clap=496, pending=0, provider=CUDA, norm=1.0`。
- **5 个风格歌单复测：PASS**（见 `M2_VALIDATION.md` / `spikes/m2_validation.json`）：200 首（流行/电子/民谣/摇滚/说唱 各 40）；去均值后 **Δ=0.2663**（原始 0.0730），LOO 1-NN **59.0%**（随机 20%），silhouette **0.0848**，邻域纯度@10 **0.563**；无需升级 MERT。
- 相关文件：`plugin/nativehost/{embedder.py,clap_features.py,host.py}`、`scripts/{setup_host_env.sh,m2_smoke.py,m2_validate.py}`、`M2_VALIDATION.md`。

### M3

`scripts/m3_smoke.py` 的 host 单测已按新配置（5 熟悉 + 15 探索）重跑通过；live/UI 端到端测试需先 `scripts/install.sh` + 重启 MoeKoeMusic 并重新生成快照后执行：

```
[1/4] recommender unit test (temp DB, synthetic vectors) ...
      PASS 20 items (5+15), constraints ok, cosine=0.005 diversity=0.995 size=9382B
           cache hit on 2nd call=True, force seed=54321 size=9375B
```

- M3 实时库（切换前记录）：`songs=877`（499 原有 + 378 新候选）、`candidates=416`、`candidate_groups=16`、`embeddings_clap=874`、`pending=0`、`no_audio=3`。旧 `m3-v1` 快照（10929 B，20 熟悉 + 5 探索）在新 host 下会被过滤，生成推荐会重建 `m3-v2` 20 首快照（实时库副本重算为 8716 B，5 熟悉 + 15 探索）。
- 烟雾测试记录：`m0_smoke.py`、`m1_smoke.py`、`m2_smoke.py` 此前 ALL PASS（`counts={'total_songs': 877, 'embedded_clap': 874, 'embedded_total': 874, 'pending': 0, 'failed_retryable': 0, 'no_audio': 3}`）；`m3_smoke.py` 完整 live/UI 部分待更新插件后重跑。

## M4 待办（下一步）

1. **卡片式 UI**：20 首卡片网格（封面、歌名、歌手、时长、探索「新」角标、一句理由 tooltip/副标题），替换 M3 的最小文字列表；保留 `/Queen` 等页面路由切换挂载稳定性。
2. **播放与反馈**：点击卡片经 `PlayerControl.exposed.addSongToQueue` 播放（需用户手势 + 指纹门禁，写入 `source='smart'` + `reason_id`）；「跳过/不感兴趣/屏蔽歌手」写入 `feedback` 表（黑名单 + 权重影响）；播放会话 `source` 从 `unknown` 改为 `smart`。
3. **换一批**：`recommend_build {force:true, seed:...}` + 未曝光过滤；今日快照局部探索位跳过补位（Beta 失败计数 +1，即时补 1 首）。
4. **理由完善**：结合 `plays`/`history` 种子歌最近循环；`feedback` 黑名单过滤；探索位跳过反馈。
5. **可观测性**：快照历史列表、生成失败回退最近快照提示「今日使用缓存」。
