"""Page script text for the screen-flash checks: the frame log of every page, the findings that read it, and the press-style reader."""

FRAME_LOG_JS = r"""const frames = [];
Object.defineProperty(window, "__heFrames", { value: frames });
const MEDIA = "img,svg,video,canvas,input,select,textarea";
const INSIDE = "main,article,section,aside,dialog,[role=main]";
const BARS = "header,nav,footer";
const BUSY = "[aria-busy=true],[role=progressbar],progress";
const VISIBLE = { checkOpacity: true, checkVisibilityCSS: true };
const drawn = (el) => {
  const s = getComputedStyle(el), b = el.getBoundingClientRect();
  return b.width > 1 && b.height > 1 && s.visibility !== "hidden" && s.display !== "none" && +s.opacity > 0;
};
const seesMedia = (root) => [...root.querySelectorAll(MEDIA)].some((el) => el.checkVisibility(VISIBLE) && drawn(el));
const barText = (el) => (el.textContent || "").replace(/\s+/g, " ").trim().slice(0, 200);
const barsOf = (node, outer) => {
  if (outer || node.nodeType !== 1) return [];
  if (node.matches(BARS)) return [node];
  return [...node.querySelectorAll(BARS)].filter((bar) => !bar.parentElement.closest(INSIDE + "," + BARS));
};
const removed = [], added = [];
const seen = new Set(), settled = new Map();
let hadMain = false, blankRun = null, busyRun = null, visit = null, lastPath = null, pending = false, tick = 0;
const watch = (records) => {
  const now = performance.now();
  for (const m of records) {
    if (m.type === "attributes") continue;
    const outer = m.target.nodeType === 1 && Boolean(m.target.closest(INSIDE + "," + BARS));
    for (const node of m.removedNodes) for (const el of barsOf(node, outer)) removed.push({ tag: el.tagName, id: el.id, text: barText(el), t: now, tick });
    for (const node of m.addedNodes) for (const el of barsOf(node, outer)) added.push({ el, t: now, tick });
  }
  schedule();
};
const sample = () => {
  pending = false;
  if (!document.body) { schedule(); return; }
  const now = performance.now();
  tick++;
  for (const entry of added.splice(0)) {
    const text = entry.el.isConnected ? barText(entry.el) : "";
    const at = removed.findIndex((r) => text && r.tag === entry.el.tagName && r.text === text && entry.t - r.t <= REMOUNT_MS);
    if (at < 0) continue;
    const [gone] = removed.splice(at, 1);
    if (entry.tick > gone.tick) frames.push({ kind: "remount", t: now, since: gone.t, tag: gone.tag.toLowerCase(), id: gone.id });
  }
  while (removed.length && now - removed[0].t > REMOUNT_MS) removed.shift();
  const main = document.querySelector("main,[role=main]");
  if (main) hadMain = true;
  const root = main || (hadMain ? null : document.body);
  const text = root && root.checkVisibility(VISIBLE) ? root.innerText : "";
  const blank = !root || !(/\S/.test(text) || seesMedia(root));
  if (blank) {
    if (!blankRun) { blankRun = { kind: "blank", t: now, frames: 0 }; frames.push(blankRun); }
    blankRun.frames++;
  } else blankRun = null;
  const path = location.pathname;
  if (path !== lastPath) { visit = { revisit: seen.has(path), t: now }; seen.add(path); lastPath = path; busyRun = null; }
  const size = text.length, before = settled.get(path) || 0;
  const busy = Boolean(root) && [...(root.matches(BUSY) ? [root] : []), ...root.querySelectorAll(BUSY)].some(drawn);
  if (busy && size < TEXT_SHARE * before) {
    if (!busyRun) { busyRun = { kind: "loading", t: now, path, revisit: visit.revisit, visitT: visit.t, before, size }; frames.push(busyRun); }
    busyRun.size = Math.min(busyRun.size, size);
  } else {
    busyRun = null;
    if (!blank) settled.set(path, size);
  }
  if (blank || busy || removed.length) schedule();
};
const schedule = () => { if (!pending) { pending = true; requestAnimationFrame(sample); } };
new MutationObserver(watch).observe(document, { childList: true, subtree: true, characterData: true, attributes: true, attributeFilter: ["hidden", "aria-busy", "class", "style", "open"] });
addEventListener("load", schedule);
schedule();
"""
FLASH_FINDINGS_JS = r"""const firstAction = taken.length ? taken[0].t : Infinity;
const looksPrivate = (part) => { let plain = part; try { plain = decodeURIComponent(part); } catch { plain = part; } return hide(plain) !== plain || /^[0-9a-f-]{8,}$/i.test(plain) || /^\d{5,}$/.test(plain) || (plain.length >= 16 && /\d/.test(plain)); };
for (const entry of window.__heFrames) {
  if (entry.kind === "blank" && entry.t > firstAction && entry.frames >= LIMITS.blank_frames) found.push({ rule: "blank-main", at: "main", frames: entry.frames });
  if (entry.kind === "remount" && entry.since > firstAction) found.push({ rule: "frame-remount", at: entry.id ? `${entry.tag}#${hide(entry.id)}` : entry.tag });
  const keptPath = (e) => taken.some((c) => c.t > e.visitT && c.t < e.t);
  if (entry.kind === "loading" && entry.t > firstAction && (entry.revisit ? entry.visitT > firstAction : keptPath(entry))) found.push({ rule: "page-loading", at: entry.path.split("/").map((part) => (looksPrivate(part) ? "[hidden]" : part)).join("/") });
}
"""
PRESS_STYLE_JS = r"""const PRESS_PROPS = /^(transform|scale|translate|rotate|opacity|filter|box-shadow|color|border-color|border-(top|right|bottom|left)-color|background.*)$/;
const HOVERING = /(any-)?hover\s*(\)|:\s*hover)|(any-)?pointer\s*:\s*fine/;
const PHONE_ONLY = /\((any-)?(hover\s*:\s*none|pointer\s*:\s*(coarse|none))\)/g;
const mediaOut = (media) => { const text = media ? media.mediaText : ""; return HOVERING.test(text) || (text !== "" && !matchMedia(text.replace(PHONE_ONLY, "(min-width:0px)")).matches); };
const ACTIVE = /:active(?![-\w])/;
const splitTop = (text) => {
  const out = [];
  let depth = 0, cur = "";
  for (const ch of text) {
    if (ch === "(" || ch === "[") depth++;
    if (ch === ")" || ch === "]") depth--;
    if (ch === "," && depth === 0) { out.push(cur.trim()); cur = ""; } else cur += ch;
  }
  if (cur.trim()) out.push(cur.trim());
  return out;
};
const nestedIn = (sel, host) => splitTop(sel).map((s) => (s.includes("&") ? s.replaceAll("&", `:is(${host})`) : `:is(${host}) ${s}`)).join(", ");
const FUNCTIONAL = /^:(?:is|where)\((.*)\)$/s;
const balanced = (text) => { let depth = 0; for (const ch of text) { if (ch === "(") depth++; if (ch === ")" && --depth < 0) return false; } return depth === 0; };
const activePrefixes = (sel) => {
  const inner = FUNCTIONAL.exec(sel);
  return (inner && balanced(inner[1]) ? splitTop(inner[1]) : [sel]).map(activePrefix).filter(Boolean);
};
const activePrefix = (sel) => {
  let depth = 0, from = 0, end = -1;
  const close = (to) => { if (ACTIVE.test(sel.slice(from, to))) end = to; };
  for (let i = 0; i < sel.length; i++) {
    const ch = sel[i];
    if (ch === "(" || ch === "[") depth++;
    else if (ch === ")" || ch === "]") depth--;
    else if (depth === 0 && /[\s>+~]/.test(ch)) { close(i); from = i + 1; }
  }
  close(sel.length);
  return end < 0 ? null : sel.slice(0, end).replace(/::[\w-]+(\([^)]*\))?$/, "");
};
const pressing = [];
const pressWith = (props, host) => { if (props.some((p) => PRESS_PROPS.test(p))) pressing.push(...splitTop(host).flatMap(activePrefixes)); };
const walkRules = (list, host, skip) => {
  for (const rule of list) {
    try {
      if (rule.styleSheet) walkRules(rule.styleSheet.cssRules, host, skip || mediaOut(rule.media));
      else if (rule.selectorText !== undefined) {
        const full = host ? nestedIn(rule.selectorText, host) : rule.selectorText;
        if (!skip) pressWith([...rule.style], full);
        walkRules(rule.cssRules || [], full, skip);
      } else if (typeof CSSNestedDeclarations !== "undefined" && rule instanceof CSSNestedDeclarations) {
        if (host && !skip) pressWith([...rule.style], host);
      } else if (rule.cssRules) walkRules(rule.cssRules, host, skip || (rule.media !== undefined && mediaOut(rule.media)));
    } catch { continue; }
  }
};
for (const sheet of [...document.styleSheets, ...(document.adoptedStyleSheets || [])]) {
  try { if (!sheet.disabled) walkRules(sheet.cssRules, "", mediaOut(sheet.media)); } catch { continue; }
}
const pressed = pressing
  .map((sel) => sel.replace(/:active(?![-\w])/g, ":is(*)"))
  .filter((sel) => { try { document.createDocumentFragment().querySelector(sel); return true; } catch { return false; } })
  .join(",");
const buttonLink = (el) => { const s = getComputedStyle(el); return opaque(s.backgroundColor) || s.backgroundImage !== "none" || s.boxShadow !== "none" || (s.borderTopWidth !== "0px" && s.borderTopStyle !== "none"); };
for (const el of controls) {
  const button = el.matches("button,[role=button],input[type=button],input[type=submit],input[type=reset]") || (el.tagName === "A" && buttonLink(el));
  if (!button || el.matches(":disabled") || el.getAttribute("aria-disabled") === "true") continue;
  if (!pressed || !el.matches(pressed)) found.push({ rule: "press-style", at: name(el) });
}
"""


def frame_log(remount_ms: float, text_share: float) -> str:
    """The part of the hold script that logs blank frames, redrawn bars and page-level loading states."""
    return FRAME_LOG_JS.replace("REMOUNT_MS", str(remount_ms)).replace(
        "TEXT_SHARE", str(text_share)
    )
