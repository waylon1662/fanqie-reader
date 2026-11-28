/* 番茄小说个人阅读站 v1 — 前端公共工具 */
async function api(path, opts) {
  const r = await fetch(path, opts);
  const d = await r.json().catch(() => ({}));
  if (!d.ok) throw new Error(d.error || ("请求失败（HTTP " + r.status + "）"));
  return d.data;
}
function esc(s) {
  return String(s == null ? "" : s).replace(/[&<>"']/g, c =>
    ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
}
function qs(name) {
  return new URLSearchParams(location.search).get(name) || "";
}
function fmtTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const now = new Date();
  const sameDay = d.toDateString() === now.toDateString();
  const pad = n => String(n).padStart(2, "0");
  if (sameDay) return "今天 " + pad(d.getHours()) + ":" + pad(d.getMinutes());
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
}
/* 起点式完整时间：2023-12-03 11:37:46（评论 meta 行用） */
function fmtDateTime(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const pad = n => String(n).padStart(2, "0");
  return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
    pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
}
function avatarHtml(user, avatar) {
  const initial = esc((user || "?").trim().charAt(0) || "?");
  if (avatar) {
    return '<img class="avatar" src="' + esc(avatar) + '" alt="" loading="lazy" ' +
      'onerror="this.outerHTML=\'<span class=&quot;avatar-fallback&quot;>' + initial + '</span>\'">';
  }
  return '<span class="avatar-fallback">' + initial + "</span>";
}
function showError(el, err) {
  el.innerHTML = '<div class="error">' + esc(err && err.message ? err.message : String(err)) + "</div>";
}
