import json, time
from cdp import CDP
c = CDP()
c.send("Page.enable")
hook = r'''
(() => {
  const log = [];
  window.__mediaLog = log;
  const seen = new WeakSet();
  const desc = (el) => ({src: (el.currentSrc || el.src || '').slice(0, 120), ct: +el.currentTime.toFixed(2), dur: isFinite(el.duration) ? +el.duration.toFixed(1) : null, paused: el.paused});
  const attach = (el) => {
    if (seen.has(el)) return; seen.add(el);
    ['playing','pause','ended','waiting','error'].forEach(ev => el.addEventListener(ev, () => log.push({t: Date.now(), ev, ...desc(el)})));
  };
  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function(...a) {
    attach(this);
    log.push({t: Date.now(), ev: 'play()', ...desc(this)});
    return origPlay.apply(this, a);
  };
  const origPause = HTMLMediaElement.prototype.pause;
  HTMLMediaElement.prototype.pause = function(...a) {
    attach(this);
    log.push({t: Date.now(), ev: 'pause()', ...desc(this)});
    return origPause.apply(this, a);
  };
  const AudioOrig = window.Audio;
  window.Audio = function(...a) { const el = new AudioOrig(...a); attach(el); return el; };
  window.Audio.prototype = AudioOrig.prototype;
})();
'''
r = c.send("Page.addScriptToEvaluateOnNewDocument", source=hook)
print("script id:", r.get("identifier"))
c.send("Page.reload")
time.sleep(9)
print("after reload:", c.ev("({href: location.href, hasLog: Array.isArray(window.__mediaLog), hasKugou: 'kugouapi' in window, hasPc: !!document.querySelector('#app')?.__vue_app__})"))
# call playback with user gesture
find_call = r'''
(async () => {
  const appEl = [...document.querySelectorAll('[id="app"]')].find(el => el.isConnected && el.__vue_app__ && el._vnode);
  let pc = null; const stack = [appEl._vnode], seen = new Set();
  while (stack.length) {
    const v = stack.pop(); if (!v || typeof v !== 'object' || seen.has(v)) continue; seen.add(v);
    if (Array.isArray(v)) { stack.push(...v); continue; }
    if (v.suspense?.activeBranch) { stack.push(v.suspense.activeBranch); continue; }
    if (v.component) { if (v.component.type?.__name === 'PlayerControl') pc = v.component.exposed; stack.push(v.component.subTree); }
    else if (Array.isArray(v.children)) stack.push(...v.children);
  }
  if (!pc) return {error: 'no pc'};
  window.__pc = pc;
  const r = await pc.addSongToQueue('EDCDC42FEE3A4BC8F2ADBAF96ADE9D77', '蓝莲花', '', '许巍');
  return {ok: !!r?.song, keys: Object.keys(r || {})};
})()
'''
print("call:", c.ev(find_call, timeout_ms=20000, user_gesture=True))
time.sleep(4)
print("log:", json.dumps(c.ev("window.__mediaLog"), ensure_ascii=False, indent=1)[:1800])
print("pause:", c.ev("window.__pc.pause(); window.__pc.playing?.value ?? window.__pc.playing"))
time.sleep(1)
print("log tail:", json.dumps(c.ev("window.__mediaLog.slice(-3)"), ensure_ascii=False))
