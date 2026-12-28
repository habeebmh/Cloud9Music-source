"""The Download, Playlists, Analyze, Stems and Cloud Catch pages: what a person hears, and where the keyboard is, as they work.

The scripts run in node on a small stand-in for the page, built from the real markup in index.html.

Run: .venv/bin/python -m unittest tests.test_tab_pages
"""
import json
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "static"
HTML = (STATIC / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")
VOID = {"input", "br", "img", "meta", "link", "hr"}

PAGE = r"""
const decode = (s) => s.replace(/&(amp|lt|gt|quot|#39);/g, (_, x) => ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" }[x]));
const camel = (k) => k.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase());
class Text {
  constructor(data) { Object.assign(this, { data, nodeName: "#text", nodeType: 3, parentNode: null }); }
  get textContent() { return this.data; }
  get nextSibling() { return after(this); }
  remove() { detach(this); }
}
const detach = (n) => { const p = n.parentNode; if (p) { p.childNodes.splice(p.childNodes.indexOf(n), 1); n.parentNode = null; } };
const after = (n) => { const all = n.parentNode?.childNodes || []; return all[all.indexOf(n) + 1] || null; };
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), nodeName: tag.toUpperCase(), nodeType: 1, childNodes: [], attrs: {}, on: {},
                          parentNode: null, checked: false });
    this.style = { setProperty() {} };
    this.dataset = new Proxy({}, {
      get: (_, k) => typeof k === "string" ? this.attrs["data-" + camel(k)] : undefined,
      has: (_, k) => "data-" + camel(k) in this.attrs,
      set: (_, k, v) => { this.attrs["data-" + camel(k)] = String(v); return true; },
      ownKeys: () => Object.keys(this.attrs).filter((k) => k.startsWith("data-")).map((k) => k.slice(5)),
      getOwnPropertyDescriptor: () => ({ enumerable: true, configurable: true }) });
    this.classList = { contains: (c) => this.words().includes(c),
      add: (...c) => { this.attrs.class = [...new Set([...this.words(), ...c])].join(" "); },
      remove: (...c) => { this.attrs.class = this.words().filter((x) => !c.includes(x)).join(" "); },
      toggle: (c, on = !this.words().includes(c)) => on ? this.classList.add(c) : this.classList.remove(c) };
    if (tag === "template") this.content = new El("fragment");
  }
  words() { return (this.attrs.class || "").split(/\s+/).filter(Boolean); }
  get attributes() { return Object.entries(this.attrs).map(([name, value]) => ({ name, value })); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  hasAttribute(k) { return k in this.attrs; }
  removeAttribute(k) { delete this.attrs[k]; }
  get id() { return this.attrs.id || ""; }
  set id(v) { this.attrs.id = v; }
  get className() { return this.attrs.class || ""; }
  set className(v) { this.attrs.class = v; }
  get tabIndex() { return Number(this.attrs.tabindex ?? -1); }
  set tabIndex(v) { this.attrs.tabindex = String(v); }
  get value() { return this.val ?? (this.tagName === "SELECT" ? (this.options[0]?.value ?? "") : this.attrs.value ?? ""); }
  set value(v) { this.val = String(v); }
  get options() { return this.querySelectorAll("option"); }
  get selectedOptions() { return this.options.filter((o) => o.value === this.value); }
  add(o) { this.append(o); }
  get children() { return this.childNodes.filter((n) => n instanceof El); }
  get cells() { return this.children; }
  get firstChild() { return this.childNodes[0] || null; }
  get nextSibling() { return after(this); }
  get isConnected() { return document.contains(this); }
  get textContent() { return this.childNodes.map((n) => n.textContent).join(""); }
  set textContent(v) { this.replaceChildren(...(v === "" ? [] : [String(v)])); }
  set innerHTML(html) { this.to().replaceChildren(...parse(html)); }
  get innerHTML() { throw new Error("not in the stand-in"); }
  to() { return this.content || this; }
  insertAdjacentHTML(_, html) { this.append(...parse(html)); }
  append(...all) { all.forEach((n) => this.insertBefore(typeof n === "object" ? n : new Text(String(n)), null)); }
  appendChild(n) { this.append(n); return n; }
  insertBefore(n, at) {
    detach(n);
    this.childNodes.splice(at ? this.childNodes.indexOf(at) : this.childNodes.length, 0, n);
    n.parentNode = this;
    return n;
  }
  replaceChildren(...all) { [...this.childNodes].forEach(detach); this.append(...all); }
  remove() { detach(this); }
  contains(x) { for (; x; x = x.parentNode) if (x === this) return true; return false; }
  all() { return this.children.flatMap((k) => [k, ...k.all()]); }
  is(part) {
    return [...part.matchAll(/^\*|^[\w-]+|#[\w-]+|\.[\w-]+|\[([\w-]+)(?:(\^?=)["']?([^"'\]]*)["']?)?\]|:[\w-]+(?:\([^)]*\))?/g)].every(([s, name, op, v]) =>
      s === "*" ? true : s[0] === "#" ? this.id === s.slice(1) : s[0] === "." ? this.words().includes(s.slice(1))
      : s[0] === "[" ? name in this.attrs && (!op || (op === "=" ? this.attrs[name] === v : this.attrs[name].startsWith(v)))
      : s === ":checked" ? this.checked : s[0] === ":" ? (() => { throw new Error("selector " + part); })()
      : this.tagName === s.toUpperCase());
  }
  matches(s, scope) {
    return s.split(",").some((one) => {
      const parts = one.trim().split(/\s*(>)\s*|\s+/).filter(Boolean), up = (x, i) => {
        if (i < 0) return true;
        const child = parts[i] === ">", part = parts[child ? i - 1 : i], left = child ? i - 2 : i - 1;
        for (x = x.parentNode; x instanceof El; x = x.parentNode) {
          if ((part === ":scope" ? x === scope : x.is(part)) && up(x, left)) return true;
          if (child) return false;
        }
        return false;
      };
      return this.is(parts.at(-1)) && up(this, parts.length - 2);
    });
  }
  closest(s) { for (let x = this; x instanceof El; x = x.parentNode) if (x.matches(s)) return x; return null; }
  querySelectorAll(s) { return this.all().filter((x) => x.matches(s, this)); }
  querySelector(s) { return this.querySelectorAll(s)[0] ?? null; }
  addEventListener(type, f) { (this.on[type] ||= []).push(f); }
  fire(type, more = {}) {
    const e = { type, target: this, defaultPrevented: false, ...more, stopPropagation() {},
                preventDefault() { this.defaultPrevented = true; } };
    for (let x = this; x; x = x.parentNode) { x["on" + type]?.(e); (x.on[type] || []).forEach((f) => f(e)); }
    return e;
  }
  click() { if (!this.disabled) this.fire("click"); }
  focus() { if (canFocus(this)) at = this; }
  scrollIntoView() { this.shown = true; }
  getBoundingClientRect() { return { top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }; }
  play() { return Promise.resolve(); }
  pause() {}
  load() {}
}
for (const k of ["disabled", "hidden", "open"])
  Object.defineProperty(El.prototype, k, { get() { return k in this.attrs; }, set(v) { if (v) this.attrs[k] = ""; else delete this.attrs[k]; } });
for (const k of ["title", "placeholder", "type", "min", "max", "href"])
  Object.defineProperty(El.prototype, k, { get() { return this.attrs[k] || ""; }, set(v) { this.attrs[k] = String(v); } });
function parse(html) {
  const top = new El("fragment"), stack = [top];
  for (const [s, end, tag, attrs, shut] of html.matchAll(/<\/([\w-]+)>|<([\w-]+)((?:\s+[^\s=>\/]+(?:="[^"]*")?)*)\s*(\/?)>|[^<]+/g)) {
    if (end) { if (stack.at(-1).tagName !== end.toUpperCase()) throw new Error("unbalanced " + s); stack.pop(); continue; }
    if (!tag) { stack.at(-1).append(new Text(decode(s))); continue; }
    const e = new El(tag);
    for (const [, k, v] of attrs.matchAll(/([^\s=]+)(?:="([^"]*)")?/g)) e.attrs[k] = decode(v || "");
    stack.at(-1).append(e);
    if (!shut && !VOID.includes(tag)) stack.push(e);
  }
  return [...top.childNodes];
}
const build = (n) => {
  if (typeof n === "string") return new Text(n);
  const e = Object.assign(new El(n.tag), { attrs: { ...n.attrs }, checked: "checked" in n.attrs });
  e.append(...n.kids.map(build));
  return e;
};
// Like a browser: what has the focus loses it to the page when it goes away or is turned off.
let at = null;
const canFocus = (e) => e.isConnected && !e.disabled && !e.closest("[hidden]")
  && ("tabindex" in e.attrs || ["BUTTON", "INPUT", "SELECT", "TEXTAREA", "SUMMARY"].includes(e.tagName) || (e.tagName === "A" && "href" in e.attrs));
const window = new El("window"), document = new El("document");
document.documentElement = new El("html");
document.append(document.documentElement);
document.body = new El("body");
document.documentElement.append(document.body);
Object.defineProperty(document, "activeElement", { get: () => at && canFocus(at) ? at : document.body });
document.createElement = (tag) => new El(tag);
const timers = [];
const setTimeout = (f, ms) => timers.push({ f, ms });
const clearTimeout = (id) => { if (id) timers[id - 1].f = null; };
const requestAnimationFrame = () => 0, cancelAnimationFrame = () => {};
const CSS = { escape: (s) => s }, CustomEvent = class { constructor(type, more) { Object.assign(this, { type }, more); } };
document.dispatchEvent = (e) => document.fire(e.type, e);
const confirm = () => true;
const Audio = class extends El { constructor() { super("audio"); } };
const Option = class { constructor(text, value) { const o = new El("option"); o.textContent = text; o.value = value; return o; } };
const $ = (s) => document.querySelector(s), $$ = (s) => document.querySelectorAll(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const pageChoices = {}, remember = () => {}, lyricsBadge = () => "";
const GridPlayer = { update() {}, open() {} };

const answers = {}, calls = [];
const api = async (path, body) => {
  calls.push(body === undefined ? path : [path, body]);
  const a = answers[path.split("?")[0]];
  if (a instanceof Error) throw a;
  return structuredClone(typeof a === "function" ? a(body) : a ?? {});
};
const fetch = async (path) => ({ ok: true, json: () => api(path) });
const rest = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); };
const tick = async () => { for (const t of timers.filter((x) => x.f)) { const f = t.f; t.f = null; f(); } await rest(); };
const key = (k, more) => document.activeElement.fire("keydown", { key: k, ...more });
const words = (e) => e.textContent.replace(/\s+/g, " ").trim();
const where = () => document.activeElement === document.body ? "page" : document.activeElement.dataset.k ?? words(document.activeElement);
const out = {};
"""

PLAYLISTS = r"""
const track = (uid) => ({ uid, title: uid, artist: "A", bpm: 124, camelot: "8A", key: "Am", energy: 5, duration: 200, on_disk: true,
  source: "library", genre: "House", transition: "8A → 9A ✓", why: ["In your playlist Warm-up"] });
answers["/api/sets/build"] = { spec: { label: "Peak time", genres: [], minutes: 60, target_min: 60, target_max: 80, bpm_range: [120, 128] },
  tracks: ["a", "b", "c"].map(track), total: 600, stats: {}, suggestions: [] };
answers["/api/music"] = { tracks: [] };
$("#tab-playlists").hidden = false;
$("#b-go").click();
await rest();
const box = $("#s-out"), head = box.parentNode.children;
"""


class Body(HTMLParser):
    """The page's <body>, as plain data for the stand-in page."""
    def __init__(self):
        super().__init__()
        self.top = {"tag": "main", "attrs": {}, "kids": []}
        self.stack = [self.top]

    def handle_starttag(self, tag, attrs):
        node = {"tag": tag, "attrs": {k: v or "" for k, v in attrs}, "kids": []}
        self.stack[-1]["kids"].append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_endtag(self, tag):
        if tag not in VOID:
            self.stack.pop()

    def handle_data(self, data):
        self.stack[-1]["kids"].append(data)


def run(scripts, scenario):
    """Load page scripts, then run a few lines on the page and return what they put in `out`."""
    page = Body()
    page.feed(HTML[HTML.index("<body>") + 6:HTML.index("<script src=")])
    code = "\n".join([PAGE.replace("VOID.", json.dumps(sorted(VOID)) + "."), f"document.body.append(build({json.dumps(page.top)}));",
                      *((STATIC / s).read_text(encoding="utf-8") for s in scripts),
                      f"(async () => {{ {scenario}\nconsole.log(JSON.stringify(out)); }})()"
                      ".catch((e) => { console.error(e); process.exit(1); });"])
    done = subprocess.run([NODE, "-"], input=code, capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise AssertionError(done.stderr[-1500:])
    return json.loads(done.stdout)


@unittest.skipUnless(NODE, "needs node to run the page's scripts")
class SetExport(unittest.TestCase):
    def see(self, scenario):
        return run(["playlists.js"], PLAYLISTS + scenario)

    def test_the_answer_comes_right_after_the_buttons_and_is_read_out_once(self):
        o = self.see('out.next = head[head.indexOf(box) - 1].className; out.role = box.getAttribute("role");'
                     'out.atomic = box.getAttribute("aria-atomic"); out.boxes = $$("#s-out").length;')
        self.assertEqual(o, {"next": "sethead", "role": "status", "atomic": "false", "boxes": 1})

    def test_a_failed_export_says_so_and_a_good_one_replaces_it(self):
        o = self.see('answers["/api/sets/export"] = new Error("The disk is full."); $("#s-export").click(); await rest();'
                     'out.bad = words(box); out.icon = !!box.querySelector("span.t-err");'
                     'answers["/api/sets/export"] = { tracks: 3, m3u: "/x/a.m3u8", xml: "/x/a.xml" }; $("#s-export").click(); await rest();'
                     'out.good = words(box);')
        self.assertEqual((o["bad"], o["icon"]), ("Couldn't export this set: The disk is full.", True))
        self.assertTrue(o["good"].startswith("Saved 3 tracks as a playlist"), o["good"])
        self.assertNotIn("disk is full", o["good"])

    def test_a_serato_send_answers_in_the_same_place(self):
        o = self.see('answers["/api/serato/crate"] = new Error("Quit Serato DJ first."); $("#s-serato").click(); await rest();'
                     'out.said = words(box);')
        self.assertEqual(o["said"], "Quit Serato DJ first.")


if __name__ == "__main__":
    unittest.main()
