import json, time, subprocess
from cdp import CDP
c = CDP()
items = json.load(open('spike3_items.json'))
it = [x for x in items if x['src'] == '摇滚榜'][5]
h, name, author = it['hash'], it['name'], it['singer']
print("target:", h, name, author)
# locate PlayerControl exposed
find_js = r'''
(() => {
  const appEl = [...document.querySelectorAll('[id="app"]')].find(el => el.isConnected && el.__vue_app__ && el._vnode);
  const stack = [appEl._vnode], seen = new Set(), found = [];
  while (stack.length) {
    const v = stack.pop();
    if (!v || typeof v !== 'object' || seen.has(v)) continue;
    seen.add(v);
    if (Array.isArray(v)) { stack.push(...v); continue; }
    if (v.suspense?.activeBranch) { stack.push(v.suspense.activeBranch); continue; }
    const comp = v.component;
    if (comp) { if (comp.type?.__name === 'PlayerControl') found.push(comp); stack.push(comp.subTree); }
    else if (Array.isArray(v.children)) stack.push(...v.children);
  }
  if (found.length !== 1) return {error: 'found=' + found.length};
  window.__pc = found[0].exposed;
  return {keys: Object.keys(window.__pc), playing: window.__pc.playing?.value ?? window.__pc.playing};
})()
'''
print("locate:", c.ev(find_js))
def audio_streams():
    try:
        out = subprocess.run(['pactl', 'list', 'short', 'sink-inputs'], capture_output=True, text=True, timeout=5).stdout.strip()
        return len([l for l in out.splitlines() if l.strip()])
    except Exception as e:
        return f"err:{e}"
call_js = f"window.__pc.addSongToQueue({json.dumps(h)}, {json.dumps(name)}, '', {json.dumps(author)}).then(r => ({{has_song: !!r?.song, name: r?.song?.name, keys: r ? Object.keys(r) : null}}))"
print("call:", c.ev(call_js, timeout_ms=20000, user_gesture=True))
state_js = r'''
(() => {
  const pc = window.__pc;
  let cs = null; try { cs = JSON.parse(localStorage.getItem('current_song') || 'null'); } catch(e) {}
  return {
    playing: pc.playing?.value ?? pc.playing,
    currentSong: pc.currentSong?.value?.name ?? pc.currentSong?.name ?? null,
    media: ('mediaSession' in navigator) ? {state: navigator.mediaSession.playbackState, title: navigator.mediaSession.metadata?.title} : null,
    current_song_ls: cs ? {name: cs.name, hash: cs.hash} : null,
    body_has_song: document.body.innerText.includes(%s)
  };
})()
''' % json.dumps(name)
for i in range(6):
    time.sleep(1)
    st = c.ev(state_js)
    print(f"  t+{i+1}s:", json.dumps(st, ensure_ascii=False), "sink-inputs:", audio_streams())
print("pause:", c.ev("window.__pc.pause(); ({playing: window.__pc.playing?.value ?? window.__pc.playing})"))
time.sleep(1)
print("after pause:", c.ev(state_js))
