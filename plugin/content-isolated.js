// MoeKoe 智能推荐 — isolated world content script (run_at: document_idle)
// M0: mounts the homepage "算法推荐" section placeholder (Shadow DOM), talks to the
//     MAIN world script via window.postMessage, and pings the nativeHost via the SW.
// M1: kugouapi data sync (liked songs / playlists / history -> SQLite) and playback
//     session tracking (media hook events -> ingest_play).
(() => {
  'use strict';

  const CHANNEL = 'moekoe-smart-recommend';
  const TAG = 'moekoe-smart-recommend';
  const PING_INTERVAL_MS = 12000;
  const KG_MIN_INTERVAL_MS = 550; // global QPS <= 2
  const MAX_UPLOAD_CHUNK_BYTES = 28000; // keep stdio JSON <= 64 KB
  const MAX_HISTORY_PAGES = 3;
  const PLAYBACK_MIN_MS = 1000;

  if (window.top !== window) return;

  const loc = window.location;

  function isEligiblePage() {
    if (loc.protocol === 'file:') {
      return /\/dist\/index\.html$/.test(loc.pathname) && loc.pathname.includes('app.asar');
    }
    if (loc.protocol === 'http:') {
      return loc.hostname === '127.0.0.1' || loc.hostname === 'localhost';
    }
    return false;
  }

  function isLyricsWindow() {
    const hash = typeof loc.hash === 'string' ? loc.hash : '';
    const route = hash.replace(/^#\/?/, '').split(/[?/]/)[0].trim().toLowerCase();
    return route === 'lyrics';
  }

  function isHomeRoute() {
    const hash = typeof loc.hash === 'string' ? loc.hash : '';
    const route = hash.replace(/^#\/?/, '').split(/[?/]/)[0].trim().toLowerCase();
    return route === '' || route === 'index';
  }

  if (!isEligiblePage() || isLyricsWindow()) return;
  if (document.querySelector(TAG)) return;

  // ---------------------------------------------------------------------------
  // State
  // ---------------------------------------------------------------------------
  const state = {
    mounted: false,
    capability: null,
    host: {
      status: 'checking', // checking | online | offline
      latencyMs: null,
      version: null,
      error: null,
      checkedAt: null,
      pings: 0,
    },
    media: { events: 0, last: null },
    data: {
      loaded: false,
      status: 'idle', // idle | syncing | done | error
      progress: null, // { label, current, total }
      lastError: null,
      counts: {
        songs: 0,
        liked_songs: 0,
        playlists: 0,
        history_entries: 0,
        plays: 0,
      },
      lastSync: {},
      lastPlayAt: null,
    },
    embed: {
      loaded: false,
      status: 'idle', // idle | building | done | error
      progress: { done: 0, total: 0, label: '' },
      counts: {
        total_songs: 0,
        embedded_clap: 0,
        embedded_total: 0,
        pending: 0,
        failed_retryable: 0,
        no_audio: 0,
      },
      runtime: {
        available: false,
        deps_ok: false,
        model_present: false,
        ffmpeg: false,
        model_id: 'Xenova/clap-htsat-unfused',
        model_version: 'audio_model_fp32_v1',
        dim: 512,
        device: 'auto',
        loaded: false,
        provider: null,
        active_providers: [],
        error: null,
      },
      lastEmbedAt: null,
      lastError: null,
    },
    candidates: {
      status: 'idle', // idle | syncing | done | error
      message: '',
      lastError: null,
      count: 0,
      groups: 0,
    },
    recommend: {
      status: 'idle', // idle | building | done | error
      lastError: null,
      loaded: false,
      snapshot: null,
      meta: null,
      summary: null,
      counts: { candidates: 0, candidate_groups: 0, songs: 0, liked_songs: 0, embeddings_clap: 0, plays: 0 },
      lastRecommendAt: null,
    },
  };

  const playback = {
    session: null,
    pending: [],
    sending: false,
    lastResult: null,
    lastError: null,
  };

  let hostCheckInFlight = false;
  let statusRefreshInFlight = false;
  let embedStatusInFlight = false;
  let embedStatusLoadedOnce = false;
  let recommendStateInFlight = false;
  let recommendStateLoadedOnce = false;
  let syncPromise = null;
  let embedBuildPromise = null;
  let candidateSyncPromise = null;
  let recommendBuildPromise = null;
  let autoSyncTried = false;
  let capRetries = 0;
  let capRetryTimer = null;

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function cleanStr(value) {
    if (value == null) return null;
    const text = String(value).trim();
    return text || null;
  }

  function toInt(value) {
    if (value == null || value === '' || typeof value === 'boolean') return null;
    const num = Number(value);
    return Number.isFinite(num) ? Math.trunc(num) : null;
  }

  function upperHash(value) {
    const text = cleanStr(value);
    return text ? text.toUpperCase() : null;
  }

  // ---------------------------------------------------------------------------
  // MAIN world bridge
  // ---------------------------------------------------------------------------
  function postToMain(type, payload) {
    try {
      window.postMessage({ source: CHANNEL, dir: 'iso->main', type, payload }, '*');
    } catch (_) {
      // ignore
    }
  }

  function requestCapability() {
    postToMain('get-capability', { ts: Date.now() });
  }

  const pendingKg = new Map();
  let kgSeq = 0;

  function kgRequest(path, params, timeoutMs) {
    return new Promise((resolve, reject) => {
      const id = `kg-${++kgSeq}`;
      const timer = setTimeout(() => {
        pendingKg.delete(id);
        reject(new Error(`kugouapi 请求超时：${path}`));
      }, timeoutMs || 20000);
      pendingKg.set(id, { resolve, reject, timer });
      postToMain('kg-request', { id, path, params: params || {} });
    });
  }

  let lastKgCallAt = 0;

  async function kgRequestLimited(path, params) {
    const wait = Math.max(0, lastKgCallAt + KG_MIN_INTERVAL_MS - Date.now());
    if (wait > 0) await sleep(wait);
    lastKgCallAt = Date.now();
    return kgRequest(path, params);
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || data.source !== CHANNEL || data.dir !== 'main->iso') return;

    if (data.type === 'main-ready') {
      requestCapability();
    } else if (data.type === 'capability') {
      state.capability = data.payload;
      if (
        state.mounted &&
        state.capability &&
        !(state.capability.playerControl && state.capability.playerControl.found) &&
        capRetries < 5
      ) {
        capRetries += 1;
        clearTimeout(capRetryTimer);
        capRetryTimer = setTimeout(() => {
          if (state.mounted) requestCapability();
        }, 1500);
      }
      render();
    } else if (data.type === 'kg-response') {
      const payload = data.payload || {};
      const pending = pendingKg.get(payload.id);
      if (!pending) return;
      pendingKg.delete(payload.id);
      clearTimeout(pending.timer);
      if (payload.ok) pending.resolve(payload.result);
      else pending.reject(new Error(payload.error || 'kugouapi 请求失败'));
    } else if (data.type === 'media-event') {
      state.media.events += 1;
      state.media.last = data.payload || null;
      handlePlaybackEvent(data.payload || {});
      render();
    }
  });

  // ---------------------------------------------------------------------------
  // nativeHost RPC (SW -> bridge/HTTP fallback -> Python host)
  // ---------------------------------------------------------------------------
  async function hostRpc(method, params, timeoutMs) {
    if (!chrome || !chrome.runtime || !chrome.runtime.id) {
      throw new Error('插件上下文已失效，请刷新页面');
    }
    const response = await chrome.runtime.sendMessage({
      type: 'host:request',
      method,
      params: params || {},
      timeoutMs: timeoutMs || 10000,
    });
    if (response && response.ok === true) return response.result;
    const error = (response && response.error) || { code: 'unknown', message: '未知错误' };
    throw new Error(error.message || error.code || '本地引擎错误');
  }

  async function checkHost(reason) {
    if (hostCheckInFlight) return;
    hostCheckInFlight = true;
    const started = performance.now();
    const wasOnline = state.host.status === 'online';
    if (!wasOnline) {
      state.host.status = 'checking';
      state.host.error = null;
    }
    render();

    let response = null;
    let transportError = null;
    try {
      if (!chrome || !chrome.runtime || !chrome.runtime.id) {
        throw new Error('插件上下文已失效，请刷新页面');
      }
      response = await chrome.runtime.sendMessage({
        type: 'host:request',
        method: 'ping',
        params: { client: 'home-section', reason: reason || 'auto', ts: Date.now() },
        timeoutMs: 6000,
      });
    } catch (err) {
      transportError = String((err && err.message) || err);
    }

    const rtt = Math.max(0, Math.round(performance.now() - started));
    const online = !transportError && response && response.ok && response.result && response.result.pong;
    if (online) {
      state.host = {
        status: 'online',
        latencyMs: rtt,
        version: response.result.host_version || null,
        error: null,
        checkedAt: Date.now(),
        pings: state.host.pings + 1,
      };
    } else {
      const error = transportError
        ? { code: 'transport', message: transportError }
        : (response && response.error) || { code: 'unknown', message: '未知错误' };
      state.host = {
        status: 'offline',
        latencyMs: null,
        version: state.host.version,
        error: error.message || error.code || '离线',
        checkedAt: Date.now(),
        pings: state.host.pings,
      };
    }
    hostCheckInFlight = false;
    render();

    if (online) {
      onHostOnline();
    }
  }

  function onHostOnline() {
    flushPlays();
    refreshDataStatus()
      .then(() => maybeAutoSync())
      .catch(() => {});
    if (!embedStatusLoadedOnce) {
      embedStatusLoadedOnce = true;
      refreshEmbedStatus().catch(() => {});
    }
    if (!recommendStateLoadedOnce) {
      recommendStateLoadedOnce = true;
      refreshRecommendState().catch(() => {});
    }
  }

  // ---------------------------------------------------------------------------
  // Data status + sync (M1): /user/playlist, /playlist/track/all, /user/history
  // ---------------------------------------------------------------------------
  function applyHostStatus(status) {
    if (!status || typeof status !== 'object') return;
    const counts = status.counts || {};
    state.data.counts = {
      songs: Number(counts.songs) || 0,
      liked_songs: Number(counts.liked_songs) || 0,
      playlists: Number(counts.playlists) || 0,
      history_entries: Number(counts.history_entries) || 0,
      plays: Number(counts.plays) || 0,
    };
    state.data.lastSync = status.last_sync || {};
    state.data.lastPlayAt = status.last_play_at || null;
    state.data.loaded = true;
  }

  async function refreshDataStatus() {
    if (statusRefreshInFlight) return null;
    statusRefreshInFlight = true;
    try {
      const status = await hostRpc('status', {}, 6000);
      applyHostStatus(status);
      render();
      return status;
    } catch (_) {
      return null;
    } finally {
      statusRefreshInFlight = false;
    }
  }

  function maybeAutoSync() {
    if (autoSyncTried) return;
    if (!state.mounted || state.host.status !== 'online' || !state.data.loaded) return;
    autoSyncTried = true;
    const counts = state.data.counts;
    if (counts.liked_songs === 0 && counts.history_entries === 0 && state.data.status !== 'syncing') {
      startSync('auto');
    }
  }

  function normalizeFavoriteSong(song) {
    if (!song || !song.hash) return null;
    const hash = upperHash(song.hash);
    if (!hash) return null;
    const singers = Array.isArray(song.singerinfo)
      ? song.singerinfo.map((x) => (x && x.name ? String(x.name).trim() : '')).filter(Boolean).join('、')
      : '';
    const album = (song.albuminfo && song.albuminfo.name) || song.album_name || song.albumname || song.album || null;
    const albumId = song.album_id != null
      ? String(song.album_id)
      : (song.albuminfo && song.albuminfo.id != null ? String(song.albuminfo.id) : null);
    const genre = song.tagmap && song.tagmap.genre0 != null ? toInt(song.tagmap.genre0) : null;
    return {
      hash,
      title: cleanStr(song.name || song.ori_audio_name || song.songname),
      artist: cleanStr(song.singername || singers || null),
      album: cleanStr(album),
      album_id: cleanStr(albumId),
      mixsongid: toInt(song.mixsongid),
      audio_id: toInt(song.audio_id),
      duration_ms: toInt(song.timelen || song.duration),
      bpm: toInt(song.bpm),
      language: cleanStr(song.language),
      genre,
      cover: cleanStr(song.cover || song.sizable_cover || song.img),
      privilege: toInt(song.privilege),
      collecttime: toInt(song.collecttime),
    };
  }

  function normalizeHistoryItem(entry) {
    if (!entry || !entry.info) return null;
    const info = entry.info;
    const hash = upperHash(info.hash);
    const mxid = toInt(entry.mxid != null ? entry.mxid : info.mixsongid);
    if (!hash || !mxid) return null;
    const album = info.album_name || info.albumname || (info.albuminfo && info.albuminfo.name) || info.album || null;
    return {
      mxid,
      play_count: Math.max(1, toInt(entry.pc) || 1),
      last_played_at: toInt(entry.ot),
      hash,
      title: cleanStr(info.name || info.songname),
      artist: cleanStr(info.singername),
      album: cleanStr(album),
      album_id: info.album_id != null ? String(info.album_id) : null,
      mixsongid: toInt(info.mixsongid),
      audio_id: toInt(info.audio_id),
      duration_ms: toInt(info.timelen),
      cover: cleanStr(info.cover || info.img),
      privilege: toInt(info.privilege),
    };
  }

  async function uploadDatasetChunks(kind, items, meta, onProgress) {
    const encoder = new TextEncoder();
    const begin = await hostRpc('sync_begin', { kind, meta: meta || {} }, 10000);
    const uploadId = begin && begin.upload_id;
    if (!uploadId) throw new Error('同步初始化失败');
    let chunk = [];
    let chunkBytes = 2;
    let sent = 0;

    const flushChunk = async () => {
      if (chunk.length === 0) return;
      await hostRpc('sync_chunk', { upload_id: uploadId, items: chunk }, 15000);
      sent += chunk.length;
      if (onProgress) onProgress(sent, items.length);
      chunk = [];
      chunkBytes = 2;
    };

    try {
      for (const item of items) {
        const itemBytes = encoder.encode(JSON.stringify(item)).length + 1;
        if (chunk.length > 0 && chunkBytes + itemBytes > MAX_UPLOAD_CHUNK_BYTES) {
          await flushChunk();
        }
        chunk.push(item);
        chunkBytes += itemBytes;
      }
      await flushChunk();
      return await hostRpc('sync_commit', { upload_id: uploadId }, 20000);
    } catch (err) {
      try {
        await hostRpc('sync_abort', { upload_id: uploadId }, 3000);
      } catch (_) {
        // ignore abort failure
      }
      throw err;
    }
  }

  function setSyncProgress(label, current, total) {
    state.data.progress = { label, current: current || 0, total: total || 0 };
    render();
  }

  function startSync(reason) {
    if (syncPromise) return syncPromise;
    autoSyncTried = true;
    if (state.host.status !== 'online') {
      state.data.status = 'error';
      state.data.progress = null;
      state.data.lastError = '本地引擎离线，无法同步';
      render();
      return Promise.resolve(false);
    }
    syncPromise = doSync(reason)
      .catch((err) => {
        state.data.status = 'error';
        state.data.progress = null;
        state.data.lastError = String((err && err.message) || err);
        render();
        return false;
      })
      .finally(() => {
        syncPromise = null;
      });
    return syncPromise;
  }

  async function doSync() {
    state.data.status = 'syncing';
    state.data.lastError = null;
    state.data.progress = { label: '读取歌单列表…', current: 0, total: 0 };
    render();

    // 1) playlists metadata
    const playlistResp = await kgRequestLimited('/user/playlist', { page: 1, pagesize: 100 });
    const playlistBody = (playlistResp && playlistResp.body) || {};
    if (playlistBody.status !== 1 && playlistResp.status !== 200) {
      throw new Error(`读取歌单失败（status=${playlistBody.status ?? playlistResp.status}）`);
    }
    const playlistInfo = ((playlistBody.data && playlistBody.data.info) || []).map((p) => ({
      global_collection_id: cleanStr(p.global_collection_id),
      listid: toInt(p.listid),
      name: cleanStr(p.name || p.listname),
      type: toInt(p.type),
      m_count: toInt(p.m_count),
      is_mine: toInt(p.is_mine),
      list_create_userid: toInt(p.list_create_userid),
      pic: cleanStr(p.pic),
    })).filter((p) => p.global_collection_id);

    await uploadDatasetChunks('playlists', playlistInfo, { source: '/user/playlist' });

    const liked = playlistInfo.find((p) => (p.name || '').includes('我喜欢')) ||
      playlistInfo.find((p) => p.listid === 2 && p.type === 0) ||
      playlistInfo.find((p) => /_2_0$/.test(p.global_collection_id));
    if (!liked) throw new Error('未找到「我喜欢」歌单');

    // 2) liked songs
    const favMap = new Map();
    let favTotal = liked.m_count || 0;
    let favPage = 1;
    while (favPage <= 100) {
      setSyncProgress(`同步我喜欢（第 ${favPage} 页）…`, favMap.size, favTotal);
      const resp = await kgRequestLimited('/playlist/track/all', {
        id: liked.global_collection_id,
        page: favPage,
        pagesize: 100,
      });
      const body = (resp && resp.body) || {};
      if (body.status !== 1 && resp.status !== 200) {
        throw new Error(`读取我喜欢失败（status=${body.status ?? resp.status}）`);
      }
      const data = body.data || {};
      const songs = Array.isArray(data.songs) ? data.songs : [];
      const count = toInt(data.count);
      if (count && count > 0) favTotal = count;
      let added = 0;
      for (const song of songs) {
        const item = normalizeFavoriteSong(song);
        if (item && !favMap.has(item.hash)) {
          favMap.set(item.hash, item);
          added += 1;
        }
      }
      if (!songs.length || added === 0 || (favTotal > 0 && favMap.size >= favTotal) || songs.length < 100) break;
      favPage += 1;
    }
    const favorites = [...favMap.values()];
    if (favorites.length === 0) throw new Error('「我喜欢」列表为空或读取失败');

    await uploadDatasetChunks(
      'favorites',
      favorites,
      {
        playlist: {
          global_collection_id: liked.global_collection_id,
          name: liked.name,
          listid: liked.listid,
        },
        count: favorites.length,
      },
      (done, total) => setSyncProgress('上传我喜欢…', done, total),
    );

    // 3) listening history (API repeats the same song set across pages -> stop when no new mxid)
    const historyMap = new Map();
    let historyPage = 1;
    let hasMore = 1;
    while (historyPage <= MAX_HISTORY_PAGES && hasMore) {
      setSyncProgress(`同步听歌历史（第 ${historyPage} 页）…`, historyMap.size, MAX_HISTORY_PAGES * 100);
      const resp = await kgRequestLimited('/user/history', { page: historyPage, pagesize: 100 });
      const body = (resp && resp.body) || {};
      if (body.status !== 1 && resp.status !== 200) {
        throw new Error(`读取听歌历史失败（status=${body.status ?? resp.status}）`);
      }
      const data = body.data || {};
      const rows = Array.isArray(data.songs) ? data.songs : [];
      let added = 0;
      for (const row of rows) {
        const item = normalizeHistoryItem(row);
        if (!item) continue;
        const key = item.mxid || item.hash;
        if (!historyMap.has(key)) {
          historyMap.set(key, item);
          added += 1;
        }
      }
      hasMore = data.has_more ? 1 : 0;
      if (!rows.length || added === 0) break;
      historyPage += 1;
    }
    const history = [...historyMap.values()];
    await uploadDatasetChunks(
      'history',
      history,
      { pages_fetched: historyPage, max_pages: MAX_HISTORY_PAGES, count: history.length },
      (done, total) => setSyncProgress('上传听歌历史…', done, total),
    );

    const status = await hostRpc('status', {}, 8000);
    applyHostStatus(status);
    state.data.status = 'done';
    state.data.progress = null;
    state.data.lastError = null;
    await refreshEmbedStatus();
    await refreshRecommendInfo();
    render();
    return true;
  }

  // ---------------------------------------------------------------------------
  // CLAP embedding build (M2): /song/url -> host embed_batch -> embeddings table
  // ---------------------------------------------------------------------------
  function applyEmbedStatus(status) {
    if (!status || typeof status !== 'object') return;
    if (status.runtime && typeof status.runtime === 'object') {
      state.embed.runtime = { ...state.embed.runtime, ...status.runtime };
    }
    if (status.counts && typeof status.counts === 'object') {
      state.embed.counts = { ...state.embed.counts, ...status.counts };
    }
    if (status.last_embed_at) state.embed.lastEmbedAt = Number(status.last_embed_at) || state.embed.lastEmbedAt;
    if (status.last_embed_provider && state.embed.runtime && !state.embed.runtime.provider) {
      state.embed.runtime.provider = status.last_embed_provider;
    }
    state.embed.loaded = true;
  }

  async function refreshEmbedStatus() {
    if (embedStatusInFlight) return null;
    embedStatusInFlight = true;
    try {
      const status = await hostRpc('embed_status', {}, 10000);
      applyEmbedStatus(status);
      render();
      return status;
    } catch (_) {
      return null;
    } finally {
      embedStatusInFlight = false;
    }
  }

  function startEmbedBuild(reason) {
    if (embedBuildPromise) return embedBuildPromise;
    if (state.host.status !== 'online') {
      state.embed.status = 'error';
      state.embed.lastError = '本地引擎离线，无法构建特征库';
      render();
      return Promise.resolve(false);
    }
    state.embed.status = 'building';
    state.embed.lastError = null;
    embedBuildPromise = doEmbedBuild(reason)
      .catch((err) => {
        state.embed.status = 'error';
        state.embed.progress = { done: 0, total: 0, label: '' };
        state.embed.lastError = String((err && err.message) || err);
        render();
        return false;
      })
      .finally(() => {
        embedBuildPromise = null;
        render();
      });
    return embedBuildPromise;
  }

  async function doEmbedBuild() {
    state.embed.status = 'building';
    state.embed.lastError = null;
    state.embed.progress = { done: 0, total: 0, label: '读取待向量化歌曲…' };
    render();

    const initial = await hostRpc('embed_status', {}, 10000);
    applyEmbedStatus(initial);
    const runtime = initial.runtime || {};
    if (!runtime.available) {
      const missing = [];
      if (!runtime.deps_ok) missing.push('缺少 numpy/onnxruntime');
      if (!runtime.model_present) missing.push('缺少 CLAP 模型');
      if (!runtime.ffmpeg) missing.push('缺少 ffmpeg');
      const detail = runtime.error || missing.join('、') || '请运行 scripts/setup_host_env.sh';
      throw new Error(`特征提取环境不可用：${detail}`);
    }

    const counts0 = initial.counts || {};
    const totalSession = Number(counts0.pending) || 0;
    let processedSession = 0;
    state.embed.progress = {
      done: 0,
      total: totalSession,
      label: `开始构建（已向量化 ${counts0.embedded_clap || 0}/${counts0.total_songs || 0}）`,
    };
    render();

    const BATCH = 8;
    const PREFETCH = 32;

    const fetchBatchUrls = async (group) => {
      const batchItems = [];
      for (const item of group) {
        state.embed.progress = {
          done: processedSession,
          total: Math.max(totalSession, processedSession),
          label: `获取音频链接：${item.title || item.hash.slice(0, 8)}`,
        };
        render();
        let url = null;
        let bodyDuration = null;
        try {
          const resp = await kgRequestLimited('/song/url', {
            hash: item.hash,
            quality: '128',
            ppage_id: '356753938',
          });
          const body = (resp && resp.body) || {};
          const code = toInt(body.errcode || body.error_code) || 0;
          const errMsg = String(body.error || body.errmsg || body.error_msg || '');
          if (resp && (resp.status === 502 || resp.status === 403 || resp.status === 429) && (code === 20028 || /验证|风控|频繁/.test(errMsg))) {
            throw new Error(`kugouapi /song/url 触发验证/风控（${code || resp.status}：${errMsg || '需要验证'}），稍后再试`);
          }
          if (body.status === 1) {
            const urls = Array.isArray(body.url) ? body.url : [];
            url = typeof urls[0] === 'string' ? urls[0] : null;
            const tl = toInt(body.timeLength);
            if (tl) bodyDuration = tl < 10000 ? tl * 1000 : tl;
          }
        } catch (err) {
          if (err && /验证|风控/.test(String(err.message || err))) throw err;
          url = null;
        }
        batchItems.push({
          hash: item.hash,
          url,
          duration_ms: item.duration_ms || bodyDuration || null,
        });
      }
      return batchItems;
    };

    const handleBatchResult = (result, groupSize) => {
      if (result.runtime) state.embed.runtime = { ...state.embed.runtime, ...result.runtime };
      if (result.counts) state.embed.counts = { ...state.embed.counts, ...result.counts };
      const produced = (Number(result.embedded) || 0) + (Number(result.failed) || 0);
      if (produced === 0) {
        throw new Error('特征提取批次未产生结果');
      }
      processedSession += groupSize;
      state.embed.progress = {
        done: processedSession,
        total: Math.max(totalSession, processedSession),
        label: `已处理 ${processedSession} 首`,
      };
      render();
    };

    while (true) {
      const pendingResp = await hostRpc('embed_pending', { limit: PREFETCH }, 10000);
      if (pendingResp.counts) applyEmbedStatus({ counts: pendingResp.counts });
      const items = Array.isArray(pendingResp.items) ? pendingResp.items : [];
      if (items.length === 0) break;

      let prevEmbed = null;
      let prevSize = 0;
      for (let offset = 0; offset < items.length; offset += BATCH) {
        const group = items.slice(offset, offset + BATCH);
        // Overlap /song/url fetching for this group with the previous host embed_batch.
        const fetchPromise = fetchBatchUrls(group);
        if (prevEmbed) {
          const previousResult = await prevEmbed;
          handleBatchResult(previousResult, prevSize);
          prevEmbed = null;
        }
        const batchItems = await fetchPromise;
        state.embed.progress = {
          done: processedSession,
          total: Math.max(totalSession, processedSession),
          label: `提取特征并推理（${batchItems.length} 首）`,
        };
        render();
        prevEmbed = hostRpc('embed_batch', { items: batchItems }, 240000);
        prevSize = batchItems.length;
      }
      if (prevEmbed) {
        const lastResult = await prevEmbed;
        handleBatchResult(lastResult, prevSize);
      }
    }

    await refreshEmbedStatus();
    await refreshRecommendInfo();
    state.embed.status = 'done';
    state.embed.progress = { done: processedSession, total: Math.max(totalSession, processedSession), label: '' };
    state.embed.lastError = null;
    render();
    return true;
  }

  // ---------------------------------------------------------------------------
  // M3 candidate pool + recommendation snapshot
  // ---------------------------------------------------------------------------
  function applyRecommendInfo(info) {
    if (!info || typeof info !== 'object') return;
    if (info.counts && typeof info.counts === 'object') {
      state.recommend.counts = { ...state.recommend.counts, ...info.counts };
      state.candidates.count = Number(info.counts.candidates) || 0;
      state.candidates.groups = Number(info.counts.candidate_groups) || 0;
    }
    if (info.latest_snapshot) {
      state.recommend.summary = info.latest_snapshot;
      if (info.last_recommend_at) state.recommend.lastRecommendAt = Number(info.last_recommend_at) || state.recommend.lastRecommendAt;
    } else {
      state.recommend.summary = null;
    }
    state.recommend.loaded = true;
  }

  async function refreshRecommendInfo() {
    try {
      const info = await hostRpc('recommend_info', {}, 10000);
      applyRecommendInfo(info);
      render();
      return info;
    } catch (_) {
      return null;
    }
  }

  async function refreshRecommendState() {
    if (recommendStateInFlight) return null;
    recommendStateInFlight = true;
    try {
      const info = await hostRpc('recommend_info', {}, 10000);
      applyRecommendInfo(info);
      if (info && info.latest_snapshot) {
        const needFetch = !state.recommend.snapshot ||
          state.recommend.snapshot.date !== info.latest_snapshot.date ||
          (state.recommend.snapshot.generated_at || 0) !== (info.latest_snapshot.generated_at || 0);
        if (needFetch) {
          try {
            const snap = await hostRpc('get_snapshot', {}, 10000);
            if (snap && snap.snapshot) {
              state.recommend.snapshot = snap.snapshot;
              state.recommend.meta = snap.meta || null;
            }
          } catch (_) {}
        }
      } else {
        state.recommend.snapshot = null;
        state.recommend.meta = null;
      }
      render();
      return info;
    } catch (_) {
      return null;
    } finally {
      recommendStateInFlight = false;
    }
  }

  function normalizeDurationMs(value) {
    const n = toInt(value);
    if (!n || n <= 0) return null;
    return n < 10000 ? n * 1000 : n;
  }

  function normalizeRecSong(s) {
    if (!s) return null;
    const hash = upperHash(s.hash || s.hash_128 || s.hash_320);
    if (!hash) return null;
    const singers = Array.isArray(s.singerinfo)
      ? s.singerinfo.map((x) => (x && x.name ? String(x.name).trim() : '')).filter(Boolean).join('、')
      : '';
    const album = (s.albuminfo && s.albuminfo.name) || s.album_name || s.albumname || s.album || null;
    const albumId = s.album_id != null ? String(s.album_id) : (s.albuminfo && s.albuminfo.id != null ? String(s.albuminfo.id) : null);
    const cover = s.sizable_cover || s.cover || s.img || (s.trans_param && s.trans_param.union_cover) || null;
    return {
      hash,
      title: cleanStr(s.ori_audio_name || s.songname || s.name),
      artist: cleanStr(s.author_name || s.singername || singers || null),
      album: cleanStr(album),
      album_id: cleanStr(albumId),
      mixsongid: toInt(s.mixsongid) || toInt(s.album_audio_id),
      audio_id: toInt(s.audio_id) || toInt(s.songid),
      duration_ms: normalizeDurationMs(s.timelen || s.time_length || s.duration || s.timelength),
      bpm: toInt(s.bpm),
      language: cleanStr(s.language),
      genre: s.tagmap && s.tagmap.genre0 != null ? toInt(s.tagmap.genre0) : null,
      cover: cleanStr(cover),
      privilege: toInt(s.privilege),
    };
  }

  function normalizeRankSong(s) {
    if (!s) return null;
    const ai = s.audio_info || {};
    const hash = upperHash(ai.hash_128 || ai.hash_320 || s.hash);
    if (!hash) return null;
    const albumName = s.album_name || (s.album_info && s.album_info.album_name) || null;
    const albumCover = (s.album_info && s.album_info.sizable_cover) || s.cover || s.img || null;
    const lang = (s.trans_param && (s.trans_param.lang || s.trans_param.language)) || s.language || null;
    return {
      hash,
      title: cleanStr(s.songname || s.name),
      artist: cleanStr(s.author_name || s.singername),
      album: cleanStr(albumName),
      album_id: s.album_id != null ? cleanStr(String(s.album_id)) : null,
      mixsongid: toInt(s.mixsongid) || toInt(s.album_audio_id),
      audio_id: toInt(s.audio_id),
      duration_ms: normalizeDurationMs(ai.duration_128 || ai.duration_320 || s.time_length || s.timelen),
      bpm: toInt(s.bpm),
      language: cleanStr(lang),
      genre: null,
      cover: cleanStr(albumCover),
      privilege: toInt(s.privilege),
    };
  }

  function makeCandidateAccumulator() {
    const map = new Map();

    function add(raw, opts) {
      if (!raw || !raw.hash) return;
      const hash = raw.hash;
      let item = map.get(hash);
      if (!item) {
        item = { ...raw, sources: new Set(), groups: new Map(), best_rank: null, popularity: 0 };
        map.set(hash, item);
      } else {
        for (const key of Object.keys(raw)) {
          if ((item[key] == null || item[key] === '') && raw[key] != null && raw[key] !== '') {
            item[key] = raw[key];
          }
        }
      }
      if (opts && opts.source) item.sources.add(opts.source);
      if (opts && opts.group) {
        const prev = item.groups.get(opts.group);
        const pos = opts.pos != null ? opts.pos : 0;
        if (prev == null || pos < prev) item.groups.set(opts.group, pos);
      }
      if (opts && opts.rankPos != null && (item.best_rank == null || opts.rankPos < item.best_rank)) {
        item.best_rank = opts.rankPos;
      }
      if (opts && opts.popularity != null) {
        item.popularity = Math.max(item.popularity || 0, opts.popularity);
      }
    }

    function values() {
      return [...map.values()].map((it) => ({
        hash: it.hash,
        title: it.title,
        artist: it.artist,
        album: it.album,
        album_id: it.album_id,
        mixsongid: it.mixsongid,
        audio_id: it.audio_id,
        duration_ms: it.duration_ms,
        bpm: it.bpm,
        language: it.language,
        genre: it.genre,
        cover: it.cover,
        privilege: it.privilege,
        sources: [...it.sources],
        groups: [...it.groups.entries()].map(([key, pos]) => ({ key, pos })),
        best_rank: it.best_rank,
        popularity: Math.round((it.popularity || 0) * 1000) / 1000,
      }));
    }

    return { add, values };
  }

  const RANK_SOURCES = [
    { id: '8888', name: 'TOP500' },
    { id: '6666', name: '飙升榜' },
    { id: '31308', name: '内地榜' },
    { id: '51341', name: '民谣榜' },
    { id: '59900', name: '纯音乐榜' },
    { id: '33160', name: '电音榜' },
    { id: '59896', name: '摇滚榜' },
    { id: '44412', name: '说唱先锋榜' },
  ];

  function startCandidateSync() {
    if (candidateSyncPromise) return candidateSyncPromise;
    if (state.host.status !== 'online') {
      state.candidates.status = 'error';
      state.candidates.lastError = '本地引擎离线，无法同步候选池';
      render();
      return Promise.resolve(false);
    }
    state.candidates.status = 'syncing';
    state.candidates.lastError = null;
    state.candidates.message = '读取候选来源…';
    render();
    candidateSyncPromise = doCandidateSync()
      .catch((err) => {
        state.candidates.status = 'error';
        state.candidates.lastError = String((err && err.message) || err);
        state.candidates.message = '';
        render();
        return false;
      })
      .finally(() => {
        candidateSyncPromise = null;
        render();
      });
    return candidateSyncPromise;
  }

  async function doCandidateSync() {
    const acc = makeCandidateAccumulator();
    const errors = [];

    const step = async (label, fn) => {
      state.candidates.message = label;
      render();
      try {
        return await fn();
      } catch (err) {
        errors.push(`${label} ${String((err && err.message) || err)}`);
        return null;
      }
    };

    await step('候选来源：其他歌单…', async () => {
      const seeds = await hostRpc('playlist_seeds', { limit: 6 }, 10000);
      for (const pl of (seeds.items || [])) {
        if (!pl.global_collection_id) continue;
        state.candidates.message = `候选来源：歌单《${pl.name || pl.listid}》…`;
        render();
        const resp = await kgRequestLimited('/playlist/track/all', { id: pl.global_collection_id, page: 1, pagesize: 100 });
        const body = (resp && resp.body) || {};
        const songs = (body.data && body.data.songs) || [];
        songs.forEach((s, idx) => {
          const item = normalizeFavoriteSong(s);
          if (!item) return;
          delete item.collecttime;
          acc.add(item, {
            source: `playlist:${pl.name || pl.listid}`,
            group: `playlist:${pl.global_collection_id}`,
            pos: idx,
            popularity: 0.55,
          });
        });
      }
    });

    await step('候选来源：每日推荐…', async () => {
      const resp = await kgRequestLimited('/everyday/recommend', {});
      const list = (((resp.body || {}).data || {}).song_list) || [];
      list.forEach((s, idx) => {
        const item = normalizeRecSong(s);
        if (item) acc.add(item, { source: 'everyday', group: 'everyday', pos: idx, popularity: 0.82 });
      });
    });

    await step('候选来源：风格推荐…', async () => {
      const resp = await kgRequestLimited('/everyday/style/recommend', { tagids: '', platform: 'ios' });
      const list = (((resp.body || {}).data || {}).song_list) || [];
      list.forEach((s, idx) => {
        const item = normalizeRecSong(s);
        if (item) acc.add(item, { source: 'style', group: 'style', pos: idx, popularity: 0.78 });
      });
    });

    await step('候选来源：推荐歌曲…', async () => {
      const resp = await kgRequestLimited('/recommend/songs', { platform: 'android' });
      const list = (((resp.body || {}).data || {}).song_list) || [];
      list.forEach((s, idx) => {
        const item = normalizeRecSong(s);
        if (item) acc.add(item, { source: 'recommend', group: 'recommend', pos: idx, popularity: 0.78 });
      });
    });

    await step('候选来源：AI 推荐…', async () => {
      const seeds = await hostRpc('liked_seeds', { limit: 8 }, 10000);
      const ids = (seeds.items || []).map((x) => x.mixsongid).filter(Boolean).slice(0, 8);
      if (!ids.length) return;
      const resp = await kgRequestLimited('/ai/recommend', { album_audio_id: ids.join(',') });
      const list = (((resp.body || {}).data || {}).song_list) || [];
      list.forEach((s, idx) => {
        const item = normalizeRecSong(s);
        if (item) acc.add(item, { source: 'ai', group: 'ai', pos: idx, popularity: 0.60 });
      });
    });

    for (const chart of RANK_SOURCES) {
      await step(`候选来源：榜单 ${chart.name}…`, async () => {
        const resp = await kgRequestLimited('/rank/audio', { rankid: chart.id, page: 1, pagesize: 40 });
        const list = (((resp.body || {}).data || {}).songlist) || [];
        list.forEach((s, idx) => {
          const item = normalizeRankSong(s);
          if (!item) return;
          const pop = 0.92 - 0.62 * (idx / Math.max(1, list.length));
          acc.add(item, {
            source: `rank:${chart.name}`,
            group: `rank:${chart.name}`,
            pos: idx,
            rankPos: idx + 1,
            popularity: pop,
          });
        });
      });
    }

    const items = acc.values();
    if (!items.length) {
      throw new Error(`候选池为空（${errors.join('; ') || '所有来源失败'}）`);
    }
    state.candidates.message = `上传候选池（${items.length} 首）…`;
    render();
    await uploadDatasetChunks(
      'candidates',
      items,
      { source: 'm3-candidate-sync', count: items.length, source_errors: errors },
      (done, total) => {
        state.candidates.message = `上传候选池 ${done}/${total}…`;
        render();
      },
    );
    state.candidates.count = items.length;
    const groupSet = new Set();
    for (const it of items) for (const g of it.groups) groupSet.add(g.key);
    state.candidates.groups = groupSet.size;
    await refreshEmbedStatus();
    await refreshRecommendInfo();
    state.candidates.status = 'done';
    state.candidates.lastError = null;
    state.candidates.message = `已同步 ${items.length} 首候选${errors.length ? `（${errors.length} 个来源失败）` : ''}`;
    render();
    return true;
  }

  function startRecommendBuild(opts) {
    if (recommendBuildPromise) return recommendBuildPromise;
    const force = !!(opts && opts.force);
    if (state.host.status !== 'online') {
      state.recommend.status = 'error';
      state.recommend.lastError = '本地引擎离线，无法生成推荐';
      render();
      return Promise.resolve(false);
    }
    state.recommend.status = 'building';
    state.recommend.lastError = null;
    render();
    recommendBuildPromise = (async () => {
      const info = await hostRpc('recommend_info', {}, 10000);
      applyRecommendInfo(info);
      if (!info.counts || !info.counts.candidates) {
        throw new Error('候选池为空，请先点击「同步候选」');
      }
      await refreshEmbedStatus();
      if (state.embed.counts.pending > 0) {
        // Best effort: embed pending candidates. If the kugouapi /song/url channel is
        // temporarily risk-controlled, continue with metadata fallback (DESIGN §5.5).
        await startEmbedBuild('auto');
      }
      const result = await hostRpc('recommend_build', { force }, 60000);
      if (!result || !result.snapshot) throw new Error('推荐快照生成失败');
      state.recommend.snapshot = result.snapshot;
      state.recommend.lastRecommendAt = result.snapshot.generated_at || Date.now();
      await refreshEmbedStatus();
      await refreshRecommendInfo();
      state.recommend.status = 'done';
      state.recommend.lastError = null;
      render();
      return true;
    })()
      .catch((err) => {
        state.recommend.status = 'error';
        state.recommend.lastError = String((err && err.message) || err);
        render();
        return false;
      })
      .finally(() => {
        recommendBuildPromise = null;
        render();
      });
    return recommendBuildPromise;
  }

  // ---------------------------------------------------------------------------
  // Playback session tracking (M1): media hook events -> ingest_play
  // ---------------------------------------------------------------------------
  function createEventId() {
    try {
      if (window.crypto && typeof window.crypto.randomUUID === 'function') {
        return window.crypto.randomUUID();
      }
    } catch (_) {
      // ignore
    }
    return `play-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`;
  }

  function hashFromSrc(src) {
    if (typeof src !== 'string') return null;
    // Audio URLs look like ".../<token>/<32-hex>/v3/<song-hash>/yp/full/..."; the
    // song hash is the last 32-hex segment, the earlier one is a time token.
    const matches = src.match(/[0-9a-fA-F]{32}/g);
    return matches && matches.length ? matches[matches.length - 1].toUpperCase() : null;
  }

  function readCurrentSong() {
    try {
      const raw = localStorage.getItem('current_song');
      if (!raw) return null;
      const cs = JSON.parse(raw);
      const hash = upperHash(cs && cs.hash);
      if (!hash) return null;
      const timeLength = Number(cs.timeLength);
      const durationMs = Number.isFinite(timeLength) && timeLength > 0
        ? Math.round(timeLength < 10000 ? timeLength * 1000 : timeLength)
        : null;
      return {
        hash,
        title: cleanStr(cs.name),
        artist: cleanStr(cs.author),
        album: cleanStr(cs.album_name || cs.album || null),
        cover: cleanStr(cs.img || cs.cover || null),
        duration_ms: durationMs,
        mixsongid: toInt(cs.mixsongid),
      };
    } catch (_) {
      return null;
    }
  }

  function eventDurationMs(ev) {
    const duration = Number(ev && ev.duration);
    return Number.isFinite(duration) && duration > 0 ? Math.round(duration * 1000) : null;
  }

  function eventMatchesSession(session, eventHash) {
    if (!session) return false;
    if (eventHash && session.hash && eventHash !== session.hash) return false;
    return true;
  }

  function makePlaybackSession(ev, song, hash, t, durMs) {
    return {
      event_id: createEventId(),
      hash,
      title: (song && song.title) || null,
      artist: (song && song.artist) || null,
      album: (song && song.album) || null,
      cover: (song && song.cover) || null,
      mixsongid: (song && song.mixsongid) || null,
      duration_ms: durMs || (song && song.duration_ms) || null,
      started_at: t,
      src: typeof ev.src === 'string' ? ev.src : '',
      playing: false,
      last_tick_at: null,
      ms_played: 0,
      ended: false,
      errored: false,
    };
  }

  function accumulateSession(session, t) {
    if (!session) return;
    if (session.playing && session.last_tick_at != null && t > session.last_tick_at) {
      session.ms_played += Math.min(t - session.last_tick_at, 15000);
    }
    session.last_tick_at = t;
  }

  function finalizeSession(session, endReason) {
    if (!session) return;
    const msPlayed = Math.round(session.ms_played || 0);
    if (msPlayed < PLAYBACK_MIN_MS) return;
    const payload = {
      event_id: session.event_id,
      hash: session.hash,
      title: session.title,
      artist: session.artist,
      album: session.album,
      cover: session.cover,
      mixsongid: session.mixsongid || null,
      duration_ms: session.duration_ms || null,
      started_at: session.started_at,
      ms_played: msPlayed,
      source: session.source || 'unknown',
      reason_id: session.reason_id || null,
      ended: !!session.ended || endReason === 'ended',
      end_reason: endReason || null,
    };
    playback.pending.push(payload);
    if (playback.pending.length > 200) {
      playback.pending.splice(0, playback.pending.length - 200);
    }
    flushPlays();
  }

  function applySessionSongMetadata(session, song, durMs) {
    if (!session) return;
    if (song && song.hash === session.hash) {
      if (song.title) session.title = song.title;
      if (song.artist) session.artist = song.artist;
      if (song.album && !session.album) session.album = song.album;
      if (song.cover && !session.cover) session.cover = song.cover;
      if (song.mixsongid) session.mixsongid = song.mixsongid;
      if (!session.duration_ms && song.duration_ms) session.duration_ms = song.duration_ms;
    }
    if (durMs) session.duration_ms = durMs;
  }

  function handlePlaybackEvent(ev) {
    if (!ev || typeof ev !== 'object') return;
    const evName = ev.ev;
    const t = Number(ev.t) || Date.now();
    const song = readCurrentSong();
    const eventHash = hashFromSrc(ev.src);
    // The audio URL identifies the real audio element; localStorage current_song
    // is written only after play() resolves, so it can still hold the previous song.
    const songForEvent = song && (!eventHash || song.hash === eventHash) ? song : null;
    const hash = eventHash || (song && song.hash) || null;
    const durMs = eventDurationMs(ev);

    if (evName === 'play()') {
      if (!hash) return;
      if (playback.session && playback.session.hash !== hash) {
        accumulateSession(playback.session, t);
        finalizeSession(playback.session, 'track_change');
        playback.session = null;
      }
      if (!playback.session) {
        playback.session = makePlaybackSession(ev, songForEvent, hash, t, durMs);
      }
      const session = playback.session;
      applySessionSongMetadata(session, songForEvent, durMs);
      if (!session.playing) {
        session.playing = true;
        session.last_tick_at = t;
      }
      return;
    }

    if (evName === 'playing') {
      if (!hash) return;
      if (!playback.session || playback.session.hash !== hash) {
        if (playback.session) {
          accumulateSession(playback.session, t);
          finalizeSession(playback.session, 'track_change');
        }
        playback.session = makePlaybackSession(ev, songForEvent, hash, t, durMs);
      }
      const session = playback.session;
      applySessionSongMetadata(session, songForEvent, durMs);
      if (!session.playing) {
        session.playing = true;
        session.last_tick_at = t;
      }
      return;
    }

    if (evName === 'timeupdate') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      applySessionSongMetadata(session, songForEvent, durMs);
      return;
    }

    if (evName === 'waiting') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      session.playing = false;
      applySessionSongMetadata(session, songForEvent, durMs);
      return;
    }

    if (evName === 'pause()') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      session.playing = false;
      applySessionSongMetadata(session, songForEvent, durMs);
      return;
    }

    if (evName === 'pause') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      session.playing = false;
      applySessionSongMetadata(session, songForEvent, durMs);
      finalizeSession(session, 'pause');
      playback.session = null;
      return;
    }

    if (evName === 'ended') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      session.playing = false;
      session.ended = true;
      applySessionSongMetadata(session, songForEvent, durMs);
      finalizeSession(session, 'ended');
      playback.session = null;
      return;
    }

    if (evName === 'error') {
      const session = playback.session;
      if (!eventMatchesSession(session, eventHash)) return;
      accumulateSession(session, t);
      session.playing = false;
      session.errored = true;
      applySessionSongMetadata(session, songForEvent, durMs);
      finalizeSession(session, 'error');
      playback.session = null;
    }
  }

  async function flushPlays() {
    if (playback.sending) return;
    if (state.host.status !== 'online') return;
    if (playback.pending.length === 0) return;
    playback.sending = true;
    try {
      while (playback.pending.length > 0) {
        const play = playback.pending[0];
        try {
          playback.lastResult = await hostRpc('ingest_play', { play }, 8000);
          playback.pending.shift();
          playback.lastError = null;
          state.data.counts.plays = (state.data.counts.plays || 0) + 1;
        } catch (err) {
          playback.lastError = String((err && err.message) || err);
          break;
        }
      }
    } finally {
      playback.sending = false;
      if (state.host.status === 'online') {
        refreshDataStatus().catch(() => {});
      }
      render();
    }
  }

  // ---------------------------------------------------------------------------
  // UI (Shadow DOM)
  // ---------------------------------------------------------------------------
  const hostEl = document.createElement(TAG);
  hostEl.style.display = 'block';
  const shadow = hostEl.attachShadow({ mode: 'open' });

  hostEl.addEventListener('click', (event) => {
    event.stopPropagation();
  });

  shadow.addEventListener('click', (event) => {
    const target = event.target && event.target.closest
      ? event.target.closest('button[data-msr-action]')
      : null;
    if (!target || target.disabled) return;
    event.preventDefault();
    event.stopPropagation();
    const action = target.getAttribute('data-msr-action');
    if (action === 'refresh') {
      capRetries = 0;
      requestCapability();
      checkHost('manual')
        .then(() => refreshDataStatus())
        .then(() => refreshEmbedStatus())
        .then(() => refreshRecommendState());
    } else if (action === 'sync') {
      startSync('manual');
    } else if (action === 'embed') {
      startEmbedBuild('manual');
    } else if (action === 'candidates') {
      startCandidateSync('manual');
    } else if (action === 'recommend') {
      startRecommendBuild({ force: false });
    }
  });

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
      '&': '&amp;',
      '<': '&lt;',
      '>': '&gt;',
      '"': '&quot;',
      "'": '&#39;',
    }[ch]));
  }

  function shortHash(hash) {
    return hash ? `${hash.slice(0, 8)}…${hash.slice(-4)}` : '—';
  }

  function formatTime(ms) {
    if (!ms) return '—';
    try {
      const d = new Date(ms);
      const pad = (n) => String(n).padStart(2, '0');
      return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
    } catch (_) {
      return '—';
    }
  }

  function buildDiag(capability) {
    if (!capability) {
      return { tone: 'pending', badge: '等待探测', text: '检测中…' };
    }
    const build = capability.build || {};
    if (build.status === 'matched') {
      return {
        tone: 'ok',
        badge: '已适配',
        text: `${build.version} · 指纹 ${shortHash(build.hash)}`,
      };
    }
    if (build.status === 'local-unverified') {
      return {
        tone: 'warn',
        badge: '开发页',
        text: `未登记构建 · 指纹 ${shortHash(build.hash)}`,
      };
    }
    if (build.status === 'unmatched') {
      return {
        tone: 'bad',
        badge: '未适配',
        text: `未知构建 · 指纹 ${shortHash(build.hash)}（已禁用私有 API）`,
      };
    }
    return {
      tone: 'bad',
      badge: '校验失败',
      text: build.reason || '无法读取入口 bundle',
    };
  }

  function channelDiag(capability) {
    if (!capability) return { tone: 'pending', text: '检测中…' };
    const kugou = capability.kugouapi && capability.kugouapi.available;
    const pc = capability.playerControl && capability.playerControl.found;
    let tone = 'ok';
    if (!kugou || !pc) tone = kugou ? 'warn' : 'bad';
    const parts = [
      `kugouapi ${kugou ? '可用' : '缺失'}`,
      `PlayerControl ${pc ? `已定位（${(capability.playerControl.keys || []).length} 项）` : '未找到'}`,
    ];
    return { tone, text: parts.join(' · ') };
  }

  function mediaDiag(capability) {
    if (!capability) return { tone: 'pending', text: '检测中…' };
    const installed = capability.mediaHook && capability.mediaHook.installed;
    return {
      tone: installed ? 'ok' : 'bad',
      text: `${installed ? '已安装' : '未安装'} · 已捕获 ${state.media.events} 条事件`,
    };
  }

  function dataDiag() {
    if (!state.data.loaded) {
      if (state.host.status === 'offline') return { tone: 'pending', text: '本地引擎离线' };
      return { tone: 'pending', text: '加载中…' };
    }
    const c = state.data.counts;
    const hasData = (c.liked_songs || 0) > 0 || (c.history_entries || 0) > 0;
    return {
      tone: hasData ? 'ok' : 'warn',
      text: `喜欢 ${c.liked_songs || 0} · 历史 ${c.history_entries || 0} · 播放 ${c.plays || 0}`,
    };
  }

  function syncDiag() {
    if (state.data.status === 'syncing') {
      const p = state.data.progress;
      const detail = p
        ? `${p.label}${p.total > 0 ? ` ${p.current}/${p.total}` : ''}`
        : '同步中…';
      return { tone: 'pending', text: detail };
    }
    if (state.data.status === 'error') {
      return { tone: 'bad', text: `同步失败：${state.data.lastError || '未知错误'}` };
    }
    if (state.data.status === 'done') {
      const fav = state.data.lastSync && state.data.lastSync.favorites;
      const at = (fav && fav.at) || Date.now();
      return { tone: 'ok', text: `已同步 · ${formatTime(at)}` };
    }
    const fav = state.data.lastSync && state.data.lastSync.favorites;
    if (fav && fav.at) {
      return { tone: 'ok', text: `上次同步 · ${formatTime(fav.at)}` };
    }
    return { tone: 'pending', text: '尚未同步（点击同步数据）' };
  }

  function embedDiag() {
    if (!state.embed.loaded) {
      if (state.host.status === 'offline') return { tone: 'pending', text: '本地引擎离线' };
      return { tone: 'pending', text: '加载中…' };
    }
    const c = state.embed.counts;
    const rt = state.embed.runtime;
    if (rt && !rt.available) {
      return {
        tone: 'bad',
        text: `环境不可用${rt.error ? `：${rt.error}` : '（缺依赖/模型/ffmpeg）'}`,
      };
    }
    const parts = [`已向量化 ${c.embedded_clap || 0} / ${c.total_songs || 0}`];
    if (c.pending) parts.push(`待处理 ${c.pending}`);
    if (c.failed_retryable) parts.push(`重试 ${c.failed_retryable}`);
    if (c.no_audio) parts.push(`无音频 ${c.no_audio}`);
    let tone = 'ok';
    if ((c.pending || 0) > 0) tone = 'warn';
    if (!c.total_songs) tone = 'pending';
    return { tone, text: parts.join(' · ') };
  }

  function embedBuildDiag() {
    if (state.embed.status === 'building') {
      const p = state.embed.progress || {};
      const total = p.total > 0 ? ` ${p.done || 0}/${p.total}` : '';
      return { tone: 'pending', text: `${p.label || '构建中…'}${total}` };
    }
    if (state.embed.status === 'error') {
      return { tone: 'bad', text: `构建失败：${state.embed.lastError || '未知错误'}` };
    }
    const rt = state.embed.runtime || {};
    if (rt.loaded) {
      const dev = rt.provider === 'CUDA' ? 'CUDA' : (rt.provider || 'CPU');
      const when = state.embed.lastEmbedAt ? ` · ${formatTime(state.embed.lastEmbedAt)}` : '';
      return { tone: 'ok', text: `${dev} · v${rt.model_version || 'clap'}${when}` };
    }
    if (state.embed.status === 'done') {
      return { tone: 'ok', text: `已完成 · ${formatTime(state.embed.lastEmbedAt || Date.now())}` };
    }
    if (state.embed.loaded && rt.available) {
      const dev = rt.device && rt.device !== 'auto' ? `（设备 ${rt.device}）` : '';
      return { tone: 'pending', text: `尚未构建${dev}` };
    }
    return { tone: 'pending', text: '等待本地引擎…' };
  }

  function candidateDiag() {
    if (state.candidates.status === 'syncing') {
      return { tone: 'pending', text: state.candidates.message || '同步中…' };
    }
    if (state.candidates.status === 'error') {
      return { tone: 'bad', text: `同步失败：${state.candidates.lastError || '未知错误'}` };
    }
    if (!state.recommend.loaded) {
      if (state.host.status === 'offline') return { tone: 'pending', text: '本地引擎离线' };
      return { tone: 'pending', text: '加载中…' };
    }
    const c = state.recommend.counts || {};
    if (!c.candidates) {
      return { tone: 'pending', text: state.candidates.status === 'done' && state.candidates.message ? state.candidates.message : '尚未同步（点击同步候选）' };
    }
    const suffix = state.candidates.status === 'done' && state.candidates.message ? ` · ${state.candidates.message}` : '';
    return { tone: 'ok', text: `候选 ${c.candidates} 首 · 分组 ${c.candidate_groups || 0} 个${suffix}` };
  }

  function recommendDiag() {
    if (state.recommend.status === 'building') {
      const extra = state.embed.status === 'building' ? '（先补齐特征库）' : '';
      return { tone: 'pending', text: `生成中…${extra}` };
    }
    if (state.recommend.status === 'error') {
      return { tone: 'bad', text: `生成失败：${state.recommend.lastError || '未知错误'}` };
    }
    const snap = state.recommend.snapshot;
    if (snap && Array.isArray(snap.items) && snap.items.length) {
      const st = snap.stats || {};
      return {
        tone: 'ok',
        text: `${snap.date || ''} · ${snap.items.length} 首（${st.familiar || 5}+${st.explore || 15}）· 多样性 ${st.intra_list_diversity ?? '—'} · ${formatTime(snap.generated_at)}`,
      };
    }
    return { tone: 'pending', text: '尚未生成（点击生成推荐）' };
  }

  function hostDiag() {
    if (state.host.status === 'online') {
      const ver = state.host.version ? ` · v${state.host.version}` : '';
      return { tone: 'ok', text: `在线 · ${state.host.latencyMs} ms${ver}` };
    }
    if (state.host.status === 'offline') {
      return { tone: 'bad', text: `离线：${state.host.error || '离线'}` };
    }
    return { tone: 'pending', text: '检测中…' };
  }

  function updateHostAttrs() {
    const cap = state.capability;
    hostEl.dataset.msrSection = 'm3';
    hostEl.dataset.fingerprint = cap && cap.build ? cap.build.status : 'pending';
    hostEl.dataset.buildVersion = (cap && cap.build && cap.build.version) || '';
    hostEl.dataset.buildHash = (cap && cap.build && cap.build.hash) || '';
    hostEl.dataset.gatePlayback = cap && cap.gate ? String(!!cap.gate.playback) : 'false';
    hostEl.dataset.kugouapi = cap ? String(!!(cap.kugouapi && cap.kugouapi.available)) : 'pending';
    hostEl.dataset.playercontrol = cap ? String(!!(cap.playerControl && cap.playerControl.found)) : 'pending';
    hostEl.dataset.mediaHook = cap ? String(!!(cap.mediaHook && cap.mediaHook.installed)) : 'pending';
    hostEl.dataset.mediaEvents = String(state.media.events);
    hostEl.dataset.nativeStatus = state.host.status;
    hostEl.dataset.hostVersion = state.host.version || '';
    hostEl.dataset.hostLatency = state.host.latencyMs == null ? '' : String(state.host.latencyMs);
    hostEl.dataset.hostError = state.host.error || '';
    hostEl.dataset.hostPings = String(state.host.pings);

    const counts = state.data.counts;
    hostEl.dataset.dataLoaded = String(!!state.data.loaded);
    hostEl.dataset.syncStatus = state.data.status;
    hostEl.dataset.syncProgress = state.data.progress
      ? `${state.data.progress.label} ${state.data.progress.current}/${state.data.progress.total}`
      : '';
    hostEl.dataset.syncError = state.data.lastError || '';
    hostEl.dataset.likedCount = String(counts.liked_songs || 0);
    hostEl.dataset.historyCount = String(counts.history_entries || 0);
    hostEl.dataset.playCount = String(counts.plays || 0);
    hostEl.dataset.songCount = String(counts.songs || 0);
    hostEl.dataset.playlistCount = String(counts.playlists || 0);
    hostEl.dataset.mediaHookLast = state.media.last ? String(state.media.last.ev || '') : '';

    const em = state.embed;
    const rt = em.runtime || {};
    const ec = em.counts || {};
    hostEl.dataset.embedStatus = em.status;
    hostEl.dataset.embedLoaded = String(!!em.loaded);
    hostEl.dataset.embedRuntimeAvailable = String(!!rt.available);
    hostEl.dataset.embedModelLoaded = String(!!rt.loaded);
    hostEl.dataset.embedProvider = rt.provider || '';
    hostEl.dataset.embedDevice = rt.device || '';
    hostEl.dataset.embedModel = rt.model_version || '';
    hostEl.dataset.embedDim = String(rt.dim || 512);
    hostEl.dataset.embedTotal = String(ec.total_songs || 0);
    hostEl.dataset.embedClap = String(ec.embedded_clap || 0);
    hostEl.dataset.embedPending = String(ec.pending || 0);
    hostEl.dataset.embedFailedRetryable = String(ec.failed_retryable || 0);
    hostEl.dataset.embedNoaudio = String(ec.no_audio || 0);
    hostEl.dataset.embedProgress = em.progress && (em.progress.label || em.progress.total)
      ? `${em.progress.label || ''} ${em.progress.done || 0}/${em.progress.total || 0}`
      : '';
    hostEl.dataset.embedError = em.lastError || '';
    hostEl.dataset.embedLastAt = em.lastEmbedAt ? String(em.lastEmbedAt) : '';

    const cand = state.candidates;
    const rec = state.recommend;
    const rc = rec.counts || {};
    const snap = rec.snapshot;
    hostEl.dataset.candStatus = cand.status;
    hostEl.dataset.candCount = String(rc.candidates || 0);
    hostEl.dataset.candGroups = String(rc.candidate_groups || 0);
    hostEl.dataset.candMessage = cand.message || '';
    hostEl.dataset.candError = cand.lastError || '';
    hostEl.dataset.recommendStatus = rec.status;
    hostEl.dataset.recommendError = rec.lastError || '';
    hostEl.dataset.snapDate = snap ? String(snap.date || '') : '';
    hostEl.dataset.snapItems = snap ? String((snap.items || []).length) : '0';
    hostEl.dataset.snapExplore = snap && snap.stats ? String(snap.stats.explore ?? '') : '';
    hostEl.dataset.snapFamiliar = snap && snap.stats ? String(snap.stats.familiar ?? '') : '';
    hostEl.dataset.snapDiversity = snap && snap.stats ? String(snap.stats.intra_list_diversity ?? '') : '';
    hostEl.dataset.snapCosine = snap && snap.stats ? String(snap.stats.intra_list_cosine ?? '') : '';
    hostEl.dataset.snapCandidates = snap && snap.stats ? String(snap.stats.candidates_scored ?? '') : '';
    hostEl.dataset.snapClusters = snap && snap.profile ? String(snap.profile.k ?? '') : '';
    hostEl.dataset.snapArtists = snap && snap.stats ? String(snap.stats.artists ?? '') : '';
    hostEl.dataset.snapGenerated = snap ? String(snap.generated_at || '') : '';
    hostEl.dataset.snapSeed = snap ? String(snap.seed ?? '') : '';
  }

  const STYLE = `
    :host { display: block; color: var(--text-color, #333); font-family: inherit; }
    * { box-sizing: border-box; }
    .msr-section {
      margin: 6px 0 34px;
      padding: 20px 22px 18px;
      border: 1px solid var(--border-color, #ffd9e6);
      border-radius: 18px;
      background: linear-gradient(135deg,
        rgba(var(--primary-color-rgb, 255, 105, 180), 0.12),
        rgba(var(--primary-color-rgb, 255, 105, 180), 0.03) 55%,
        var(--background-color, #fff0f5));
      box-shadow: 0 8px 24px rgba(var(--primary-color-rgb, 255, 105, 180), 0.10);
    }
    .msr-head {
      display: flex; justify-content: space-between; align-items: flex-start;
      gap: 16px; flex-wrap: wrap;
    }
    .msr-title {
      margin: 0; display: flex; align-items: center; gap: 8px;
      font-size: 22px; font-weight: 700; line-height: 1.25;
      color: var(--primary-color, #ff69b4);
    }
    .msr-spark { font-size: 18px; }
    .msr-badge {
      font-size: 11px; font-weight: 700; line-height: 1; padding: 4px 8px;
      border-radius: 999px; color: #fff; background: var(--primary-color, #ff69b4);
      letter-spacing: .02em;
    }
    .msr-sub { margin: 6px 0 0; font-size: 13px; opacity: .72; }
    .msr-status {
      display: inline-flex; align-items: center; gap: 7px;
      padding: 5px 12px; border-radius: 999px; font-size: 12px; font-weight: 600;
      border: 1px solid var(--border-color, #ffd9e6);
      background: var(--background-color, #fff0f5); white-space: nowrap;
    }
    .msr-dot { width: 8px; height: 8px; border-radius: 50%; background: #f59e0b; }
    .msr-status.online .msr-dot { background: #22c55e; }
    .msr-status.offline .msr-dot { background: #ef4444; }
    .msr-body {
      display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(280px, 1fr);
      gap: 16px; margin-top: 16px;
    }
    @media (max-width: 860px) { .msr-body { grid-template-columns: 1fr; } }
    .msr-placeholder {
      border: 1px dashed rgba(var(--primary-color-rgb, 255, 105, 180), 0.45);
      border-radius: 14px; padding: 18px 18px 16px;
      background: var(--background-color, #fff0f5);
    }
    .msr-placeholder-title { font-size: 15px; font-weight: 700; }
    .msr-placeholder-desc {
      margin-top: 7px; font-size: 13px; line-height: 1.65; opacity: .78;
    }
    .msr-slots { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
    .msr-slot {
      font-size: 12px; font-weight: 600; padding: 4px 10px; border-radius: 999px;
      color: var(--primary-color, #ff69b4);
      background: rgba(var(--primary-color-rgb, 255, 105, 180), 0.13);
    }
    .msr-diag {
      border: 1px solid var(--border-color, #ffd9e6); border-radius: 14px;
      padding: 14px 16px; background: var(--background-color, #fff0f5);
      font-size: 12.5px; line-height: 1.5;
    }
    .msr-diag-head {
      display: flex; align-items: center; justify-content: space-between;
      gap: 8px; margin-bottom: 8px; font-weight: 700; font-size: 13px;
    }
    .msr-actions { display: inline-flex; gap: 6px; flex-wrap: wrap; justify-content: flex-end; }
    .msr-refresh {
      border: 1px solid var(--border-color, #ffd9e6); border-radius: 999px;
      background: transparent; color: inherit; font: inherit; font-size: 11.5px;
      padding: 2px 9px; cursor: pointer; opacity: .85;
    }
    .msr-refresh:hover:not(:disabled) { opacity: 1; border-color: var(--primary-color, #ff69b4); }
    .msr-refresh:disabled { opacity: .45; cursor: default; }
    .msr-refresh.primary {
      border-color: rgba(var(--primary-color-rgb, 255, 105, 180), 0.55);
      color: var(--primary-color, #ff69b4); font-weight: 600;
    }
    .msr-row {
      display: flex; justify-content: space-between; align-items: baseline;
      gap: 12px; padding: 5px 0; border-top: 1px solid rgba(var(--primary-color-rgb, 255, 105, 180), 0.10);
    }
    .msr-row:first-of-type { border-top: none; }
    .msr-label { opacity: .62; white-space: nowrap; }
    .msr-value { text-align: right; font-weight: 600; word-break: break-word; }
    .msr-value.ok { color: #16a34a; }
    .msr-value.warn { color: #d97706; }
    .msr-value.bad { color: #dc2626; }
    .msr-value.pending { opacity: .65; }
    .msr-foot { margin-top: 12px; font-size: 11.5px; opacity: .5; }
    .msr-snap {
      border: 1px solid var(--border-color, #ffd9e6); border-radius: 14px;
      padding: 14px 16px 12px; background: var(--background-color, #fff0f5);
    }
    .msr-snap-head {
      display: flex; justify-content: space-between; align-items: baseline;
      gap: 10px; flex-wrap: wrap; margin-bottom: 10px;
    }
    .msr-snap-title { font-size: 14px; font-weight: 700; }
    .msr-snap-stats { font-size: 11.5px; opacity: .62; }
    .msr-rec-list {
      list-style: none; margin: 0; padding: 0;
      display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 4px 16px;
    }
    @media (max-width: 900px) { .msr-rec-list { grid-template-columns: 1fr; } }
    .msr-rec-item {
      display: flex; align-items: baseline; gap: 8px;
      padding: 5px 0; border-top: 1px solid rgba(var(--primary-color-rgb, 255, 105, 180), 0.10);
      font-size: 12.5px; line-height: 1.45;
    }
    .msr-rec-pos { width: 18px; text-align: right; opacity: .45; font-variant-numeric: tabular-nums; flex: none; }
    .msr-rec-main { flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .msr-rec-title { font-weight: 600; }
    .msr-rec-artist { opacity: .62; margin-left: 5px; }
    .msr-rec-reason {
      flex: 1 1 auto; min-width: 0; text-align: right; opacity: .68; font-size: 11.5px;
      overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
    }
    .msr-rec-item.explore .msr-rec-title { color: var(--primary-color, #ff69b4); }
    .msr-new {
      font-size: 10px; padding: 2px 6px; border-radius: 999px;
      color: #fff; background: var(--primary-color, #ff69b4); flex: none;
    }
  `;

  function buildSnapshotHtml(snap) {
    const items = Array.isArray(snap.items) ? snap.items : [];
    const stats = snap.stats || {};
    const profile = snap.profile || {};
    const rows = items.map((it) => `
      <li class="msr-rec-item ${it.explore ? 'explore' : ''}">
        <span class="msr-rec-pos">${esc(it.pos)}</span>
        <span class="msr-rec-main"><span class="msr-rec-title">${esc(it.title || '未知歌曲')}</span><span class="msr-rec-artist">${esc(it.artist || '')}</span></span>
        <span class="msr-rec-reason" title="${esc(it.reason || '')}">${esc(it.reason || '')}</span>
        ${it.explore ? '<span class="msr-new">新</span>' : ''}
      </li>`).join('');
    return `
      <div class="msr-snap">
        <div class="msr-snap-head">
          <span class="msr-snap-title">今日推荐快照 · ${esc(snap.date || '')} · ${items.length} 首（${esc(stats.familiar ?? 5)} 熟悉 + ${esc(stats.explore ?? 15)} 探索）</span>
          <span class="msr-snap-stats">候选 ${esc(stats.candidates_scored ?? '—')} · ${esc(profile.k ?? 0)} 簇 · 平均余弦 ${esc(stats.intra_list_cosine ?? '—')} · 多样性 ${esc(stats.intra_list_diversity ?? '—')}</span>
        </div>
        <ol class="msr-rec-list">${rows}</ol>
      </div>`;
  }

  function render() {
    updateHostAttrs();

    const build = buildDiag(state.capability);
    const channel = channelDiag(state.capability);
    const media = mediaDiag(state.capability);
    const data = dataDiag();
    const sync = syncDiag();
    const embed = embedDiag();
    const embedBuild = embedBuildDiag();
    const candidate = candidateDiag();
    const recommend = recommendDiag();
    const host = hostDiag();

    const statusClass = state.host.status === 'online'
      ? 'online'
      : (state.host.status === 'offline' ? 'offline' : 'checking');
    const statusLabel = state.host.status === 'online'
      ? '本地引擎在线'
      : (state.host.status === 'offline' ? '本地引擎离线' : '本地引擎检测中');
    const busy = state.data.status === 'syncing'
      || state.embed.status === 'building'
      || state.candidates.status === 'syncing'
      || state.recommend.status === 'building';
    const offline = state.host.status !== 'online';
    const syncDisabled = busy || offline;
    const embedDisabled = busy || offline;
    const candidateDisabled = busy || offline;
    const recommendDisabled = busy || offline;

    const snap = state.recommend.snapshot;
    const hasSnapshot = snap && Array.isArray(snap.items) && snap.items.length > 0;
    const mainPanel = hasSnapshot ? buildSnapshotHtml(snap) : `
      <div class="msr-placeholder">
        <div class="msr-placeholder-title">推荐快照尚未生成</div>
        <div class="msr-placeholder-desc">
          M3 每日快照管线已就绪：多兴趣画像（k-means 多质心）+ CLAP 内容相似 + 频率/共现/热度打分 + Thompson 探索 + MMR 重排。
          点击「同步候选」拉取候选池，再点「生成推荐」固化今天的 20 首（5 熟悉 + 15 探索）；M4 将升级为卡片式交互。
        </div>
        <div class="msr-slots">
          <span class="msr-slot">5 首熟悉</span>
          <span class="msr-slot">15 首探索</span>
          <span class="msr-slot">CLAP 512 维</span>
          <span class="msr-slot">每天 00:05 固化</span>
        </div>
      </div>`;

    shadow.innerHTML = `
      <style>${STYLE}</style>
      <section class="msr-section" aria-label="算法推荐">
        <header class="msr-head">
          <div>
            <h2 class="msr-title">
              <span class="msr-spark" aria-hidden="true">✦</span>
              <span>算法推荐</span>
              <span class="msr-badge">M3</span>
            </h2>
            <p class="msr-sub">本地智能推荐 · 每日 20 首（5 熟悉 + 15 探索）· 全部在本地计算</p>
          </div>
          <div class="msr-status ${statusClass}">
            <span class="msr-dot" aria-hidden="true"></span>
            <span>${esc(statusLabel)}</span>
          </div>
        </header>
        <div class="msr-body">
          ${mainPanel}
          <aside class="msr-diag" aria-label="运行诊断">
            <div class="msr-diag-head">
              <span>运行诊断</span>
              <span class="msr-actions">
                <button class="msr-refresh primary" type="button" data-msr-action="sync" ${syncDisabled ? 'disabled' : ''}>同步数据</button>
                <button class="msr-refresh" type="button" data-msr-action="candidates" ${candidateDisabled ? 'disabled' : ''}>同步候选</button>
                <button class="msr-refresh" type="button" data-msr-action="embed" ${embedDisabled ? 'disabled' : ''}>构建特征库</button>
                <button class="msr-refresh primary" type="button" data-msr-action="recommend" ${recommendDisabled ? 'disabled' : ''}>生成推荐</button>
                <button class="msr-refresh" type="button" data-msr-action="refresh">刷新</button>
              </span>
            </div>
            <div class="msr-row">
              <span class="msr-label">构建适配</span>
              <span class="msr-value ${build.tone}">${esc(build.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">接口通道</span>
              <span class="msr-value ${channel.tone}">${esc(channel.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">播放钩子</span>
              <span class="msr-value ${media.tone}">${esc(media.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">听歌数据</span>
              <span class="msr-value ${data.tone}">${esc(data.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">同步状态</span>
              <span class="msr-value ${sync.tone}">${esc(sync.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">特征库</span>
              <span class="msr-value ${embed.tone}">${esc(embed.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">向量构建</span>
              <span class="msr-value ${embedBuild.tone}">${esc(embedBuild.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">候选池</span>
              <span class="msr-value ${candidate.tone}">${esc(candidate.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">推荐快照</span>
              <span class="msr-value ${recommend.tone}">${esc(recommend.text)}</span>
            </div>
            <div class="msr-row">
              <span class="msr-label">本地引擎</span>
              <span class="msr-value ${host.tone}">${esc(host.text)}</span>
            </div>
            <div class="msr-foot">M3 候选召回 + 打分重排 · 数据/向量/快照仅保存在本机 SQLite</div>
          </aside>
        </div>
      </section>
    `;
  }

  // ---------------------------------------------------------------------------
  // Mounting / route handling
  // ---------------------------------------------------------------------------
  let ensureTimer = null;

  function findHomeAnchor() {
    const anchor = document.querySelector('#app section.home-recommendations-section') ||
      document.querySelector('section.home-recommendations-section');
    if (!anchor || !anchor.parentElement) return null;
    return { anchor, parent: anchor.parentElement };
  }

  function ensure() {
    ensureTimer = null;

    if (isLyricsWindow() || !isHomeRoute()) {
      if (hostEl.isConnected) hostEl.remove();
      state.mounted = false;
      return;
    }

    if (state.mounted && !hostEl.isConnected) {
      state.mounted = false;
    }

    const spot = findHomeAnchor();
    if (!spot) {
      if (hostEl.isConnected) hostEl.remove();
      state.mounted = false;
      return;
    }

    if (hostEl.parentElement !== spot.parent || hostEl.previousElementSibling !== spot.anchor) {
      spot.parent.insertBefore(hostEl, spot.anchor.nextSibling);
    }

    if (!state.mounted) {
      state.mounted = true;
      capRetries = 0;
      render();
      requestCapability();
      checkHost('mount');
    }
  }

  function scheduleEnsure() {
    if (ensureTimer) return;
    ensureTimer = setTimeout(ensure, 16);
  }

  window.addEventListener('hashchange', scheduleEnsure);
  window.addEventListener('popstate', scheduleEnsure);

  const observer = new MutationObserver(scheduleEnsure);
  observer.observe(document.documentElement, { childList: true, subtree: true });

  // Safety net for late Vue renders / route transitions.
  setInterval(ensure, 2000);
  setInterval(() => {
    if (!state.mounted || document.hidden) return;
    checkHost('timer');
  }, PING_INTERVAL_MS);

  ensure();
})();
