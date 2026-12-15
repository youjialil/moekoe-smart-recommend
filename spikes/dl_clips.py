import json, os, subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
items = json.load(open('spike3_items.json'))
ok = [x for x in items if x.get('n_url', 0) > 0 and x.get('url')]
os.makedirs('clips', exist_ok=True)
def fetch(it):
    dur = (it.get('timeLength') or 200000) / 1000.0
    start = max(0.0, min(dur - 10.5, dur * 0.4))
    if start < 0: start = 0
    out = f"clips/{it['hash']}.wav"
    if os.path.exists(out) and os.path.getsize(out) > 100000:
        return (it['hash'], True, 'cached')
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", f"{start:.2f}", "-t", "10",
           "-i", it['url'], "-ar", "48000", "-ac", "1", "-y", out]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    okk = r.returncode == 0 and os.path.exists(out) and os.path.getsize(out) > 100000
    if not okk and os.path.exists(out): os.remove(out)
    return (it['hash'], okk, r.stderr[-200:] if not okk else '')
res = []
with ThreadPoolExecutor(max_workers=6) as ex:
    futs = [ex.submit(fetch, it) for it in ok]
    for i, f in enumerate(as_completed(futs), 1):
        res.append(f.result())
        if i % 25 == 0: print(f"  {i}/{len(ok)}", flush=True)
good = {h for h, s, _ in res if s}
print("downloaded", len(good), "of", len(ok))
for h, s, msg in res:
    if not s: print("FAIL", h, msg)
json.dump(sorted(good), open('clips_ok.json', 'w'))
