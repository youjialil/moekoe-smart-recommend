import json
from collections import Counter
from cdp import CDP
c = CDP()
c.ev(open('kg.js').read())
c.ev(r'''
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
window.__s3_urls = async (items) => {
  const out = [];
  for (const it of items) {
    try {
      const r = await window.kugouapi.request('/song/url', { params: { hash: it.hash, quality: '128', ppage_id: '356753938' }, headers: window.__hdrs() });
      const b = r.body || {};
      out.push({ ...it, code: b.status, n_url: Array.isArray(b.url) ? b.url.length : 0, url: (b.url || [])[0] || null, timeLength: b.timeLength, fileSize: b.fileSize });
    } catch (e) { out.push({ ...it, error: String(e) }); }
    await new Promise(r => setTimeout(r, 110));
  }
  return out;
};
''')
collect = r'''
(async () => {
  const ranks = { '51341':'民谣榜', '33160':'电音榜', '59896':'摇滚榜', '44412':'说唱先锋榜', '59900':'纯音乐榜' };
  const seen = new Set(); const items = [];
  for (const [id, nm] of Object.entries(ranks)) {
    const r = await window.kg(`/rank/audio?rankid=${id}&page=1&pagesize=40`);
    for (const s of (r.body?.data?.songlist || [])) {
      const h = s.audio_info?.hash_128; if (!h || seen.has(h)) continue;
      seen.add(h);
      items.push({ hash: h, name: s.songname, singer: s.author_name, src: nm });
    }
  }
  return items;
})()
'''
items = c.ev(collect, timeout_ms=60000)
print("collected", len(items), Counter(x['src'] for x in items), flush=True)
out = []
for i in range(0, len(items), 25):
    out += c.ev(f"window.__s3_urls({json.dumps(items[i:i+25])})", timeout_ms=280000)
    print(f"  {len(out)}/{len(items)}", flush=True)
json.dump(out, open('spike3_items.json','w'), ensure_ascii=False)
print("ok", sum(1 for x in out if x.get('n_url',0)>0), "of", len(out))
