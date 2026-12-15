// MoeKoe 智能推荐 — background service worker
// Routes request/response messages between content scripts and the nativeHost.
//
// Primary transport: hidden bridge extension page -> window.electronAPI.nativeHost.send()
//   -> stdin/stdout JSON Lines (official MoeKoe nativeHost protocol).
// Fallback transport: loopback HTTP RPC on 127.0.0.1:47610 -> host.py (same process,
//   same dispatcher). Used when the bridge page is unavailable or lacks electronAPI,
//   which happens intermittently in Electron 42.11.18 on chrome-extension:// pages.
'use strict';

const HOST_ID = 'engine';
const BRIDGE_WAIT_MS = 1200;
const DEFAULT_TIMEOUT_MS = 8000;
const HTTP_URL = 'http://127.0.0.1:47610/rpc';
const HTTP_TOKEN = 'msr-local-http-v1';

let bridgePort = null;
let bridgeApiAvailable = false;
const bridgeWaiters = [];
const inflight = new Map();
let counter = 0;

function nextId() {
  counter += 1;
  return `req-${Date.now().toString(36)}-${counter}`;
}

function waitForBridge(timeoutMs) {
  if (bridgePort && bridgeApiAvailable) return Promise.resolve(true);
  return new Promise((resolve) => {
    const entry = { done: false };
    const timer = setTimeout(() => {
      if (entry.done) return;
      entry.done = true;
      const idx = bridgeWaiters.indexOf(entry);
      if (idx >= 0) bridgeWaiters.splice(idx, 1);
      resolve(false);
    }, timeoutMs);
    entry.fire = () => {
      if (entry.done) return;
      entry.done = true;
      clearTimeout(timer);
      resolve(true);
    };
    bridgeWaiters.push(entry);
  });
}

function rejectInflight(error) {
  for (const [id, item] of [...inflight.entries()]) {
    clearTimeout(item.timer);
    inflight.delete(id);
    item.resolve({ ok: false, error, transportFailed: true });
  }
}

function flushInflight() {
  if (!bridgePort || !bridgeApiAvailable) return;
  for (const [id, item] of [...inflight.entries()]) {
    if (item.sent) continue;
    item.sent = true;
    try {
      // Payload is forwarded verbatim to window.electronAPI.nativeHost.send(hostId, payload).
      bridgePort.postMessage({ kind: 'send', id, payload: item.payload });
    } catch (err) {
      clearTimeout(item.timer);
      inflight.delete(id);
      item.resolve({
        ok: false,
        transportFailed: true,
        error: { code: 'bridge_send_failed', message: String((err && err.message) || err) },
      });
    }
  }
}

function requestViaBridge(method, params, timeoutMs) {
  const id = nextId();
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      inflight.delete(id);
      resolve({ ok: false, error: { code: 'timeout', message: '本地引擎响应超时' } });
    }, timeoutMs);

    inflight.set(id, {
      resolve,
      timer,
      payload: { id, method, params: params || {} },
      sent: false,
    });
    flushInflight();
  });
}

async function requestViaHttp(method, params, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    const response = await fetch(HTTP_URL, {
      method: 'POST',
      headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
      body: JSON.stringify({
        token: HTTP_TOKEN,
        id: nextId(),
        method,
        params: params || {},
      }),
      signal: controller.signal,
    });
    if (!response.ok) {
      return { ok: false, error: { code: 'http_status', message: `本地引擎 HTTP ${response.status}` } };
    }
    const data = await response.json();
    if (data && data.ok === true) return { ok: true, result: data.result };
    return {
      ok: false,
      error: (data && data.error) || { code: 'host_error', message: '本地程序返回错误' },
    };
  } catch (err) {
    if (err && err.name === 'AbortError') {
      return { ok: false, error: { code: 'timeout', message: '本地引擎响应超时' } };
    }
    return {
      ok: false,
      error: {
        code: 'host_unreachable',
        message: '本地引擎不可达（请在设置→插件中授权并启动本地程序）',
      },
    };
  } finally {
    clearTimeout(timer);
  }
}

async function hostRequest(method, params, opts) {
  const timeoutMs = (opts && opts.timeoutMs) || DEFAULT_TIMEOUT_MS;

  const bridgeReady = await waitForBridge(BRIDGE_WAIT_MS);
  if (bridgeReady && bridgePort && bridgeApiAvailable) {
    const result = await requestViaBridge(method, params, timeoutMs);
    if (!result.transportFailed) return result;
    // Bridge failed at transport level (e.g. electronAPI.nativeHost missing): fall through to HTTP.
  }

  return requestViaHttp(method, params, timeoutMs);
}

chrome.runtime.onConnect.addListener((port) => {
  if (port.name !== 'native-bridge') return;
  bridgePort = port;
  bridgeApiAvailable = false;

  while (bridgeWaiters.length > 0) {
    const waiter = bridgeWaiters.shift();
    if (waiter && bridgeApiAvailable) waiter.fire();
  }

  port.onMessage.addListener((msg) => {
    if (!msg || typeof msg !== 'object') return;

    if (msg.kind === 'bridge-ready') {
      bridgeApiAvailable = !!msg.apiAvailable;
      if (bridgeApiAvailable) {
        while (bridgeWaiters.length > 0) {
          const waiter = bridgeWaiters.shift();
          if (waiter) waiter.fire();
        }
        flushInflight();
      }
    } else if (msg.kind === 'send-result') {
      if (!msg.result || msg.result.success !== true) {
        const item = inflight.get(msg.id);
        if (item) {
          clearTimeout(item.timer);
          inflight.delete(msg.id);
          item.resolve({
            ok: false,
            transportFailed: true,
            error: {
              code: 'send_failed',
              message: (msg.result && msg.result.message) || '本地程序发送失败',
            },
          });
        }
      }
    } else if (msg.kind === 'host-message') {
      const message = msg.message;
      if (!message || typeof message !== 'object') return;
      const item = inflight.get(message.id);
      if (!item) return;
      clearTimeout(item.timer);
      inflight.delete(message.id);
      if (message.ok === true) {
        item.resolve({ ok: true, result: message.result });
      } else {
        item.resolve({
          ok: false,
          error: message.error || { code: 'host_error', message: '本地程序返回错误' },
        });
      }
    }
  });

  port.onDisconnect.addListener(() => {
    if (bridgePort === port) {
      bridgePort = null;
      bridgeApiAvailable = false;
    }
    rejectInflight({ code: 'bridge_disconnected', message: '本地引擎桥接断开' });
  });
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  if (!message || typeof message !== 'object') return undefined;

  if (message.type === 'host:request') {
    hostRequest(message.method, message.params, { timeoutMs: message.timeoutMs })
      .then(sendResponse)
      .catch((err) => sendResponse({
        ok: false,
        error: { code: 'internal', message: String((err && err.message) || err) },
      }));
    return true;
  }

  if (message.type === 'sw:ping') {
    sendResponse({
      ok: true,
      result: {
        sw: true,
        bridgeConnected: !!bridgePort,
        bridgeApiAvailable,
        ts: Date.now(),
      },
    });
    return undefined;
  }

  return undefined;
});
