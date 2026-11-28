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
function avatarSrc(avatar) {
  // 番茄/字节 CDN 的头像走 /api/avatar 代理：HEIC 转 JPEG、http 升 https；
  // 其它地址直接用原链接。
  if (/^https?:\/\/([^/]*\.)?(fqnovelpic\.com|byteimg\.com|toutiaoimg\.com|byteimg\.net)\//i.test(avatar)) {
    return "/api/avatar?u=" + encodeURIComponent(avatar);
  }
  return avatar;
}
function coverSrc(cover) {
  // 书封面走 /api/cover 代理：服务端落盘缓存 + 浏览器长缓存，
  // 直连番茄 CDN 一次要 1-2 秒，重复打开不用再等。其它地址直接用原链接。
  if (/^https?:\/\/([^/]*\.)?(fqnovelpic\.com|byteimg\.com|toutiaoimg\.com|byteimg\.net)\//i.test(cover)) {
    return "/api/cover?u=" + encodeURIComponent(cover);
  }
  return cover;
}
function avatarHtml(user, avatar) {
  const initial = esc((user || "?").trim().charAt(0) || "?");
  if (avatar) {
    return '<img class="avatar" src="' + esc(avatarSrc(avatar)) + '" alt="" loading="lazy" ' +
      'onerror="this.outerHTML=\'<span class=&quot;avatar-fallback&quot;>' + initial + '</span>\'">';
  }
  return '<span class="avatar-fallback">' + initial + "</span>";
}
/* 番茄表情码 [xxx] 转 Emoji：官方只给纯文本码（如 [捂脸]），没有贴图地址，
   这里按番茄/抖音常用表情映射成 Unicode Emoji；不在表里的码原样留着。 */
const FQ_EMOJI = {
  "微笑": "🙂", "笑": "😄", "大笑": "😆", "笑哭": "😂", "哭": "😭",
  "泪": "😢", "可怜": "🥺", "委屈": "😔", "生气": "😠", "怒": "😡",
  "抓狂": "🤯", "疑问": "❓", "思考": "🤔", "惊讶": "😲", "震惊": "😱",
  "害羞": "😳", "色": "😍", "亲亲": "😘", "爱心": "❤️", "心": "❤️",
  "赞": "👍", "踩": "👎", "鼓掌": "👏", "握手": "🤝", "抱拳": "🙏",
  "加油": "💪", "胜利": "✌️", "耶": "✌️", "OK": "👌", "666": "👍",
  "狗头": "🐶", "doge": "🐶", "看": "👀", "吃瓜": "🍉", "滑稽": "🤪",
  "奸笑": "😏", "偷笑": "🤭", "捂脸": "🤦", "尬笑": "😅",
  "学会了": "💡", "懂了": "✅",
  "玫瑰": "🌹", "花": "🌸", "太阳": "☀️", "月亮": "🌙", "星星": "⭐",
  "咖啡": "☕", "啤酒": "🍺", "蛋糕": "🎂", "礼物": "🎁", "红包": "🧧"
};
function renderEmojiText(text) {
  // 先转义再替换：码里只会是中文/字母，不含 HTML 标签，替换后插 Emoji 安全。
  return esc(text).replace(/\[([^\[\]]{1,12})\]/g, (m, code) =>
    FQ_EMOJI[code] ? '<span class="fq-emoji">' + FQ_EMOJI[code] + "</span>" : m);
}
function showError(el, err) {
  el.innerHTML = '<div class="error">' + esc(err && err.message ? err.message : String(err)) + "</div>";
}
