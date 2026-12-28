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

DOWNLOADS = r"""
const song = (id, title, status, more = {}) => ({ id, title, url: "https://example.com/" + id, status, progress: 30, ...more });
const D = { tracks: [song("t1", "One", "downloading"), song("t2", "Two", "queued"), song("t3", "Three", "queued")] };
answers["/api/status"] = () => ({ jobs: [{ id: "j1", title: "Crate", kind: "playlist", status: "downloading", format: "mp3",
  url: "https://example.com/p", tracks: D.tracks }], folder: "~", version: "1", limits: [] });
const change = async (id, more) => { Object.assign(D.tracks.find((t) => t.id === id), more); await tick(); };
await rest();
await tick();
"""

ANALYZE = r"""
const track = (i, status) => ({ i, title: "Song " + i, artist: "A", status });
const B = { status: "running", items: [track(0, "done"), track(1, "done"), track(2, "analyzing")] };
const batch = (id) => ({ id, name: "Crate " + id, source: { label: "x" }, status: B.status, total: 3, options: {},
  counts: { done: B.items.filter((t) => t.status === "done").length } });
let batches = ["b1"];
answers["/api/grid/batches"] = () => ({ batches: batches.map(batch), busy: true });
answers["/api/grid/batch/b1"] = () => ({ ...batch("b1"), items: B.items });
answers["/api/grid/sources"] = { folders: [], playlists: [], library: {}, serato: [], bpm_ranges: ["70-180"],
  options: { min_bpm: 70, max_bpm: 180 } };
$("#tab-analyze").hidden = false;
document.fire("c9:tab", { detail: "analyze" });
await rest();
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

SEARCH = r"""
$("#tab-stems").hidden = false;
const mountAt = $("[data-intake=stems]"), intake = window.C9Media.mount(mountAt, { tab: "stems" });
const q = mountAt.querySelector(".in-search input"), list = mountAt.querySelector("[role=listbox]"), status = mountAt.querySelector(".in-status");
const R = { results: [{ path: "/m/a", artist: "X", title: "Tide", where: "this Mac", playable: true },
                      { path: null, artist: "Y", title: "Pool", where: "rekordbox · file not found", playable: false },
                      { path: "/m/c", title: "Rip", where: "SSD", playable: true }], indexing: false };
answers["/api/media/search"] = () => R;
const type = async (text) => { q.focus(); q.value = text; q.fire("input"); await tick(); };
const active = () => { const id = q.getAttribute("aria-activedescendant"); return id ? $("#" + id) : null; };
const name = () => active() ? words(active().querySelector(".nm")) : null;
const files = () => intake.files().map((f) => f.path);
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


@unittest.skipUnless(NODE, "needs node to run the page's scripts")
class SetTable(unittest.TestCase):
    def test_what_a_narrow_table_folds_away_is_under_the_title(self):
        o = run(["playlists.js"], PLAYLISTS + 'const cell = $$("tr[data-uid]")[1].cells[3];'
                'out.mix = words(cell.querySelector(".t-mix")); out.why = words(cell.querySelector(".t-why"));'
                'out.cells = $$("tr[data-uid]")[1].cells.length; out.heads = $$("table.set th").length;')
        self.assertEqual(o, {"mix": "Mix in: 8A → 9A ✓", "why": "House · In your playlist Warm-up", "cells": 12, "heads": 12})

    def test_each_fact_shows_in_one_place_at_every_width(self):
        css = re.sub(r"\s+", " ", HTML[:HTML.index("</style>")])
        self.assertRegex(css, r"\.t-mix, \.t-why \{ display: none; \}")
        for width, column, line in ((1240, r"\.why, table\.set \.t-genre", "why"), (1000, r"\.tr", "mix")):
            self.assertRegex(css, rf"@media \(max-width: {width}px\) \{{ table\.set {column} \{{ display: none; \}} "
                                  rf"table\.set \.t-{line} \{{ display: block; \}}")

    def test_the_arrow_keys_still_move_a_song(self):
        o = run(["playlists.js"], PLAYLISTS + 'answers["/api/sets/order"] = (b) => ({ tracks: b.uids.map(track), total: 600, stats: {}, added: [] });'
                '$("[data-grip=a]").focus(); key("ArrowDown"); await rest();'
                'out.order = $$("tr[data-uid]").map((r) => r.dataset.uid).join(""); out.on = document.activeElement.dataset.grip;')
        self.assertEqual(o, {"order": "bac", "on": "a"})


@unittest.skipUnless(NODE, "needs node to run the page's scripts")
class DownloadFocus(unittest.TestCase):
    def see(self, scenario):
        return run(["downloader.js"], DOWNLOADS + scenario)

    def test_focus_stays_on_the_same_button_while_songs_download(self):
        o = self.see('const b = $("[data-cancel-track=t2]"); b.focus(); await change("t1", { progress: 60 });'
                     'out.same = document.activeElement === b; out.bar = $$(".bar i")[0].getAttribute("style");'
                     'await change("t1", { status: "done", file: "/x/1.mp3" }); out.still = document.activeElement === b;'
                     'out.shown = !!$("[data-reveal]");')
        self.assertEqual(o, {"same": True, "bar": "width:60%", "still": True, "shown": True})

    def test_a_button_that_goes_leaves_you_on_its_song(self):
        o = self.see('$("[data-cancel-track=t1]").focus(); await change("t1", { status: "converting" }); out.at = where();'
                     'await change("t1", { status: "done", file: "/x/1.mp3" }); out.later = where();')
        self.assertEqual(o, {"at": "t1", "later": "t1"})

    def test_pressing_cancel_keeps_the_focus_and_asks_once(self):
        o = self.see('const b = $("[data-cancel-track=t2]"); b.focus(); b.click(); b.click(); out.at = document.activeElement === b;'
                     'out.asked = calls.filter((c) => c[0] === "/api/cancel-track/t2").length;'
                     'await change("t2", { status: "cancelled" }); out.later = where();')
        self.assertEqual(o, {"at": True, "asked": 1, "later": "t2"})

    def test_a_song_that_leaves_the_list_hands_over_to_its_neighbour(self):
        o = self.see('$("[data-cancel-track=t2]").focus(); await change("t2", { status: "error", error: "Gone" }); out.next = where();'
                     '$("[data-cancel-track=t3]").focus(); await change("t3", { status: "error", error: "Gone" }); out.before = where();'
                     '$("[data-retry=t3]").focus(); await change("t3", { status: "queued" }); out.missed = where();'
                     '$("[data-retry=t2]").focus(); await change("t2", { status: "queued" }); out.empty = document.activeElement.id;')
        self.assertEqual(o, {"next": "t3", "before": "t1", "missed": "t2", "empty": "missed"})

    def test_retry_all_hands_over_when_it_goes(self):
        o = self.see('await change("t2", { status: "error", error: "Gone" }); $("#retry-all").focus();'
                     'await change("t2", { status: "queued" }); out.at = document.activeElement.id;')
        self.assertEqual(o["at"], "missed")

    def test_selected_text_and_open_lists_are_left_alone(self):
        o = self.see('await change("t3", { status: "locked", error: "Locked", sources: { sources: [] } });'
                     'const title = $(".miss .m-title").firstChild, menu = $(".miss details"); menu.open = true;'
                     'await change("t1", { progress: 80 }); out.text = $(".miss .m-title").firstChild === title;'
                     'out.menu = $(".miss details") === menu && menu.open;')
        self.assertEqual(o, {"text": True, "menu": True})

    def test_a_note_that_appears_above_does_not_disturb_the_buttons_below(self):
        o = self.see('await change("t1", { status: "done", file: "/x/1.mp3", via: { url: "https://a.b/c", label: "Y" } });'
                     'const a = $(".t-via a"); a.focus(); await change("t1", { note: "Took another source" });'
                     'out.same = document.activeElement === a; out.note = !!$(".t-note");')
        self.assertEqual(o, {"same": True, "note": True})

    def test_focus_elsewhere_is_never_taken(self):
        o = self.see('$("#urls").focus(); await change("t2", { status: "error", error: "Gone" }); out.at = document.activeElement.id;')
        self.assertEqual(o["at"], "urls")


@unittest.skipUnless(NODE, "needs node to run the page's scripts")
class AnalyzeFocus(unittest.TestCase):
    def see(self, scenario):
        return run(["downloader.js", "analyze.js"], ANALYZE + scenario)

    def test_focus_stays_on_the_same_button_while_songs_are_analyzed(self):
        o = self.see('const b = $$(".an-play")[1]; b.focus(); B.items[2].status = "done"; await tick();'
                     'out.same = document.activeElement === b; out.plays = $$(".an-play").length;')
        self.assertEqual(o, {"same": True, "plays": 3})

    def test_cancel_never_turns_into_remove_under_your_finger(self):
        o = self.see('$("[data-act=cancel]").focus(); B.status = "done"; await tick(); out.at = where();'
                     'out.remove = !!$("[data-act=remove]");')
        self.assertEqual(o, {"at": "b1", "remove": True})

    def test_a_button_at_work_keeps_the_focus(self):
        o = self.see('B.status = "done"; await tick(); const b = $("[data-act=export]"); b.focus(); b.click(); out.busy = where();'
                     'await rest(); out.after = document.activeElement === b; out.off = b.hasAttribute("aria-disabled");')
        self.assertEqual(o, {"busy": "Export as XML", "after": True, "off": False})

    def test_a_removed_batch_hands_over_to_the_next(self):
        o = self.see('batches = ["b1", "b2"]; B.status = "done"; await tick(); $("[data-batch=b1] [data-act=remove]").focus();'
                     'batches = ["b2"]; await tick(); out.next = where(); $("[data-batch=b2] [data-act=toggle]").focus();'
                     'batches = []; await tick(); out.none = document.activeElement.id;')
        self.assertEqual(o, {"next": "b2", "none": "an-batches"})

    def test_an_opened_list_of_missing_songs_stays_open(self):
        o = self.see('B.items.push(track(3, "missing")); await tick(); const d = $(".an-missing"); d.open = true; await tick();'
                     'out.open = $(".an-missing") === d && d.open;')
        self.assertTrue(o["open"])


@unittest.skipUnless(NODE, "needs node to run the page's scripts")
class SearchByKeyboard(unittest.TestCase):
    def see(self, scenario):
        return run(["media.js"], SEARCH + scenario)

    def test_the_field_and_the_list_are_a_combobox(self):
        o = self.see('out.role = q.getAttribute("role"); out.list = $("#" + q.getAttribute("aria-controls")) === list;'
                     'out.shut = q.getAttribute("aria-expanded"); await type("t"); out.open = q.getAttribute("aria-expanded");'
                     'out.kinds = list.children.map((x) => x.getAttribute("role")); out.first = active();')
        self.assertEqual(o, {"role": "combobox", "list": True, "shut": "false", "open": "true", "kinds": ["option"] * 3, "first": None})

    def test_down_then_return_adds_the_song_and_says_so(self):
        o = self.see('await type("t"); out.moved = key("ArrowDown").defaultPrevented; out.name = name();'
                     'out.selected = active().getAttribute("aria-selected"); out.seen = active().shown;'
                     'out.taken = key("Enter").defaultPrevented; out.files = files(); out.said = status.textContent;'
                     'out.stays = document.activeElement === q && q.getAttribute("aria-expanded");')
        self.assertEqual(o, {"moved": True, "name": "X - Tide", "selected": "true", "seen": True, "taken": True,
                             "files": ["/m/a"], "said": "Added “X - Tide”.", "stays": "true"})

    def test_a_song_that_can_not_be_played_is_read_as_unavailable_and_not_added(self):
        o = self.see('await type("t"); key("ArrowDown"); key("ArrowDown"); out.off = active().getAttribute("aria-disabled");'
                     'key("Enter"); out.files = files(); out.said = status.textContent;')
        self.assertEqual(o, {"off": "true", "files": [], "said": "“Y - Pool” can't be added: its file isn't on this Mac or a connected drive."})

    def test_the_arrows_go_round_and_return_alone_adds_nothing(self):
        o = self.see('await type("t"); key("Enter"); out.none = files(); key("ArrowUp"); out.last = name();'
                     'key("ArrowDown"); out.first = name(); out.one = list.querySelectorAll("[aria-selected=true]").length;')
        self.assertEqual(o, {"none": [], "last": "Rip", "first": "X - Tide", "one": 1})

    def test_escape_closes_the_list_first_and_down_opens_it_again(self):
        o = self.see('await type("t"); key("ArrowDown"); out.first = key("Escape").defaultPrevented; out.hidden = list.hidden;'
                     'out.shut = q.getAttribute("aria-expanded"); out.active = active(); out.text = q.value;'
                     'out.second = key("Escape").defaultPrevented; key("ArrowDown"); out.again = q.getAttribute("aria-expanded");')
        self.assertEqual(o, {"first": True, "hidden": True, "shut": "false", "active": None, "text": "t", "second": False, "again": "true"})

    def test_letters_being_composed_and_shortcuts_are_left_alone(self):
        o = self.see('await type("t"); key("ArrowDown"); key("Enter", { isComposing: true }); key("ArrowDown", { metaKey: true });'
                     'out.name = name(); out.files = files();')
        self.assertEqual(o, {"name": "X - Tide", "files": []})

    def test_no_match_is_read_out_and_opens_nothing(self):
        o = self.see('R.results = []; await type("zz"); out.said = status.textContent; out.open = q.getAttribute("aria-expanded");'
                     'out.rows = list.children.length;')
        self.assertEqual(o, {"said": "Nothing matches “zz”.", "open": "false", "rows": 0})

    def test_a_click_still_adds_a_song(self):
        o = self.see('await type("t"); list.children[2].click(); list.children[1].click(); out.files = files();')
        self.assertEqual(o["files"], ["/m/c"])


if __name__ == "__main__":
    unittest.main()
