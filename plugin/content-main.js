// MoeKoe 智能推荐 — MAIN world content script (run_at: document_start)
// 1. installs the playback hook before the app creates its off-screen Audio (Spike 5)
// 2. probes window.kugouapi / PlayerControl.exposed / build fingerprint (Spike 1, Spike 4)
// 3. answers isolated-world requests over window.postMessage
(() => {
  'use strict';

  const CHANNEL = 'moekoe-smart-recommend';
  const MEDIA_HOOK_FLAG = Symbol.for('moekoe.smart-recommend.media-hook');
  const MAX_COMPONENT_NODES = 12000;

  // Entry bundle SHA-256 -> known build. The fingerprint gate keeps private API use
  // (PlayerControl.exposed, added in M4) safe across MoeKoeMusic updates.
  // Unknown packaged builds are rejected; only loopback dev pages may run unverified.
  const KNOWN_BUILDS = Object.freeze({
    '3ea79a95565929dd13e00e4bdef1578a659629b44bc3f5d2c2c2f05778b12d48': {
      version: '1.7.3',
      script: 'index-D5uLXuaf.js',
    },
    'fbf01072884f4c374df3563f60afb3aa069e4fb57f69f27c140dec42e65d0715': {
      version: '1.7.3',
      script: null,
    },
    '5a10f8495131c0f9ecc809937d9b2b246fbf55f36a0af3bf8a01b24fbbf1d3ee': {
      version: '1.7.2',
      script: 'index-8oha73DT.js',
    },
  });

  function isEligiblePage(loc) {
    if (loc.protocol === 'file:') {
      return /\/dist\/index\.html$/.test(loc.pathname) && loc.pathname.includes('app.asar');
    }
    if (loc.protocol === 'http:') {
      return (loc.hostname === '127.0.0.1' || loc.hostname === 'localhost');
    }
    return false;
  }

  function isLyricsWindow(loc) {
    const hash = typeof loc.hash === 'string' ? loc.hash : '';
    const route = hash.replace(/^#\/?/, '').split(/[?/]/)[0].trim().toLowerCase();
    return route === 'lyrics';
  }

  if (window.top !== window) return;
  if (!isEligiblePage(window.location) || isLyricsWindow(window.location)) return;

  // ---------------------------------------------------------------------------
  // postMessage bridge
  // ---------------------------------------------------------------------------
  function postToIsolated(type, payload) {
    try {
      window.postMessage({ source: CHANNEL, dir: 'main->iso', type, payload }, '*');
    } catch (_) {
      // Never let diagnostic plumbing break the host page.
    }
  }

  // ---------------------------------------------------------------------------
  // Playback hook (Spike 5)
  // ---------------------------------------------------------------------------
  function installMediaHook() {
    if (window[MEDIA_HOOK_FLAG]) return true;
    const seen = new WeakSet();

    const emitMediaEvent = (ev, el) => {
      try {
        postToIsolated('media-event', {
          t: Date.now(),
          ev,
          // Prefer el.src: when the app switches tracks it assigns audio.src before
          // calling play(), while el.currentSrc still points at the previous track.
          src: String(el.src || el.currentSrc || '').slice(0, 200),
          currentTime: Number.isFinite(el.currentTime) ? +el.currentTime.toFixed(2) : 0,
          duration: Number.isFinite(el.duration) ? +el.duration.toFixed(1) : null,
          paused: !!el.paused,
        });
      } catch (_) {
        // ignore
      }
    };

    const attach = (el) => {
      if (!el || seen.has(el)) return;
      seen.add(el);
      ['playing', 'pause', 'ended', 'waiting', 'error'].forEach((ev) => {
        try {
          el.addEventListener(ev, () => emitMediaEvent(ev, el));
        } catch (_) {
          // ignore
        }
      });
      let lastTimeupdate = 0;
      try {
        el.addEventListener('timeupdate', () => {
          const now = Date.now();
          if (now - lastTimeupdate >= 5000 && !el.paused) {
            lastTimeupdate = now;
            emitMediaEvent('timeupdate', el);
          }
        });
      } catch (_) {
        // ignore
      }
    };

    try {
      const proto = window.HTMLMediaElement && window.HTMLMediaElement.prototype;
      if (proto) {
        const origPlay = proto.play;
        proto.play = function patchedPlay(...args) {
          try {
            attach(this);
            emitMediaEvent('play()', this);
          } catch (_) {
            // ignore
          }
          return origPlay.apply(this, args);
        };

        const origPause = proto.pause;
        proto.pause = function patchedPause(...args) {
          try {
            attach(this);
            emitMediaEvent('pause()', this);
          } catch (_) {
            // ignore
          }
          return origPause.apply(this, args);
        };
      }

      const OrigAudio = window.Audio;
      if (typeof OrigAudio === 'function') {
        function PatchedAudio(...args) {
          const el = new OrigAudio(...args);
          try {
            attach(el);
          } catch (_) {
            // ignore
          }
          return el;
        }
        PatchedAudio.prototype = OrigAudio.prototype;
        try {
          Object.setPrototypeOf(PatchedAudio, OrigAudio);
        } catch (_) {
          // ignore
        }
        window.Audio = PatchedAudio;
      }
    } catch (err) {
      console.warn('[msr-main] media hook install failed', err);
      return false;
    }

    try {
      Object.defineProperty(window, MEDIA_HOOK_FLAG, {
        value: true,
        enumerable: false,
        configurable: false,
      });
    } catch (_) {
      // ignore
    }
    return true;
  }

  const mediaHookInstalled = installMediaHook();

  // ---------------------------------------------------------------------------
  // Build fingerprint (SHA-256 of the entry bundle)
  // ---------------------------------------------------------------------------
  const buildCache = new Map();

  function sha256Hex(buffer) {
    return crypto.subtle.digest('SHA-256', buffer).then((digest) => (
      [...new Uint8Array(digest)].map((v) => v.toString(16).padStart(2, '0')).join('')
    ));
  }

  async function verifyBuild(loc) {
    const scripts = [...document.querySelectorAll('script[type="module"][src]')];
    if (scripts.length !== 1) {
      return {
        ok: false,
        status: 'error',
        reason: 'entry_script_not_unique',
        count: scripts.length,
      };
    }

    let url;
    try {
      url = new URL(scripts[0].src, loc.href);
    } catch (_) {
      return { ok: false, status: 'error', reason: 'bad_entry_url' };
    }

    const localFile = loc.protocol === 'file:';
    if (localFile) {
      const dir = loc.pathname.slice(0, loc.pathname.lastIndexOf('/') + 1);
      if (
        url.protocol !== 'file:' ||
        url.host ||
        !url.pathname.startsWith(dir) ||
        !/^(?:assets\/)?[\w.-]+\.m?js$/.test(url.pathname.slice(dir.length))
      ) {
        return { ok: false, status: 'error', reason: 'entry_script_outside_app' };
      }
    } else if (loc.protocol === 'http:' && (loc.hostname === '127.0.0.1' || loc.hostname === 'localhost')) {
      if (url.origin !== loc.origin) {
        return { ok: false, status: 'error', reason: 'entry_script_cross_origin' };
      }
    } else {
      return { ok: false, status: 'error', reason: 'page_not_eligible' };
    }

    const scriptName = url.pathname.split('/').pop();
    const cacheKey = url.href;
    if (!buildCache.has(cacheKey)) {
      buildCache.set(
        cacheKey,
        (async () => {
          try {
            const response = await fetch(url.href, { cache: 'no-store' });
            if (!response.ok) throw new Error(`HTTP ${response.status}`);
            const buffer = await response.arrayBuffer();
            const hash = await sha256Hex(buffer);
            const known = KNOWN_BUILDS[hash] || null;
            const isDevPage = !localFile;
            if (known) {
              return {
                ok: true,
                status: 'matched',
                hash,
                version: known.version,
                script: scriptName,
                bytes: buffer.byteLength,
              };
            }
            if (isDevPage) {
              return {
                ok: true,
                status: 'local-unverified',
                hash,
                version: 'dev',
                script: scriptName,
                bytes: buffer.byteLength,
              };
            }
            return {
              ok: false,
              status: 'unmatched',
              hash,
              version: null,
              script: scriptName,
              bytes: buffer.byteLength,
            };
          } catch (err) {
            return {
              ok: false,
              status: 'error',
              reason: String((err && err.message) || err),
              script: scriptName,
            };
          }
        })(),
      );
    }
    return buildCache.get(cacheKey);
  }

  // ---------------------------------------------------------------------------
  // Capability probe
  // ---------------------------------------------------------------------------
  function unref(value) {
    return value && value.__v_isRef === true ? value.value : value;
  }

  function probePlayerControl() {
    try {
      const appEl = [...document.querySelectorAll('[id="app"]')]
        .find((el) => el.isConnected && el.__vue_app__ && el._vnode);
      if (!appEl) return { found: false, reason: 'app_not_mounted' };

      const stack = [appEl._vnode];
      const seen = new Set();
      let found = null;
      while (stack.length > 0) {
        const vnode = stack.pop();
        if (!vnode || typeof vnode !== 'object' || seen.has(vnode)) continue;
        seen.add(vnode);
        if (seen.size > MAX_COMPONENT_NODES) break;
        if (Array.isArray(vnode)) {
          stack.push(...vnode);
          continue;
        }
        if (vnode.suspense && vnode.suspense.activeBranch) {
          stack.push(vnode.suspense.activeBranch);
          continue;
        }
        const component = vnode.component;
        if (component) {
          if (component.type && component.type.__name === 'PlayerControl' && component.exposed) {
            found = component;
          }
          stack.push(component.subTree);
        } else if (Array.isArray(vnode.children)) {
          stack.push(...vnode.children);
        }
      }

      if (!found || !found.exposed) {
        return { found: false, reason: 'component_not_found' };
      }
      const exposed = found.exposed;
      return {
        found: true,
        keys: Object.keys(exposed).sort(),
        playing: !!unref(exposed.playing),
      };
    } catch (err) {
      return { found: false, reason: 'probe_error', error: String((err && err.message) || err) };
    }
  }

  async function probeCapability() {
    const loc = window.location;
    const build = await verifyBuild(loc);
    const kugouapi = window.kugouapi;
    const playerControl = probePlayerControl();

    return {
      page: { href: loc.href, hash: loc.hash, protocol: loc.protocol },
      mediaHook: { installed: mediaHookInstalled && !!window[MEDIA_HOOK_FLAG] },
      kugouapi: {
        available: !!(kugouapi && typeof kugouapi.request === 'function'),
        frozen: kugouapi ? Object.isFrozen(kugouapi) : null,
      },
      playerControl,
      build,
      gate: {
        playback: build.ok === true,
        reason: build.ok === true ? 'ok' : (build.status || 'unverified'),
      },
      probedAt: Date.now(),
    };
  }

  // ---------------------------------------------------------------------------
  // kugouapi proxy (M1)
  // ---------------------------------------------------------------------------
  function buildAuthHeaders() {
    let data = null;
    try {
      data = JSON.parse(localStorage.getItem('MoeData') || '{}');
    } catch (_) {
      data = {};
    }
    const user = (data && data.UserInfo) || {};
    const device = (data && data.Device) || {};
    const parts = [];
    if (user.token) parts.push('token=' + user.token);
    if (user.userid) parts.push('userid=' + user.userid);
    if (user.t1) parts.push('t1=' + user.t1);
    if (device.dfid) parts.push('dfid=' + device.dfid);
    if (device.mid) parts.push('KUGOU_API_MID=' + device.mid);
    if (device.guid) parts.push('KUGOU_API_GUID=' + device.guid);
    if (device.serverDev) parts.push('KUGOU_API_DEV=' + device.serverDev);
    if (device.mac) parts.push('KUGOU_API_MAC=' + device.mac);
    return parts.length ? { Authorization: parts.join(';') } : {};
  }

  async function handleKgRequest(payload) {
    const id = payload && payload.id;
    try {
      const path = payload && payload.path;
      if (typeof path !== 'string' || !path.startsWith('/')) {
        throw new Error('invalid kugouapi path');
      }
      if (!window.kugouapi || typeof window.kugouapi.request !== 'function') {
        throw new Error('kugouapi 不可用');
      }
      const params = (payload && payload.params) || {};
      const response = await window.kugouapi.request(path, {
        params,
        headers: buildAuthHeaders(),
      });
      postToIsolated('kg-response', {
        id,
        ok: true,
        result: {
          status: response && response.status != null ? response.status : null,
          body: response && response.body != null ? response.body : null,
        },
      });
    } catch (err) {
      postToIsolated('kg-response', {
        id,
        ok: false,
        error: String((err && err.message) || err),
      });
    }
  }

  // ---------------------------------------------------------------------------
  // Isolated-world RPC
  // ---------------------------------------------------------------------------
  async function handleIsolatedMessage(msg) {
    if (msg.type === 'hello') {
      postToIsolated('main-ready', { ts: Date.now() });
      return;
    }
    if (msg.type === 'get-capability') {
      const capability = await probeCapability();
      postToIsolated('capability', capability);
      return;
    }
    if (msg.type === 'kg-request') {
      await handleKgRequest(msg.payload || {});
    }
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window) return;
    const data = event.data;
    if (!data || data.source !== CHANNEL || data.dir !== 'iso->main') return;
    handleIsolatedMessage(data).catch((err) => {
      console.warn('[msr-main] RPC failed', err);
    });
  });

  // Announce once the DOM is parsed so the isolated script can pick it up quickly.
  const announce = () => postToIsolated('main-ready', { ts: Date.now() });
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', announce, { once: true });
  } else {
    announce();
  }
})();
