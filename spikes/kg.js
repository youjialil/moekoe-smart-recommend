// injected helper (rebuilt in each eval)
window.kg = async (path, params) => {
  const md = JSON.parse(localStorage.getItem('MoeData') || '{}');
  const u = md.UserInfo || {}, d = md.Device || {};
  const parts = [];
  if (u.token) parts.push('token=' + u.token);
  if (u.userid) parts.push('userid=' + u.userid);
  if (u.t1) parts.push('t1=' + u.t1);
  if (d.dfid) parts.push('dfid=' + d.dfid);
  if (d.mid) parts.push('KUGOU_API_MID=' + d.mid);
  if (d.guid) parts.push('KUGOU_API_GUID=' + d.guid);
  if (d.serverDev) parts.push('KUGOU_API_DEV=' + d.serverDev);
  if (d.mac) parts.push('KUGOU_API_MAC=' + d.mac);
  const headers = parts.length ? { Authorization: parts.join(';') } : {};
  return window.kugouapi.request(path, { params, headers });
};
