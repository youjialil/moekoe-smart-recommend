// MoeKoe 智能推荐 — nativeHost bridge (hidden extension window)
// Loaded by electron/extensions/nativeHostManager.js as chrome-extension://<id>/bridge.html
// with preload.cjs, so window.electronAPI.nativeHost is available here but not in the
// background service worker. Relays messages between the SW and the Python host.
(() => {
  'use strict';

  const HOST_ID = 'engine';
  const api = window.electronAPI && window.electronAPI.nativeHost;
  let port = null;
  let reconnectTimer = null;

  function post(msg) {
    if (!port) return;
    try {
      port.postMessage(msg);
    } catch (_) {
      // Service worker may be restarting; onDisconnect will reconnect.
    }
  }

  function scheduleReconnect() {
    if (reconnectTimer) return;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      connect();
    }, 800);
  }

  async function handleMessage(msg) {
    if (!msg || typeof msg !== 'object') return;
    if (msg.kind === 'send') {
      let result;
      if (!api) {
        result = { success: false, message: 'electronAPI.nativeHost 不可用' };
      } else {
        try {
          result = await api.send(HOST_ID, msg.payload);
        } catch (err) {
          result = { success: false, message: String((err && err.message) || err) };
        }
      }
      post({ kind: 'send-result', id: msg.id, result });
    }
  }

  function connect() {
    try {
      port = chrome.runtime.connect({ name: 'native-bridge' });
    } catch (_) {
      port = null;
      scheduleReconnect();
      return;
    }

    post({
      kind: 'bridge-ready',
      ts: Date.now(),
      apiAvailable: !!(api && typeof api.send === 'function' && typeof api.onMessage === 'function'),
    });

    port.onMessage.addListener((msg) => {
      handleMessage(msg).catch(() => {});
    });

    port.onDisconnect.addListener(() => {
      port = null;
      scheduleReconnect();
    });
  }

  if (api && typeof api.onMessage === 'function') {
    api.onMessage((payload) => {
      // Payload from main: { hostId, message }
      if (!payload || payload.hostId !== HOST_ID) return;
      post({ kind: 'host-message', message: payload.message });
    });
  } else {
    console.warn('[msr-bridge] electronAPI.nativeHost 不可用');
  }

  connect();
})();
