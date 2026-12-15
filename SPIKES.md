# Spike 1–4 验证结果（加 Spike 5 播放日志钩子）

- 日期：2026-12-15
- 环境：MoeKoeMusic 1.7.2（`moekoemusic-bin`，electron 42.11.18，Wayland 原生），账号已登录（userid 2090246772），i7-13650HX / RTX 4060 / 23 GB
- 方法：以 `--remote-debugging-port=9222` 启动客户端，用 CDP（`Runtime.evaluate` 在页面主世界执行）实测；脚本与脱敏结果在 `spikes/`
- 结论速览：

| Spike | 结论 | 关键数字 / 证据 |
|---|---|---|
| 1 主世界 `kugouapi` | **通过** | `window.kugouapi` 存在且 frozen（仅 `request`/`getDevice`/`generateNewDevice`）；`/user/playlist`、`/playlist/track/all`、`/user/history`、`/privilege/lite`（批量）、`/song/url`、`/rank/list`、`/rank/audio` 全部实测可用 |
| 2 流覆盖率 | **通过** | 299/299 = **100%** 拿到完整 128 kbps mp3 流；平均 3.43 MB/首；URL HEAD 200，支持 Range（206） |
| 3 CLAP 区分度 | **有条件通过** | 原始余弦 Δ=**0.0506**（< 0.1，不达标）；**去均值后 Δ=0.1441**（≥ 0.1，达标）；1-NN 准确率 54.8%（随机 20%）。结论：必须做 embedding 去均值；榜单噪声大，需在 M2 用自选歌单复测 |
| 4 播放路由 | **主路失败 / 兜底通过** | `#/share/?hash=` 在 Electron 下直接 `return`（`if (window.electron) return;`）→ 无效；`PlayerControl.exposed.addSongToQueue(hash,name,img,author)` 有效，但**需要用户手势**且是私有 API（需版本适配） |
| 5（附加）播放日志钩子 | **通过** | `document_start` 在主世界 patch `HTMLMediaElement.prototype.play/pause` + 包装 `window.Audio`，成功抓到 `play()/waiting/playing/pause` 及 `currentTime/duration` |

---

## Spike 1：主世界 `kugouapi`

### 事实

- `'kugouapi' in window === true`，`Object.isFrozen(window.kugouapi) === true`，键仅 `request`、`getDevice`、`generateNewDevice`。冻结不影响调用，只能调用 `request(path, { params, headers })`。
- **必须自带登录态**：请求头格式与渲染层一致

  ```
  Authorization: token=<token>;userid=<userid>;t1=<t1>;dfid=<dfid>;KUGOU_API_MID=...;KUGOU_API_GUID=...;KUGOU_API_DEV=...;KUGOU_API_MAC=...
  ```

  数据源是 `localStorage['MoeData']`（`UserInfo.{token,userid,t1}` + `Device.dfid` 等），主世界可读。
- 响应统一为 `{ status, body, headers }`，`body` 即接口 JSON。

### 实测端点与返回结构

| 端点（客户端路径） | 参数 | 返回（实测） |
|---|---|---|
| `/user/playlist` | `page, pagesize` | `body.data.info[]`：6 个歌单。**我喜欢** = `collection_3_2090246772_2_0`，`m_count=436`；默认收藏 0；收藏歌单 12×2；自建 10×2 |
| `/playlist/track/all` | `id=<gid>, page, pagesize` | `body.data.songs[]`（40/页）；字段含 `hash, name, singername, timelen, bpm, language, tagmap{genre0}, privilege, singerinfo, relate_goods[]`、`count=436` |
| `/user/history` | `page, pagesize` | `body.data.songs[100]`，每条 `{mxid, ot(时间戳), pc(播放次数 1..27), info{name, singername, hash, timelen, bitrate, album_id, mixsongid, privilege, ...}}`，`has_more=1` |
| `/privilege/lite` | `hash=h1,h2`（**逗号批量可用**） | `body.data[]`，每条含 `privilege, pay_type, price, quality, status, ...` |
| `/song/url` | `hash, quality:'128', ppage_id:'356753938'` | **`body` 直接是对象**（不是 `body.data`）：`{url:[], backupUrl:[], bitRate:128000, fileSize, timeLength, extName:'mp3', status:1, priv_status:1, q, hash_token_query, ...}` |
| `/rank/list` | — | `body.data.info[]`：55 个榜单（`rankid, rankname`） |
| `/rank/audio` | `rankid, page, pagesize=40` | `body.data.songlist[]`；`hash` 在 `audio_info.hash_128`（高品为 `hash_320`），歌名 `songname`，歌手 `author_name` |
| `/playlist/tags` | — | 可用（未深入打样） |

### 坑

1. `/song/url` 的 `url` 带时效 token（`time=YYYYMMDDHHMM`），**要播/要下时再取**，不能长期缓存。
2. 排行榜条目字段层级与歌单条目不同（`audio_info.hash_128` vs 顶层 `hash`）。
3. `MoeData` 里通常只有 `token/userid/dfid`，没有 `t1`；拼头时缺项跳过即可。

---

## Spike 2：流覆盖率

- 候选池：6 个榜单各 40 首（TOP500、飙升、内地、民谣、纯音乐、电音）+ 我喜欢 60 首，去重后 299 首。
- 逐首 `/song/url`（`quality=128`，间隔 ~120 ms，串行）：**299/299 成功**（`http=200, body.status=1, url 非空`），`priv_status=1`。

| 指标 | 值 |
|---|---|
| 成功率 | 299 / 299（100%） |
| 码率 | 128 kbps（`bitRate≈128000`） |
| 格式 | mp3（299/299） |
| 单曲完整文件大小 | 平均 3.43 MB（min 1.52 / max 8.34） |
| 抽样 URL 可达性 | `HEAD` 200 `audio/mpeg`，`Content-Length` 与 `fileSize` 一致；`Range: bytes=1000-1999` → 206 |
| 取 URL 耗时 | ~0.3 s/首（串行含 120 ms 间隔） |

**注意**：测试账号为登录态（且多数曲目 `privilege=10`，疑似带 VIP 权益）；未登录或普通账号的覆盖率未测。建库上限按 2000 首预留没问题，单曲下载量按 10 s 片段（CLAP 窗口）≈ 0.16 MB（128 kbps）或整段 3.4 MB 估算。

---

## Spike 3：CLAP 区分度

### 方法

- 模型：`Xenova/clap-htsat-unfused` 的 **audio 塔 ONNX**（`audio_model.onnx`，117.5 MB，fp32；输入 `input_features [B,1,1001,64]`，输出 `audio_embeds [B,512]`），onnxruntime CPU；特征用 `transformers.ClapFeatureExtractor`（48 kHz 单声道，10 s 窗口，64-mel）。
- 数据：5 个榜单各取 40 首（民谣、电音、摇滚、说唱先锋、纯音乐），共 **199 首**（纯音乐榜 39 首去重后）。
- 每首用 ffmpeg 从流中段（约 40% 处）截 **10 s**（48 kHz 单声道 wav），6 并发下载，耗时 59 s，全部成功。
- 推理：批大小 8，199 条（含特征提取）共 **19 s**（i7-13650HX CPU，约 0.1 s/首）。
- 指标：同组（同榜）内两两余弦均值 vs 跨组余弦均值；留一 1-NN 所属榜准确率（随机基线 20%）。

### 结果

| 处理 | within 均值 | cross 均值 | Δ = within − cross | LOO 1-NN |
|---|---|---|---|---|
| 原始 embedding 余弦 | 0.6573 | 0.6067 | **0.0506**（< 0.1 ✗） | 50.8% |
| **去均值后再归一化** | 0.1121 | −0.0320 | **0.1441**（≥ 0.1 ✓） | **54.8%** |
| z-score 每维 | 0.1050 | −0.0302 | 0.1352 | 53.8% |
| 白化（PCA k=16/32/64） | — | — | 0.112 / 0.062 / 0.031 | 53.3 / 52.8 / 56.3% |

去均值后分组明细：

| 榜单 | n | within | cross |
|---|---|---|---|
| 民谣榜 | 40 | 0.1719 | −0.0367 |
| 纯音乐榜 | 39 | 0.1280 | −0.0287 |
| 摇滚榜 | 40 | 0.1154 | −0.0300 |
| 电音榜 | 40 | 0.0973 | −0.0377 |
| 说唱先锋榜 | 40 | 0.0489 | −0.0268 |

### 解读与决定

1. **原始 CLAP 余弦有很强的公共分量**（跨组 0.61），直接把原始余弦当相似度会“人人都像”；**去均值是必需步骤**，不是可选优化。
2. 去均值后通过文档门槛（0.144 ≥ 0.1），但 1-NN 只有 54.8%——信号存在但中等。
3. 用的“5 个歌单”是**榜单**不是精选风格歌单（说唱先锋榜内混了流行说唱/旋律说唱/不同年代，within 仅 0.049），这低估了细化风格上的表现；同时也不应高估。
4. **决定**：按文档门槛算“有条件通过”，进入实现；M2 建库后必须用你自选的 5 个风格歌单（各 40 首）复测同一指标（脚本 `spikes/embed_clap.py` 可直接复用），并加一项 silhouette / 邻域纯度；若仍 < 0.1，升级为 MERT 音频塔（文本塔仍用 CLAP 打标签）。
5. 顺带发现：歌曲元数据里有 `bpm`、`language`、`tagmap.genre0` 可直接当额外特征（零成本），不要浪费。

---

## Spike 4：播放触发

### 主路 `#/share/?hash=<hash>`：失败

- 源码：`src/views/Home.vue` `handleShareRoute()` 第一行 `if (window.electron) return;`，后端化后该路由仅在 Web 版/分享页生效。
- 运行时确认：`'electron' in window === true`（preload 注入 `{ipcRenderer, platform}`）。
- 实测：主世界改 `location.hash='#/share/?hash=<hash>'` 后 7 s，无播放、`current_song` 不变（且 DOM 里没有 `<audio>` 元素，因为播放器用 `new Audio()` 离屏创建）。
- **结论**：文档第 2.4 节“公开分享路由采用”作废，改为兜底方案作为唯一方案。

### 兜底 `PlayerControl.exposed.addSongToQueue`：通过

- 从 `#app.__vue_app__._vnode` 遍历活动组件树，找到 `__name === 'PlayerControl'` 的组件，取 `.exposed`。
- `exposed` 键（1.7.2 实测）：

  ```
  playing, pause, addSongToQueue, addLocalMusicToQueue, addLocalPlaylistToQueue,
  getPlaylistAllSongs, addPlaylistToQueue, addToNext, addCloudMusicToQueue,
  addCloudPlaylistToQueue, currentSong
  ```

- 调用 `addSongToQueue(hash, name, '', author)` → 返回 `{song}`，立即播放并更新 `current_song`（localStorage）。
- **用户手势是硬要求**：无手势调用时 `playing` 保持 `false`（Chromium autoplay 策略拦截）；`Runtime.evaluate` 带 `userGesture: true`（等价于真实点击）后：

  | 检查 | 结果 |
  |---|---|
  | `exposed.playing` | 持续 `true` 6 s |
  | PipeWire `sink-inputs` | 1（有真实音频流） |
  | 播放器 DOM | 显示《蓝莲花》 |
  | `current_song` localStorage | 更新为目标歌曲 |
  | `exposed.pause()` | 停止，`playing=false` |
  | `navigator.mediaSession.playbackState` | 始终 `none`（**应用不更新它，不能当播放状态信号**） |

- **代价**：这是私有对象 + 具体构建的内部结构。在架插件 `moekoe-multi-playlist` 的做法是锁定入口 bundle 文件名 + SHA-256 指纹 + 版本适配器；我们照做（`PlayerControl` 组件名、`exposed` 方法形状、`#app` 根）。升级 = 指纹不匹配 → 禁用播放按钮并提示，而不是静默坏掉。

---

## Spike 5（附加，因 Spike 4 暴露的问题）：播放日志钩子

- 问题：播放器用 `new Audio()` 离屏创建，DOM 里没有 `<audio>`，插件无法用 `querySelector` 监听。
- 方案：插件 `content_scripts` 设 `"world": "MAIN", "run_at": "document_start"`，在页面 JS 执行前 patch `HTMLMediaElement.prototype.play/pause` 并包装 `window.Audio`，绑定 `playing/pause/ended/waiting/error`。
- 实测（CDP `Page.addScriptToEvaluateOnNewDocument` 等价于 document_start 注入）：刷新后钩子生效，播放《蓝莲花》抓到：

  ```json
  {"ev":"play()","ct":0,"dur":null,"paused":true}
  {"ev":"waiting"}
  {"ev":"playing","ct":0,"dur":270.5,"paused":false}
  {"ev":"pause()","ct":3.92,"dur":270.5,"paused":false}
  {"ev":"pause","ct":3.92,"dur":270.5,"paused":true}
  ```

  每条带 `t, ev, src, currentTime, duration, paused`——足够算完成率、跳过判定、循环次数。
- 结论：设计文档 3.2 的日志采集方案可行；`run_at` 必须是 `document_start`（晚于应用创建 `Audio` 就抓不到实例，只能抓到 `play` 调用时机）。

---

## 对设计文档的影响（已同步修改 `DESIGN.md`）

1. §2.4：分享路由标记失效；`PlayerControl.exposed` 成为唯一播放路径，M0 增加“构建指纹门禁 + 版本适配”任务。
2. §3.2：确认 hooks 走 `document_start` MAIN 世界；补充 `mediaSession` 不可用。
3. §3.3：CLAP 窗口用 10 s；建库流程与耗时按 Spike 3 实测更新。
4. §5：新增“embedding 必须去均值”要求；补充元数据特征（bpm/language/tagmap）可用。
5. §13：Spike 1/2/4 已完成结论、Spike 3 附复测条件、Spike 5 新增。

## 产物

`spikes/` 下：`cdp.py`、`kg.js`（主世界调用脚手架）、`spike2b.py`、`spike3_collect.py`、`dl_clips.py`、`embed_clap.py`、`spike4d.py`、`spike5_log_hook.py`；结果 `spike2_results.json`（已去掉时效 URL）、`spike3_items.json`、`spike3_kept.json`、`spike3_results.json`、`spike4_results.json`、`spike5_log_hook.json`。

> 脚本里的路径是当时的 `/tmp/spike/...`；模型与音频片段未入库（ONNX 117 MB、199 段 wav 共 183 MB）。
