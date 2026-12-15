import json
from cdp import CDP
c = CDP()
c.ev(open('kg.js').read())
c.ev(r'''
window.__s2_urls = async (items) => {
  const out = [];
  for (const it of items) {
    try {
      const r = await window.kugouapi.request('/song/url', { params: { hash: it.hash, quality: '128', ppage_id: '356753938' }, headers: window.__hdrs() });
      const b = r.body || {};
      out.push({ hash: it.hash, name: it.name, singer: it.singer, src: it.src, http: r.status, code: b.status, err: b.error_code, msg: b.error_msg,
        bitRate: b.bitRate, fileSize: b.fileSize, timeLength: b.timeLength, ext: b.extName, priv_status: b.priv_status,
        n_url: Array.isArray(b.url) ? b.url.length : 0, url0: (b.url && b.url[0]) || null });
    } catch (e) {
      out.push({ hash: it.hash, name: it.name, src: it.src, error: String(e) });
    }
    await new Promise(r => setTimeout(r, 120));
  }
  return out;
};
window.__hdrs = () => {
  const md = JSON.parse(localStorage.getItem('MoeData') || '{}');
  const u = md.UserInfo || {}, d = md.Device || {};
  const parts = [];
  if (u.token) parts.push('token=' + u.token);
  if (u.userid) parts.push('userid=' + u.userid);
  if (u.t1) parts.push('t1=' + u.t1);
  if (d.dfid) parts.push('dfid=' + d.dfid);
  return { Authorization: parts.join(';') };
};
''')
old = json.load(open('spike2_results.json'))
seen = {r['hash'] for r in old}
collect = r'''
(async () => {
  const ranks = { '8888':'TOP500', '6666':'飙升榜', '31308':'内地榜', '51341':'民谣榜', '59900':'纯音乐榜', '33160':'电音榜' };
  const seen = new Set(SEEN);
  const items = [];
  for (const [id, nm] of Object.entries(ranks)) {
    const r = await window.kg(`/rank/audio?rankid=${id}&page=1&pagesize=40`);
    for (const s of (r.body?.data?.songlist || [])) {
      const h = s.audio_info?.hash_128 || s.audio_info?.hash_320; if (!h || seen.has(h)) continue;
      seen.add(h);
      items.push({ hash: h, name: s.songname, singer: s.author_name, src: nm });
    }
  }
  return items;
})()
'''.replace('SEEN', json.dumps(sorted(seen)))
items = c.ev(collect, timeout_ms=120000)
print("new candidates:", len(items), {s: sum(1 for i in items if i['src']==s) for s in set(i['src'] for i in items)})
results = []
for i in range(0, len(items), 20):
    res = c.ev(f"window.__s2_urls({json.dumps(items[i:i+20])})", timeout_ms=180000)
    results.extend(res)
    print(f"  {len(results)}/{len(items)}", flush=True)
allr = old + results
json.dump(allr, open('spike2_results.json','w'), ensure_ascii=False)
print("total", len(allr))
