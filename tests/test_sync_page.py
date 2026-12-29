"""The Sync tab's page: its markup, its fixed words, and what sync.js does with each answer from the server.

The script runs in node on a small stand-in for the page, built from the real markup in index.html.

Run: .venv/bin/python -m unittest tests.test_sync_page
"""
import json
import re
import shutil
import subprocess
import sys
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import commands  # noqa: E402
from libsync import engine  # noqa: E402

HTML = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
SECTION = HTML[HTML.index('<section id="tab-sync"'):].partition("</section>")[0]
JS = (ROOT / "static" / "sync.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

PAGE = r"""
class El {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), kids: [], attrs: {}, on: {}, parentNode: null, scrollTop: 0,
                          disabled: false, checked: false, value: "" });
    this.style = { setProperty: (k, v) => { this.attrs[k] = String(v); } };
  }
  get children() { return this.kids.filter((k) => k instanceof El); }
  get id() { return this.attrs.id || ""; }
  get className() { return this.attrs.class || ""; }
  set className(v) { this.attrs.class = v; }
  get isConnected() { return document.contains(this); }
  get hidden() { return "hidden" in this.attrs; }
  set hidden(v) { if (v) this.attrs.hidden = ""; else delete this.attrs.hidden; }
  get tabIndex() { return Number(this.attrs.tabindex ?? -1); }
  set tabIndex(v) { this.attrs.tabindex = String(v); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k] ?? null; }
  get textContent() { return this.kids.map((k) => k instanceof El ? k.textContent : k).join(""); }
  set textContent(v) { this.replaceChildren(...(v === "" ? [] : [v])); }
  append(...kids) {
    for (const k of kids) {
      if (k instanceof El) k.parentNode = this;
      this.kids.push(k instanceof El ? k : String(k));
    }
  }
  replaceChildren(...kids) {
    const at = document.activeElement;
    this.children.forEach((k) => { k.parentNode = null; });
    this.kids = [];
    this.append(...kids);
    if (!document.body.contains(at)) document.activeElement = document.body;
  }
  contains(x) { for (; x; x = x.parentNode) if (x === this) return true; return false; }
  all() { return this.children.flatMap((k) => [k, ...k.all()]); }
  matches(s) {
    if (s === "[hidden]") return this.hidden;
    const m = /^(\w+)?(?:#([\w-]+))?(?:\.([\w-]+))?(?:\[(\w+)=([\w-]+)\])?$/.exec(s);
    if (!m) throw new Error("selector " + s);
    return (!m[1] || this.tagName === m[1].toUpperCase()) && (!m[2] || this.id === m[2])
      && (!m[3] || this.className.split(" ").includes(m[3])) && (!m[4] || this.attrs[m[4]] === m[5]);
  }
  closest(s) { for (let x = this; x; x = x.parentNode) if (x.matches(s)) return x; return null; }
  querySelectorAll(s) { return this.all().filter((x) => x.matches(s)); }
  querySelector(s) { return this.querySelectorAll(s)[0] ?? null; }
  addEventListener(type, f) { (this.on[type] ||= []).push(f); }
  fire(type, more = {}) {
    const e = { type, target: this, defaultPrevented: false, ...more,
                preventDefault() { this.defaultPrevented = true; } };
    for (let x = this; x; x = x.parentNode) {
      x["on" + type]?.(e);
      (x.on[type] || []).forEach((f) => f(e));
    }
    return e;
  }
  click() {
    if (this.disabled) return;
    if (this.attrs.type === "radio") {
      document.querySelectorAll(`input[name=${this.attrs.name}]`).forEach((r) => { r.checked = r === this; });
      this.fire("change");
    } else if (this.attrs.type === "checkbox") {
      this.checked = !this.checked;
      this.fire("change");
    }
    this.fire("click");
  }
  focus() { if (canFocus(this)) document.activeElement = this; }
  scrollIntoView(how) { scrolled.push([this.attrs["aria-labelledby"] || this.id, how?.block]); }
}
const build = (n) => {
  if (typeof n === "string") return n;
  const e = Object.assign(new El(n.tag), {
    attrs: { ...n.attrs }, checked: "checked" in n.attrs, value: n.attrs.value || "" });
  e.append(...n.kids.map(build));
  return e;
};
const canFocus = (e) => e.isConnected && !e.disabled && !e.closest("[hidden]");
const window = new El("window"), document = new El("document");
document.body = document.activeElement = new El("body");
document.append(document.body);
document.visibilityState = "visible";
document.createElement = (tag) => new El(tag);
const $ = (s) => document.querySelector(s);
const asked = [], timers = [], scrolled = [];
let yes = true;
const confirm = (text) => { asked.push(text); return yes; };
const setTimeout = (f, ms) => timers.push({ f, ms });
const clearTimeout = (id) => { if (id) timers[id - 1].f = null; };

// The server: what /api/sync/state says, each job's result, and answers to a POST.
const S = { state: { serato4: true, rekordbox: true, running: [], job: null, last: null, ended: [], history: [], recovery: [] },
            results: {}, on: {}, calls: [], sent: {}, n: 0 };
const api = async (path, body) => {
  S.calls.push(body === undefined ? path : [path, body]);
  if (path === "/api/sync/state") { const now = structuredClone(S.state); await S.on[path]?.(); return now; }
  if (path.startsWith("/api/sync/result?id=")) {
    const r = S.results[path.split("=")[1]];
    await S.on["/api/sync/result"]?.();
    if (!r) throw new Error("gone");
    return structuredClone(r);
  }
  S.sent[path.split("/").pop()] = body;
  return (await S.on[path]?.(body)) ?? { started: true };
};
const posts = (route) => S.calls.filter((c) => c[0] === `/api/sync/${route}`).map((c) => c[1]);
const rest = async () => { for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r)); };
const tick = async () => {
  for (const t of timers.filter((x) => x.f)) { const f = t.f; t.f = null; f(); }
  await rest();
};
const NONE = { source: null, file: null, target: null, selected: null, tags: null, destination_mode: null };
const REQUEST = { source: "rekordbox", target: "serato", selected: ["o"], tags: true, destination_mode: "replace" };
// Like the server's: a job says what it was asked for, and the last one of each kind that isn't a read is kept.
const job = (kind, status, more = {}) => {
  const { id = null, keep_changes, ...body } = S.sent[kind] || (kind === "preview" ? REQUEST : {});
  return { id: `j${++S.n}`, kind, status, message: "", ready: status === "done", stopping: false, sync_id: id,
           error: null, can_keep: false, kept: [], kept_count: 0, new_crates: false, ...NONE,
           ...(kind === "preview" ? { destination_mode: "replace" } : {}), ...body, ...more };
};
const put = (j, result) => {
  S.state.job = j;
  if (j.kind !== "catalog" && j.status !== "running") {
    S.state.last = j;
    S.state.ended = [...S.state.ended.filter((e) => e.kind !== j.kind), j];
  }
  if (result) S.results[j.id] = j.kind === "preview" ? { selected: j.selected, tags: j.tags, ...result } : result;
};
const end = async (kind, result, more) => { put(job(kind, "done", more), result); await tick(); };
const fail = async (kind, error, more) => { put(job(kind, "error", { error, ...more })); await tick(); };
const lose = (path) => { S.on[path] = () => { throw new TypeError("Load failed"); }; };
const answer = (path) => { delete S.on[path]; };

// What a person sees and does.
const focused = () => canFocus(document.activeElement) ? document.activeElement : document.body;
const click = async (name) => { button(name).focus(); await press(name); };
const seen = (e) => { for (let x = e; x; x = x.parentNode) if (x.hidden) return false; return true; };
const spell = (e) => e.hidden ? "" : e.kids.map((k) => k instanceof El ? spell(k) : k).join(" ");
const words = (id = "tab-sync") => spell($(`#${id}`)).replace(/\s+/g, " ").trim();
const button = (name) => document.querySelectorAll("button").find((b) => seen(b) && b.textContent === name);
const press = async (name) => {
  if (!button(name)) throw new Error(`no button ${name} in: ${words()}`);
  button(name).click();
  await rest();
};
const from = async (value) => { $(`input[value=${value}]`).click(); await rest(); };       // the first with it: From
const to = async (value) => {
  document.querySelectorAll("input[name=sy-to]").find((r) => r.value === value).click();
  await rest();
};
const targets = () => document.querySelectorAll("input[name=sy-to]").filter(seen).map((r) => r.value);
const items = () => $("#sy-tree").querySelectorAll(".sy-item");
const label = (row) => row.querySelector(".sy-name").textContent;
const item = (name) => items().find((row) => label(row) === name);
const names = () => items().map(label);
const ticks = () => Object.fromEntries(items().map((row) => [label(row), row.getAttribute("aria-checked")]));
const find = (text) => { $("#sy-q").value = text; $("#sy-q").fire("input"); };
const key = (k) => document.activeElement.fire("keydown", { key: k });
const visit = async () => { $("#tab-sync").hidden = false; document.fire("c9:tab", { detail: "sync" }); await rest(); };
const leave = async () => {
  $("#tab-sync").hidden = true;
  document.fire("c9:tab", { detail: "download" });
  await rest();
};

const row = (id, parent, name, more = {}) => ({ id, parent, name, folder: false, ...more });
const TREE = [row("w", "root", "Weddings", { folder: true }), row("w1", "w", "Dinner", { songs: 14 }),
              row("w2", "w", "Late", { songs: 1200 }), row("o", "root", "Opening", { songs: 64 }),
              row("x", "root", "No count")];
const open = async (tree = TREE) => { await visit(); await end("catalog", { tree }); };
const SUMMARY = { tracks_added: 41, tracks_updated: 12, crates_added: 3, memberships_changed: 3, cue_files: 300,
                  cues_replaced: 260, grid_updates: 5, available_tracks: 53, source_tracks: 71,
                  playlists: 1, tag_files: 300 };
const REPORT = (more = {}, summary = {}) => ({
  id: "r1", target: "serato", source: "rekordbox", stale: false, destination_mode: "replace",
  destination_folder: "Rekordbox Sync", summary: { ...SUMMARY, ...summary }, warnings: [], not_transferred: [],
  playlists: [row("o", "root", "Opening", { tracks: 64, transferred: 60, skipped: 4 })], ...more });
const ask = async () => { await open(); item("Opening").click(); await press("Check changes"); };
const check = async (report = REPORT()) => { await ask(); await end("preview", report); };
const past = (id, status, more) => ({ id, date: 1766000000, status, source: "rekordbox", playlists: 3, error: "",
                                      export_name: null, left: "", ...more });
const out = {};
"""


class Section(HTMLParser):
    """The Sync tab from index.html, as plain data for the stand-in page."""
    def __init__(self):
        super().__init__()
        self.top = {"tag": "main", "attrs": {}, "kids": []}
        self.stack = []

    def handle_starttag(self, tag, attrs):
        attrs = {k: v or "" for k, v in attrs}
        if not self.stack and attrs.get("id") != "tab-sync":
            return
        node = {"tag": tag, "attrs": attrs, "kids": []}
        (self.stack[-1] if self.stack else self.top)["kids"].append(node)
        if tag != "input":
            self.stack.append(node)

    def handle_endtag(self, tag):
        if self.stack:
            self.stack.pop()

    def handle_data(self, data):
        if self.stack:
            self.stack[-1]["kids"].append(data)


def run(scenario):
    """Run a few lines of script on the page and return what they put in `out`."""
    page = Section()
    page.feed(HTML)
    code = "\n".join([PAGE, f"document.body.append(build({json.dumps(page.top)}));", JS,
                      f"(async () => {{ {scenario}\nconsole.log(JSON.stringify(out)); }})()"
                      ".catch((e) => { console.error(e); process.exit(1); });"])
    done = subprocess.run([NODE, "-"], input=code, capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise AssertionError(done.stderr[-1500:])
    return json.loads(done.stdout)


class Markup(unittest.TestCase):
    def test_the_tab_the_section_and_the_script_are_wired(self):
        nav = HTML[HTML.index('<nav class="tabs"'):]
        tabs = re.findall(r'id="t-(\w+)" data-tab="(\w+)"', nav[:nav.index("</nav>")])
        self.assertEqual(tabs[-1], ("sync", "sync"))
        self.assertIn('aria-controls="tab-sync">Sync</button>', HTML)
        self.assertIn('<section id="tab-sync" role="tabpanel" aria-labelledby="t-sync" hidden>', HTML)
        self.assertLess(HTML.index("/static/sync.js"), HTML.index("/static/help.js"))

    def test_every_part_the_script_names_is_in_the_page(self):
        used = set(re.findall(r'\$\("#([\w-]+)"\)', JS))
        self.assertGreater(len(used), 10)
        self.assertEqual({i for i in used if f'id="{i}"' not in HTML}, set())

    def test_the_fixed_words(self):
        text = re.sub(r"\s+", " ", SECTION) + JS
        for words in ("Sync your libraries",
                      "Move playlists, cues and beat grids between rekordbox and Serato DJ. "
                      "You see what will change before anything is written, and you can undo a sync until Serato DJ "
                      "changes its library.",
                      "Both apps use the same music files. Nothing is copied or moved.",
                      "Reading your rekordbox library…",
                      "Sync needs Serato DJ 4. Open it once, add a song, then quit it and come back.",
                      "What Serato has no place for",
                      "None of these songs are on this Mac, so there's nothing to sync.",
                      "Synced. Open Serato DJ to see it.",
                      "A sync was cut off before it finished.",
                      "Keep my newer changes and finish"):
            self.assertIn(words, text)

    def test_undo_comes_before_serato_dj_opens(self):
        for script in ("commands.js", "playlists.js"):
            text = (ROOT / "static" / script).read_text(encoding="utf-8")
            self.assertRegex(text, r"[Uu]ndo[^.]*, do (?:it|that) before you open Serato DJ")

    def test_help_says_what_happens_to_drives_and_old_backups(self):
        guide = re.sub(r"<[^>]+>", "", (ROOT / "static" / "help.html").read_text(encoding="utf-8"))
        for words in ("With Serato DJ 4, songs on a drive are skipped",
                      "older Serato DJ, they go into that drive's Serato library",
                      "backup was made", "check changes for a sync"):
            self.assertIn(words, guide)
        self.assertNotIn("It needs Serato DJ 4.", guide)

    def test_undo_never_promises_the_same_files(self):
        self.assertNotRegex(SECTION + JS, r"(?i)identical|music files back|exactly as")

    def test_nothing_from_a_library_is_ever_read_as_markup(self):
        for never in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "alert(", "eval(",
                      "new Function"):
            self.assertNotIn(never, JS)
        self.assertNotRegex(JS, r"[`\"'][^`\"'\n]*<[a-z]+[ >]")
        self.assertNotRegex(SECTION, r"\son\w+=")

    def test_a_long_name_can_not_widen_a_narrow_window(self):
        self.assertIn("@media (max-width: 1000px) { .sy-cols { grid-template-columns: minmax(0, 1fr); } }", HTML)

    def test_messages_are_read_out_and_focus_can_be_seen(self):
        self.assertIn('id="sy-msg" role="status"', SECTION)
        self.assertIn('id="sy-said" class="sr-only" role="status"', SECTION)
        self.assertNotRegex(HTML, r"[.#]sy-[^{]*\{[^}]*outline: (?:none|0)")

    def test_help_has_a_section_for_every_tab(self):
        guide = (ROOT / "static" / "help.html").read_text(encoding="utf-8")
        topics = re.search(r"const TOPIC = \{(.*?)\};", (ROOT / "static" / "help.js").read_text(encoding="utf-8"), re.S)
        names = dict(re.findall(r'(\w+): "([\w-]+)"', topics[1]))
        self.assertEqual(set(names), {"download", "playlists", "analyze", "stems", "setid", "sync"})
        for name in names.values():
            self.assertIn(f'<h2 id="help-{name}">', guide)
        text = guide.partition('<h2 id="help-syncing-your-libraries">')[2].partition("<h2")[0]
        for words in ("same music files", "replaces", "Undo", "opening Serato DJ"):
            self.assertIn(words, text)
        self.assertNotRegex(text, r"(?i)identical|exactly as")

    def test_the_commands(self):
        tab, check = commands.COMMANDS["tabSync"], commands.COMMANDS["syncCheck"]
        self.assertEqual((tab["menu"], tab["title"], tab["default"]), ("View", "Sync", "cmd+6"))
        self.assertEqual((check["title"], check["default"]), ("Check Changes", ""))
        self.assertRegex((ROOT / "static" / "help.js").read_text(encoding="utf-8"), r"const TOPIC = \{[^}]*sync:")

    def test_a_missing_file_is_told_apart_by_the_engines_own_words(self):
        pattern = re.search(r"const GONE = /(.+?)/;", JS)[1]
        self.assertRegex(str(engine.missing_file("/Volumes/x/one.mp3")), pattern)
        self.assertNotRegex(str(engine.changed_after_sync("/m/one.mp3")), pattern)


@unittest.skipUnless(NODE, "needs node to run the page's script")
class Tree(unittest.TestCase):
    def test_reading_starts_with_the_first_visit(self):
        r = run("""out.before = S.calls.length; await visit();
                   out.posts = posts("catalog"); out.said = words();
                   await end("catalog", { tree: TREE }); out.names = names(); out.after = posts("catalog").length;""")
        self.assertEqual((r["before"], r["posts"]), (0, [{"source": "rekordbox"}]))
        self.assertIn("Reading your rekordbox library…", r["said"])
        self.assertEqual(r["names"], ["Weddings", "Opening", "No count"])
        self.assertEqual(r["after"], 1)

    def test_song_counts_come_from_the_rows_and_stay_away_when_missing(self):
        r = run("""await open(); item("Weddings").querySelector(".sy-tri").click();
                   out.rows = items().map((i) => i.querySelector(".sy-n")?.textContent ?? null);
                   item("Opening").click(); out.one = words("sy-picked");
                   item("Weddings").click(); out.more = words("sy-picked");
                   item("No count").click(); out.unknown = words("sy-picked");""")
        self.assertEqual(r["rows"], [None, "14 songs", "1,200 songs", "64 songs", None])
        self.assertEqual(r["one"], "1 playlist, 64 songs")
        self.assertEqual(r["more"], "3 playlists, up to 1,278 songs")
        self.assertEqual(r["unknown"], "4 playlists")

    def test_songs_in_nested_crates_are_counted_once(self):
        r = run("""await visit(); await end("catalog", { tree: TREE }); await from("serato");
                   await end("catalog", { tree: [row("s", "root", "Season", { folder: true, songs: 20 }),
                                                 row("m", "s", "Main", { songs: 9 }), row("a", "s", "After", { songs: 9 }),
                                                 row("n", "root", "New", { songs: 9 })] }, { source: "serato" });
                   await press("Pick all"); out.all = words("sy-picked");""")
        self.assertEqual(r["all"], "4 crates, up to 29 songs")

    def test_picking_a_folder_and_part_of_it(self):
        r = run("""await open(); item("Weddings").click(); await press("Check changes"); await end("preview", REPORT());
                   item("Weddings").querySelector(".sy-tri").click(); item("Late").click(); out.ticks = ticks();
                   await press("Check changes"); out.asked = posts("preview");""")
        self.assertEqual(r["ticks"], {"Weddings": "mixed", "Dinner": "true", "Late": "false", "Opening": "false",
                                      "No count": "false"})
        self.assertEqual(r["asked"][0]["selected"], ["w"])
        self.assertEqual(r["asked"][1], {"source": "rekordbox", "target": "serato", "selected": ["w1"], "tags": True})

    def test_by_keyboard(self):
        r = run("""await open(); items()[0].focus(); const at = () => label(document.activeElement);
                   const now = (name) => document.activeElement.getAttribute(name);
                   out.steps = [now("aria-expanded")]; const go = (k) => { key(k); out.steps.push(at()); };
                   key("ArrowRight"); out.steps.push(now("aria-expanded")); out.names = names();
                   go("ArrowRight"); out.level = now("aria-level"); go("ArrowLeft"); go("End"); go("ArrowDown");
                   go("Home"); go("ArrowUp"); go("ArrowDown");
                   out.stopped = key(" ").defaultPrevented; out.picked = now("aria-checked");
                   out.stops = items().filter((i) => i.tabIndex === 0).length;
                   go("ArrowLeft"); key("ArrowLeft"); out.shut = names();""")
        self.assertEqual(r["steps"], ["false", "true", "Dinner", "Weddings", "No count", "No count", "Weddings",
                                      "Weddings", "Dinner", "Weddings"])
        self.assertEqual(r["names"], ["Weddings", "Dinner", "Late", "Opening", "No count"])
        self.assertEqual((r["level"], r["stopped"], r["picked"], r["stops"]), ("2", True, "true", 1))
        self.assertEqual(r["shut"], ["Weddings", "Opening", "No count"])

    def test_search_lists_matches_with_their_folder(self):
        r = run("""await open(); find("LATE"); out.names = names(); out.words = words("sy-tree"); item("Late").click();
                   find("zz"); out.none = words(); find(""); out.ticks = ticks();""")
        self.assertEqual(r["names"], ["Late"])
        self.assertIn("Weddings", r["words"])
        self.assertIn("Nothing matches “zz”.", r["none"])
        self.assertEqual(r["ticks"]["Weddings"], "mixed")

    def test_each_row_says_its_place_in_its_folder(self):
        r = run("""await open(); item("Weddings").querySelector(".sy-tri").click();
                   const places = () => items().map((i) => [label(i), i.getAttribute("aria-posinset"),
                                                            i.getAttribute("aria-setsize")]);
                   out.open = places(); find("in"); out.found = places();""")
        self.assertEqual(r["open"], [["Weddings", "1", "3"], ["Dinner", "1", "2"], ["Late", "2", "2"],
                                     ["Opening", "2", "3"], ["No count", "3", "3"]])
        self.assertEqual([row[1:] for row in r["found"]], [[str(n + 1), str(len(r["found"]))]
                                                           for n in range(len(r["found"]))])

    def test_only_open_branches_of_a_big_library_are_drawn(self):
        r = run("""const tree = [];
                   for (let f = 0; f < 50; f++) {
                     tree.push(row(`f${f}`, "root", `Folder ${f}`, { folder: true }));
                     for (let i = 0; i < 10; i++) {
                       tree.push(row(`p${f}-${i}`, `f${f}`, `List ${f}-${i}`, { songs: 140 }));
                     }
                   }
                   const t = Date.now(); await open(tree); out.rows = items().length; out.ms = Date.now() - t;
                   await press("Pick all"); out.all = words("sy-picked");
                   await press("Clear"); out.none = words("sy-picked");""")
        self.assertEqual((r["rows"], r["all"], r["none"]),
                         (50, "500 playlists, up to 70,000 songs", "Nothing picked yet."))
        self.assertLess(r["ms"], 2000)

    def test_reading_again_keeps_what_was_picked(self):
        r = run("""await open(); item("Opening").click(); await press("Read again");
                   await end("catalog", { tree: [...TREE, row("n", "root", "New one")] }); out.ticks = ticks();""")
        self.assertEqual((r["ticks"]["Opening"], r["ticks"]["New one"]), ("true", "false"))

    def test_a_name_with_markup_is_only_text(self):
        r = run("""const bad = '<img src=x onerror="hack()"> & “é” 🎧';
                   await open([row("b", "root", bad, { songs: 1 })]);
                   out.name = names()[0] === bad; item(bad).click(); await press("Check changes");
                   await end("preview", REPORT({
                     source: bad, playlists: [row("b", "root", bad, { tracks: 1, transferred: 1, skipped: 0 })],
                     warnings: [{ code: "missing_file", count: 1, examples: [{ message: bad }] }] }));
                   out.shown = $("#sy-out").textContent.split(bad).length - 1; out.img = !!$("img");""")
        self.assertEqual((r["name"], r["shown"], r["img"]), (True, 3, False))

    def test_a_read_that_fails_is_not_tried_for_ever(self):
        r = run("""await visit(); await fail("catalog", "The library is damaged."); await tick(); await tick();
                   out.posts = posts("catalog").length; out.words = words();
                   await press("Try again"); out.again = posts("catalog").length;""")
        self.assertIn("The library is damaged.", r["words"])
        self.assertEqual((r["posts"], r["again"]), (1, 2))

    def test_another_source_picked_while_reading(self):
        r = run("""await visit(); S.state.job = job("catalog", "running"); await tick(); await from("serato");
                   out.stops = posts("stop"); out.id = S.state.job.id;
                   S.state.job = { ...S.state.job, status: "cancelled", message: "Stopped." }; await tick();
                   out.read = posts("catalog").map((c) => c.source);""")
        self.assertEqual((r["stops"], r["read"]), ([{"id": r["id"]}], ["rekordbox", "serato"]))

    def test_another_source_never_stops_another_pages_job(self):
        r = run("""await visit(); S.state.job = job("apply", "running"); await tick(); await from("serato");
                   out.apply = posts("stop").length;
                   S.state.job = job("catalog", "running", { source: "file", file: "/m/theirs.m3u8" }); await tick();
                   await from("rekordbox"); await from("serato"); out.read = posts("stop").length;""")
        self.assertEqual((r["apply"], r["read"]), (0, 0))

    def test_a_read_for_another_page_never_lands_under_this_source(self):
        r = run("""await visit(); const old = [row("s", "root", "Their crate")]; await from("serato");
                   await end("catalog", { tree: old }, { source: "rekordbox" }); out.names = names();
                   out.read = posts("catalog").map((c) => c.source);
                   await end("catalog", { tree: TREE }); out.after = names().length;""")
        self.assertEqual((r["names"], r["read"], r["after"]), ([], ["rekordbox", "serato"], 3))
        r = run("""await open(); await from("serato");
                   put(job("catalog", "done", { source: "rekordbox" }), { tree: [row("b", "root", "Wrong")] });
                   await tick(); out.names = names(); out.words = words("sy-empty");""")
        self.assertEqual(r["names"], [])
        self.assertIn("Reading your Serato DJ library…", r["words"])

    def test_a_read_refused_because_another_page_is_busy_comes_later(self):
        r = run("""S.on["/api/sync/catalog"] = () => {
                     put(job("preview", "running", { selected: ["x"] })); answer("/api/sync/catalog");
                     throw new Error("Wait for the current sync to finish."); };
                   await visit(); out.words = words("sy-empty"); out.reads = posts("catalog").length;
                   await end("preview", REPORT(), { selected: ["x"] }); out.after = posts("catalog").length;""")
        self.assertNotIn("Wait for", r["words"])
        self.assertEqual((r["reads"], r["after"]), (1, 2))

    def test_a_refused_read_comes_even_when_the_other_job_has_already_ended(self):
        r = run("""S.on["/api/sync/catalog"] = () => {
                     put(job("preview", "done", { selected: ["x"] }), REPORT()); answer("/api/sync/catalog");
                     throw new Error("Wait for the current sync to finish."); };
                   await visit(); out.words = words("sy-empty"); out.reads = posts("catalog").length;""")
        self.assertEqual((r["words"], r["reads"]), ("Reading your rekordbox library…", 2))

    def test_a_read_that_fails_at_once_is_not_tried_again(self):
        r = run("""S.on["/api/sync/catalog"] = () => { put(job("catalog", "error", { error: "Damaged.",
                                                                               source: "rekordbox" })); };
                   await visit(); await tick(); out.words = words("sy-empty"); out.reads = posts("catalog").length;""")
        self.assertEqual((r["words"], r["reads"]), ("Damaged. Try again", 1))

    def test_the_box_says_that_it_reads(self):
        r = run("""await visit(); out.words = words("sy-empty"); await open(); await from("file");
                   S.on["/api/sync/choose-file"] = () => ({ file: "/m/x.m3u8", name: "x.m3u8" });
                   await press("Choose a playlist file…"); out.file = words("sy-empty");""")
        self.assertEqual((r["words"], r["file"]), ("Reading your rekordbox library…", "Reading x.m3u8…"))

    def test_a_smart_playlist_that_cannot_be_read_has_no_number(self):
        r = run("""await open([row("s", "root", "Smart", { songs: null })]); out.row = words("sy-tree");
                   item("Smart").click(); out.picked = words("sy-picked");""")
        self.assertEqual((r["row"], r["picked"]), ("Smart", "1 playlist"))

    def test_without_serato_4(self):
        r = run("""S.state.serato4 = false; await open(); item("Opening").click(); out.words = words();
                   out.off = $("#sy-go").disabled; await from("serato"); out.posts = posts("catalog").length;""")
        self.assertIn("Sync needs Serato DJ 4. Open it once, add a song, then quit it and come back.", r["words"])
        self.assertEqual((r["off"], r["posts"]), (True, 1))


@unittest.skipUnless(NODE, "needs node to run the page's script")
class Review(unittest.TestCase):
    def test_it_shows_the_replaced_cues_and_takes_the_focus(self):
        r = run("""await check(); out.words = words("sy-out"); out.focus = document.activeElement.textContent;
                   out.off = button("Sync to Serato").disabled; out.applied = posts("apply").length;""")
        for part in ("Cues in Serato are replaced by rekordbox's in 260 files.", "41 new songs", "12 updated songs",
                     "3 new crates", "Opening: 60 of 64 songs"):
            self.assertIn(part, r["words"])
        self.assertEqual(r["focus"], "What will change in Serato DJ")
        self.assertEqual((r["off"], r["applied"]), (False, 0))

    def test_a_skipped_playlist_is_named_in_a_review_and_after_an_export(self):
        r = run("""const message = "“Peak” was skipped, because Cloud9Music can't work it out.";
                   await check(REPORT({ warnings: [{ code: "smart_unsupported", count: 1, examples: [{ message }] }] }));
                   out.review = words("sy-out"); await to("m3u"); $("#sy-save").click(); await rest();
                   await end("export", { folder: "/m/Playlists", file: null, playlists: 1, songs: 2, skipped: 0,
                                         warnings: [{ code: "smart_unsupported", message }] });
                   out.export = words("sy-out");""")
        for part in ("Intelligent playlists that were skipped (1)",
                     "Cloud9Music can't work out which songs they hold, so it left them out.", "“Peak” was skipped"):
            self.assertIn(part, r["review"])
            self.assertIn(part, r["export"])
        self.assertIn("Saved 1 playlist file with 2 songs", r["export"])

    def test_every_kind_of_warning_is_in_words(self):
        r = run("""const w = (code, count, message, path) => ({ code, count, examples: [{ message, path }] });
                   const cloud = "In the cloud, not on this Mac. "
                     + "Download the file to this Mac, then check again: /m/a.mp3";
                   const lost = "Cloud9Music can't find this song on this Mac. "
                     + "Put the file back, then check again: /m/b.mp3";
                   await check(REPORT({
                     warnings: [w("cloud_placeholder", 10, cloud), w("missing_file", 8, lost),
                       w("kept_crate", 2, "None of the songs in “Late” can be synced now"),
                       w("not_writable", 1, "Locked", "/m/c.mp3"),
                       w("mp3_timing", 1, "Some MP3 decoders differ"),
                       w("brand_new_code", 3, "Something else happened")],
                     not_transferred: [{ field: "my_tags", reason: "Serato DJ has no My Tag field",
                                          count: 7, tracks: ["A - B"] }] }));
                   out.words = words("sy-out");""")
        for part in ("18 songs won't be sent", "Cloud9Music never downloads them", "/m/a.mp3 and 9 more", "/m/b.mp3",
                     "What Serato has no place for", "Serato DJ has no My Tag field",
                     "2 crates stay as they are, because none of their songs are on this Mac", "/m/c.mp3",
                     "Some MP3 decoders differ", "Something else happened"):
            self.assertIn(part, r["words"])

    def test_a_locked_library_is_said_once_above_the_rest_and_sync_stays_on(self):
        r = run("""const locked = "Your Serato library can't be changed. Unlock it, then check the changes again.";
                   const w = (code, message) => ({ code, count: 1, examples: [{ message }] });
                   await check(REPORT({ warnings: [w("missing_file", "/m/b.mp3"), w("library_locked", locked)] }));
                   out.words = words("sy-out"); out.off = button("Sync to Serato").disabled;""")
        said = "Your Serato library can't be changed. Unlock it, then check the changes again."
        self.assertEqual(r["words"].count(said), 1)
        self.assertLess(r["words"].index(said), r["words"].index("won't be sent"))
        self.assertNotIn("Other things to know", r["words"])
        self.assertFalse(r["off"])

    def test_a_song_with_two_reasons_is_counted_once(self):
        r = run("""const w = (code) => ({ code, count: 2, examples: [{ message: "a" }, { message: "b" }] });
                   await check(REPORT({ warnings: [w("missing_file"), w("external_volume")] }, { source_tracks: 55 }));
                   out.words = words("sy-out");""")
        self.assertIn("2 songs won't be sent", r["words"])

    def test_an_edited_set_says_it_gets_a_new_crate(self):
        r = run("""const opening = row("o", "root", "Opening (2)", { tracks: 64, transferred: 64, skipped: 0 });
                   await check(REPORT({ playlists: [opening] })); out.words = words("sy-out");""")
        self.assertIn("“Opening” goes in a new crate, “Opening (2)”", r["words"])
        self.assertIn("it stays as it is", r["words"])

    def test_a_new_page_says_it_too_once_the_playlists_are_read(self):
        r = run("""put(job("preview", "done"), REPORT({
                     playlists: [row("o", "root", "Opening (2)", { tracks: 64, transferred: 64, skipped: 0 })] }));
                   await visit(); await end("catalog", { tree: TREE }); out.words = words("sy-out");""")
        self.assertIn("“Opening” goes in a new crate, “Opening (2)”", r["words"])

    def test_nothing_to_send_can_not_be_synced(self):
        r = run("""await check(REPORT({}, {
                     tracks_added: 0, tracks_updated: 0, crates_added: 0, memberships_changed: 0, cue_files: 0,
                     cues_replaced: 0, grid_updates: 0, available_tracks: 0, tag_files: 0 }));
                   const go = button("Sync to Serato"); go.click();
                   out.words = words("sy-out"); out.off = go.disabled; out.posts = posts("apply").length;""")
        self.assertIn("None of these songs are on this Mac, so there's nothing to sync.", r["words"])
        self.assertNotRegex(r["words"], "since the last sync|No cues in Serato")
        self.assertEqual((r["off"], r["posts"]), (True, 0))

    def test_a_stale_review_can_not_be_synced(self):
        r = run("""await check(REPORT({ stale: true })); out.off = button("Sync to Serato").disabled;
                   out.words = words("sy-out");""")
        self.assertTrue(r["off"])
        self.assertIn("A library changed while Cloud9Music was checking.", r["words"])

    def test_it_stops_fitting_when_the_choice_changes(self):
        r = run("""await check(); const go = button("Sync to Serato"); item("No count").click(); out.off = go.disabled;
                   out.words = words("sy-out"); item("No count").click(); out.on = go.disabled;""")
        self.assertEqual((r["off"], r["on"]), (True, False))
        self.assertIn("Check the changes again", r["words"])

    def test_the_cue_choice_must_be_the_one_that_was_checked(self):
        for first in (True, False):
            with self.subTest(first):
                r = run(f"""if (!{json.dumps(first)}) $("#sy-tags").click();
                            await check(); out.asked = posts("preview")[0].tags;
                            const go = button("Sync to Serato"); out.words = words("sy-out");
                            $("#sy-tags").click(); out.off = go.disabled; out.why = words("sy-stops");
                            $("#sy-tags").click(); await press("Sync to Serato"); out.body = posts("apply");""")
                self.assertEqual((r["asked"], r["off"]), (first, True))
                self.assertIn("Check the changes again", r["why"])
                self.assertEqual("Cues and beat grids won't be sent" in r["words"], not first)
                self.assertEqual("260" in r["words"], first)
                self.assertEqual(r["body"], [{"id": "r1", "tags": first}])

    def test_it_must_be_for_the_source_and_target_on_the_page(self):
        r = run("""await check(); const go = button("Sync to Serato"); await to("m3u"); out.target = go.disabled;
                   await to("serato"); out.back = go.disabled; await from("serato");
                   await end("catalog", { tree: TREE }); item("Opening").click(); out.source = go.disabled;
                   S.on["/api/sync/choose-file"] = () => ({ file: "/m/x.m3u8", name: "x.m3u8" });
                   await from("file"); await press("Choose a playlist file…"); await end("catalog", { tree: TREE });
                   item("Opening").click(); await to("serato"); out.file = go.disabled;""")
        self.assertEqual((r["target"], r["back"], r["source"], r["file"]), (True, False, True, True))

    def test_another_pages_review_is_not_shown_as_this_ones(self):
        r = run("""await check(); const theirs = { selected: ["x"] };
                   await end("preview", REPORT({ id: "r2", summary: { ...SUMMARY, cues_replaced: 7 } }), theirs);
                   await window.C9Sync.load(); out.words = words("sy-out");
                   await press("Sync to Serato"); out.body = posts("apply");""")
        self.assertIn("260 files", r["words"])
        self.assertEqual(r["body"], [{"id": "r1", "tags": True}])

    def test_it_arrives_with_the_heading_at_the_top_of_the_window(self):
        r = run("""await check(); out.last = scrolled.at(-1); out.focus = document.activeElement.id;""")
        self.assertEqual((r["last"], r["focus"]), (["sy-review-h", "start"], "sy-review-h"))
        self.assertRegex(HTML, r"\.sy-review \{ scroll-margin-top: \d+px")

    def test_the_whole_library_is_sent_as_such_and_said_first(self):
        r = run("""await open(); item("Opening").click(); out.some = words("sy-why"); await press("Pick all");
                   out.all = words("sy-why"); await press("Check changes"); out.body = posts("preview")[0];
                   await end("preview", REPORT()); out.off = button("Sync to Serato").disabled;
                   item("Opening").click(); out.fewer = button("Sync to Serato").disabled; item("Opening").click();
                   await to("m3u"); out.files = words("sy-why");
                   await press("Save playlist files"); out.saved = posts("export")[0].selected;""")
        self.assertNotIn("All Tracks", r["some"] + r["files"])
        self.assertIn("whole library", r["all"])
        self.assertIn("“All Tracks”", r["all"])
        self.assertIsNone(r["body"]["selected"])
        self.assertEqual((r["off"], r["fewer"], r["saved"]), (False, True, ["w", "o", "x"]))

    def test_all_crates_or_a_whole_file_are_sent_by_name(self):
        r = run("""await open(); await from("serato"); await end("catalog", { tree: TREE }); await press("Pick all");
                   await press("Check changes"); out.asked = posts("preview")[0].selected;
                   out.why = words("sy-why");""")
        self.assertEqual((r["asked"], r["why"]), (["w", "o", "x"], ""))

    def test_changed_crates_offer_new_ones(self):
        r = run("""await ask(); await fail("preview", "Crates were changed.", { new_crates: true });
                   out.words = words("sy-out"); await press("Use new crates"); out.body = posts("preview")[1];
                   await end("preview", REPORT({ destination_mode: "new" })); out.after = words("sy-out");""")
        self.assertIn("Crates were changed.", r["words"])
        self.assertEqual(r["body"], {"source": "rekordbox", "target": "serato", "selected": ["o"], "tags": True,
                                     "destination_mode": "new"})
        self.assertIn("The crates you have now stay as they are.", r["after"])


@unittest.skipUnless(NODE, "needs node to run the page's script")
class Jobs(unittest.TestCase):
    def test_a_running_one_shows_its_words_and_can_be_stopped(self):
        r = run("""await ask(); S.state.job = job("preview", "running", { message: "Checking songs: 1,200 / 70,000" });
                   await tick(); out.words = words("sy-work"); out.every = timers.filter((t) => t.f).map((t) => t.ms);
                   await press("Stop"); out.stops = posts("stop"); out.id = S.state.job.id;
                   S.state.job.stopping = true; await tick(); out.stopping = words("sy-work");
                   out.off = $("#sy-stop").getAttribute("aria-disabled");
                   await press("Stop"); out.once = posts("stop").length;
                   put({ ...S.state.job, status: "cancelled", message: "Stopped. Nothing was changed." });
                   await tick(); out.after = words("sy-out"); out.gone = $("#sy-work").hidden;""")
        self.assertIn("Checking songs: 1,200 / 70,000", r["words"])
        self.assertEqual((r["every"], r["stops"], r["off"], r["once"], r["gone"]),
                         ([1000], [{"id": r["id"]}], "true", 1, True))
        self.assertIn("Stopping…", r["stopping"])
        self.assertEqual(r["after"], "Stopped. Nothing was changed.")

    def test_stop_waits_until_it_knows_which_job(self):
        r = run("""await open(); item("Opening").click(); put(job("preview", "done", { selected: ["x"] }), REPORT());
                   S.on["/api/sync/preview"] = () => new Promise(() => {}); await press("Check changes");
                   out.early = $("#sy-stop").getAttribute("aria-disabled"); await press("Stop");
                   out.none = posts("stop").length; S.state.job = job("preview", "running"); await tick();
                   await press("Stop"); out.stops = posts("stop"); out.id = S.state.job.id;""")
        self.assertEqual((r["early"], r["none"], r["stops"]), ("true", 0, [{"id": r["id"]}]))

    def test_a_stop_that_came_too_late_is_not_shown_on_the_next_job(self):
        r = run("""await ask(); put(job("preview", "running")); await tick();
                   S.on["/api/sync/stop"] = () => { S.state.job = job("export", "running", { message: "Saving" });
                                                    return { stopping: false }; };
                   await press("Stop"); out.words = words("sy-work");""")
        self.assertEqual(r["words"], "Saving Stop")

    def test_the_focus_goes_to_stop_and_comes_back(self):
        r = run("""await open(); item("Opening").click(); await click("Check changes"); out.check = focused().id;
                   put(job("preview", "running")); await tick(); await click("Stop"); out.stopping = focused().id;
                   await end("preview", REPORT()); out.review = focused().id;
                   await click("Read again"); out.read = focused().id;
                   await end("catalog", { tree: TREE }); out.back = focused().textContent;
                   await click("Sync to Serato"); out.sync = focused().id;""")
        self.assertEqual((r["check"], r["stopping"], r["review"]), ("sy-stop", "sy-stop", "sy-review-h"))
        self.assertEqual((r["read"], r["back"], r["sync"]), ("sy-stop", "Read again", "sy-stop"))

    def test_the_focus_never_falls_to_the_page(self):
        r = run("""await open(); item("Opening").click(); $("#sy-go").focus();
                   put(job("preview", "running", { selected: ["x"] })); await window.C9Sync.load();
                   out.theirs = focused().id;
                   await end("preview", REPORT(), { selected: ["x"] }); out.after = focused().id;
                   S.state.sending = true; await window.C9Sync.load(); out.sending = focused().getAttribute("value");
                   S.state.sending = false; await tick(); await click("Read again"); items()[1].focus();
                   await end("catalog", { tree: TREE }); out.row = label(focused());""")
        self.assertEqual((r["theirs"], r["after"], r["sending"], r["row"]),
                         ("sy-stop", "sy-go", "rekordbox", "Opening"))

    def test_a_read_nobody_asked_for_leaves_the_focus_alone(self):
        r = run("""await open(); $("input[value=serato]").focus(); await from("serato");
                   out.focus = focused().getAttribute("value"); out.read = posts("catalog").length;""")
        self.assertEqual((r["focus"], r["read"]), ("serato", 2))

    def test_leaving_the_tab_stops_the_polling_and_coming_back_finds_the_result(self):
        r = run("""await ask(); S.state.job = job("preview", "running"); await tick(); await leave();
                   const n = S.calls.length; await tick(); await tick(); out.quiet = S.calls.length - n;
                   put({ ...S.state.job, status: "done" }, REPORT()); await visit();
                   out.words = words("sy-out"); out.names = names().length;""")
        self.assertEqual((r["quiet"], r["names"]), (0, 3))
        self.assertIn("260 files", r["words"])

    def test_changed_crates_can_be_solved_on_a_new_page(self):
        r = run("""put(job("preview", "error", { error: "Crates were changed.", new_crates: true })); await visit();
                   out.early = button("Use new crates").disabled; await end("catalog", { tree: TREE });
                   await press("Use new crates"); out.body = posts("preview");""")
        self.assertTrue(r["early"])
        self.assertEqual([(b["selected"], b["destination_mode"]) for b in r["body"]], [(["o"], "new")])

    def test_a_new_page_finds_the_last_result(self):
        r = run("""put(job("preview", "done"), REPORT()); await visit();
                   out.words = words("sy-out"); out.read = posts("catalog").length;""")
        self.assertIn("260 files", r["words"])
        self.assertEqual(r["read"], 1)

    def test_a_new_page_shows_the_choices_its_review_was_made_for(self):
        r = run("""put(job("preview", "done", { selected: ["w", "x"], tags: false }), REPORT()); await visit();
                   out.early = button("Sync to Serato").disabled; await end("catalog", { tree: TREE });
                   out.ticks = ticks(); out.cues = $("#sy-tags").checked; await press("Sync to Serato");
                   out.body = posts("apply");""")
        self.assertEqual(r["ticks"], {"Weddings": "true", "Opening": "false", "No count": "true"})
        self.assertEqual((r["early"], r["cues"], r["body"]), (True, False, [{"id": "r1", "tags": False}]))

    def test_a_new_page_knows_a_review_of_a_file_and_of_the_whole_library(self):
        r = run("""put(job("preview", "done", { source: "file", file: "/m/x.m3u8", target: "xml" }),
                       REPORT({ target: "xml", source: "x.m3u8" })); await visit(); out.read = posts("catalog");
                   out.from = $("input[value=file]").checked; out.name = words("sy-file-name");
                   await end("catalog", { tree: TREE }); out.off = button("Save XML file").disabled;""")
        self.assertEqual(r["read"], [{"source": "file", "file": "/m/x.m3u8"}])
        self.assertEqual((r["from"], r["name"], r["off"]), (True, "x.m3u8", False))
        r = run("""put(job("preview", "done", { selected: null }), REPORT()); await visit();
                   await end("catalog", { tree: TREE }); out.picked = words("sy-picked");
                   out.off = button("Sync to Serato").disabled;""")
        self.assertEqual((r["picked"], r["off"]), ("4 playlists", False))

    def test_a_result_outlives_the_reads_of_other_pages(self):
        r = run("""put(job("preview", "done"), REPORT()); put(job("catalog", "done", { source: "rekordbox" }));
                   await visit(); await end("catalog", { tree: TREE }); out.words = words("sy-out");""")
        self.assertIn("260 files", r["words"])

    def test_a_sync_seen_from_a_second_page_takes_the_review_away(self):
        for sync_id, said in (("r1", True), ("r9", False)):
            with self.subTest(sync_id):
                r = run(f"""await check(); S.state.history = [past("r1", "complete")];
                            put(job("apply", "done", {{ sync_id: "{sync_id}" }}), {{ status: "complete",
                              message: "Synced. Open Serato DJ to see it.", summary: SUMMARY, not_transferred: [] }});
                            put(job("catalog", "done", {{ source: "rekordbox" }})); await visit();
                            out.review = !!button("Sync to Serato"); out.words = words("sy-out");""")
                self.assertFalse(r["review"])
                self.assertEqual("Synced." in r["words"], said)

    def test_a_sync_is_shown_even_when_another_page_finished_a_check_first(self):
        r = run("""await check(); await press("Sync to Serato"); S.state.history = [past("r1", "complete")];
                   put(job("apply", "done"), { status: "complete", message: "Synced. Open Serato DJ to see it.",
                                               summary: SUMMARY, not_transferred: [] });
                   put(job("preview", "done", { selected: ["x"] }), REPORT({ id: "r2" })); await tick();
                   out.words = words("sy-out"); out.undo = !!button("Undo"); out.review = !!button("Sync to Serato");""")
        self.assertIn("Synced. Open Serato DJ to see it.", r["words"])
        self.assertEqual((r["undo"], r["review"]), (True, False))

    def test_a_sync_that_wrote_nothing_keeps_its_review_while_it_runs(self):
        r = run("""await check(); S.state.history = [past("r1", "running")]; await press("Sync to Serato");
                   put(job("apply", "running")); await tick(); S.state.history = [];
                   await fail("apply", "Quit Serato DJ Pro first, then try again.");
                   out.review = !!button("Sync to Serato");""")
        self.assertTrue(r["review"])

    def test_a_lost_result_is_asked_for_again(self):
        r = run("""await ask(); put(job("preview", "running")); await tick(); lose("/api/sync/result");
                   await end("preview", REPORT()); await tick(); out.lost = words("sy-msg");
                   out.every = timers.filter((t) => t.f).map((t) => t.ms); answer("/api/sync/result"); await tick();
                   out.words = words("sy-out"); out.after = words("sy-msg");
                   out.focus = document.activeElement.id; out.quiet = timers.filter((t) => t.f).length;""")
        self.assertRegex(r["lost"], "tries again")
        self.assertNotIn("Load failed", r["lost"])
        self.assertIn("260 files", r["words"])
        self.assertEqual((r["every"], r["after"], r["focus"], r["quiet"]), ([1000], "", "sy-review-h", 0))

    def test_a_sync_whose_result_is_lost_never_leaves_its_review_ready(self):
        r = run("""await check(); await press("Sync to Serato"); lose("/api/sync/result");
                   await end("apply", { status: "complete", message: "Synced. Open Serato DJ to see it.",
                                        summary: SUMMARY, not_transferred: [] });
                   out.off = button("Sync to Serato")?.disabled ?? true; S.state.history = [past("r1", "complete")];
                   answer("/api/sync/result"); await tick(); out.words = words("sy-out");""")
        self.assertTrue(r["off"])
        self.assertIn("Synced. Open Serato DJ to see it.", r["words"])

    def test_playlists_whose_result_is_lost_are_asked_for_again(self):
        r = run("""await visit(); lose("/api/sync/result"); await end("catalog", { tree: TREE });
                   answer("/api/sync/result"); await tick(); out.names = names().length;
                   out.posts = posts("catalog").length;""")
        self.assertEqual((r["names"], r["posts"]), (3, 1))

    def test_a_lost_connection_is_said_in_words_and_goes_away(self):
        r = run("""await open(); lose("/api/sync/state"); await window.C9Sync.load(); out.lost = words("sy-msg");
                   answer("/api/sync/state"); await tick(); out.after = words("sy-msg");
                   item("Opening").click(); lose("/api/sync/preview"); await press("Check changes");
                   out.start = words("sy-msg");""")
        self.assertIn("quit Cloud9Music and open it again", r["lost"])
        self.assertNotIn("Load failed", r["lost"] + r["start"])
        self.assertEqual(r["after"], "")
        self.assertIn("Try again", r["start"])

    def test_a_new_page_waits_for_a_running_job_before_it_reads(self):
        r = run("""S.state.job = job("apply", "running", { message: "Writing cues and beat grids: 3 / 40" });
                   await visit(); out.words = words("sy-work"); out.posts = posts("catalog").length;""")
        self.assertIn("Writing cues and beat grids: 3 / 40", r["words"])
        self.assertEqual(r["posts"], 0)

    def test_an_answer_that_comes_after_leaving_starts_no_polling(self):
        r = run("""await ask(); S.state.job = job("preview", "running"); let go;
                   S.on["/api/sync/state"] = () => new Promise((done) => { go = done; });
                   await tick(); await leave(); go(); await rest(); out.timers = timers.filter((t) => t.f).length;""")
        self.assertEqual(r["timers"], 0)

    def test_an_older_answer_never_replaces_a_newer_one(self):
        r = run("""await open(); let go; S.on["/api/sync/state"] = () => new Promise((done) => { go = done; });
                   S.state.history = [past("old", "running")]; window.C9Sync.load(); delete S.on["/api/sync/state"];
                   S.state.history = [past("new", "restored")]; await window.C9Sync.load(); go(); await rest();
                   out.words = words("sy-list");""")
        self.assertIn("Undone", r["words"])

    def test_one_lost_answer_does_not_end_the_wait(self):
        r = run("""await ask(); S.state.job = job("preview", "running"); await tick();
                   S.on["/api/sync/state"] = () => { throw new Error("Load failed"); }; await tick();
                   delete S.on["/api/sync/state"]; await end("preview", REPORT()); out.words = words("sy-out");""")
        self.assertIn("260 files", r["words"])

    def test_a_refused_start_says_why(self):
        r = run("""await open(); item("Opening").click();
                   S.on["/api/sync/preview"] = () => { throw new Error("Wait for the current sync to finish."); };
                   await press("Check changes"); out.words = words("sy-msg"); out.off = $("#sy-go").disabled;""")
        self.assertEqual((r["words"], r["off"]), ("Wait for the current sync to finish.", False))

    def test_a_sync_ends_with_undo_in_reach(self):
        r = run("""await check(); await press("Sync to Serato"); out.body = posts("apply");
                   S.state.history = [past("r1", "complete")];
                   const done = "Synced. Open Serato DJ to see it.";
                   await end("apply", { status: "complete", message: done, summary: SUMMARY, kept: [], kept_count: 0,
                                        not_transferred: [] }, { sync_id: "r1" });
                   out.words = words("sy-out"); out.focus = document.activeElement.textContent;
                   out.review = !!button("Sync to Serato");
                   await press("Undo"); out.asked = asked; out.undo = posts("undo");""")
        self.assertEqual(r["body"], [{"id": "r1", "tags": True}])
        self.assertIn("41 new songs", r["words"])
        self.assertEqual((r["focus"], r["review"]), ("Synced. Open Serato DJ to see it.", False))
        self.assertEqual((len(r["asked"]), r["undo"]), (1, [{"id": "r1"}]))
        self.assertRegex(r["asked"][0], "Serato library, and the cues and beat grids")
        self.assertIn("do it before you open Serato DJ", r["words"])

    def test_an_app_that_is_open_is_named_and_the_review_stays(self):
        r = run("""await check(); S.state.running = ["Serato DJ Pro"]; await press("Sync to Serato");
                   await fail("apply", "Quit Serato DJ Pro first, then try again.", { sync_id: "r1" });
                   out.words = words("sy-out"); out.off = button("Sync to Serato").disabled;""")
        for part in ("Quit Serato DJ Pro first, then try again.", "Quit Serato DJ Pro before you sync.", "260 files"):
            self.assertIn(part, r["words"])
        self.assertFalse(r["off"])

    def test_serato_goes_to_an_xml_file(self):
        r = run("""await open(); await from("serato"); out.read = posts("catalog")[1];
                   await end("catalog", { tree: TREE });
                   out.to = targets(); item("Opening").click(); await press("Check changes");
                   out.asked = posts("preview")[0].target;
                   await end("preview", REPORT({ target: "xml", source: "Serato DJ",
                                                 summary: { available_tracks: 3, source_tracks: 3, playlists: 1 } }));
                   out.words = words("sy-out"); const saved = { folder: "/d/Sync", file: "/d/Sync/a.xml" };
                   await press("Save XML file"); out.save = posts("export");
                   await end("export", saved, { message: "Your XML file is ready. Import it in rekordbox." });
                   out.done = words("sy-out"); await press("Show in Finder"); out.show = S.calls.at(-1);
                   await from("rekordbox"); out.reads = posts("catalog").length; out.names = names().length;""")
        self.assertEqual((r["read"], r["to"], r["asked"]), ({"source": "serato"}, ["xml", "m3u"], "xml"))
        self.assertNotIn("Cues in Serato", r["words"])
        self.assertEqual(r["save"], [{"id": "r1"}])
        self.assertIn("Import it in rekordbox", r["done"])
        self.assertEqual(r["show"], ["/api/open", {"path": "/d/Sync/a.xml"}])
        self.assertEqual((r["reads"], r["names"]), (2, 3))

    def test_playlist_files_need_no_review(self):
        r = run("""await open(); item("Opening").click(); await to("m3u"); out.check = !!button("Check changes");
                   S.on["/api/sync/export"] = () => new Promise(() => {}); await press("Save playlist files");
                   out.body = posts("export"); out.busy = words("sy-work");
                   await end("export", { folder: "/d/Sync/P", file: null, playlists: 2, songs: 30, skipped: 4 });
                   out.words = words("sy-out");""")
        self.assertEqual((r["check"], r["body"]),
                         (False, [{"source": "rekordbox", "selected": ["o"], "target": "m3u"}]))
        self.assertIn("Making the playlist files…", r["busy"])
        self.assertIn("Saved 2 playlist files with 30 songs", r["words"])
        self.assertIn("4 songs left out", r["words"])
        self.assertIn("Songs that are only in the cloud are included", r["words"])

    def test_a_playlist_file(self):
        r = run("""await open(); await from("file"); out.reads = posts("catalog").length; out.to = targets();
                   S.on["/api/sync/choose-file"] = () => ({ file: "/m/x.m3u8", name: "x.m3u8" });
                   await press("Choose a playlist file…"); out.read = posts("catalog").at(-1);
                   await end("catalog", { tree: TREE }); item("Opening").click(); await press("Check changes");
                   out.file = posts("preview")[0].file; await end("preview", REPORT({ source: "x.m3u8" }));
                   out.words = words("sy-out");""")
        self.assertEqual((r["reads"], r["to"]), (1, ["serato", "xml", "m3u"]))
        self.assertEqual((r["read"], r["file"]), ({"source": "file", "file": "/m/x.m3u8"}, "/m/x.m3u8"))
        self.assertIn("Cues in Serato are replaced by the ones from x.m3u8 in 260 files.", r["words"])


@unittest.skipUnless(NODE, "needs node to run the page's script")
class Undo(unittest.TestCase):
    def test_it_asks_first(self):
        r = run("""S.state.history = [past("a", "complete")]; await open(); yes = false; await press("Undo");
                   out.undo = posts("undo").length; out.asked = asked.length;""")
        self.assertEqual((r["undo"], r["asked"]), (0, 1))

    def test_what_can_not_be_put_back_is_listed_before_keeping_it(self):
        r = run("""const gone = "This file isn't there any more: /Volumes/D/a.mp3.";
                   const changed = "This song changed after the sync, so it wasn't put back: /m/b.mp3.";
                   await open(); await window.C9Sync.undo("a");
                   await fail("undo", `${gone} In all, 60 songs can't be put back now.`, {
                     sync_id: "a", can_keep: true, kept_count: 60,
                     kept: [{ kind: "song", path: "/Volumes/D/a.mp3", message: gone },
                            { kind: "song", path: "/Volumes/D/c.mp3", message: gone.replace("a.mp3", "c.mp3") },
                            { kind: "library", path: "/s/root.sqlite", message: "Your Serato library changed." },
                            { kind: "song", path: "/m/b.mp3", message: changed }] });
                   out.words = words("sy-out"); await press("Keep my newer changes and finish");
                   out.body = posts("undo")[1];""")
        for part in ("a.mp3 /Volumes/D", "c.mp3 /Volumes/D", "b.mp3 /m", "and 56 more",
                     "Your Serato library changed.", "In all, 60 songs can't be put back now."):
            self.assertIn(part, r["words"])
        for reason in ("This file isn't there any more", "it wasn't put back"):
            self.assertEqual(r["words"].count(reason), 1)
        self.assertLess(r["words"].index("connect the drive first"), r["words"].index("Keep my newer changes"))
        self.assertEqual(r["body"], {"id": "a", "keep_changes": True})

    def test_keeping_is_only_offered_when_it_helps(self):
        r = run("""const keep = "Keep my newer changes and finish"; await open(); await window.C9Sync.undo("a");
                   await fail("undo", "Quit rekordbox first, then try again.", { sync_id: "a" });
                   out.plain = !!button(keep);
                   await window.C9Sync.undo("a"); const message = "This song changed: /m/b.mp3.";
                   await fail("undo", message, { sync_id: "a", can_keep: true, kept_count: 1,
                                                 kept: [{ kind: "song", path: "/m/b.mp3", message }] });
                   out.changed = !!button(keep); out.words = words("sy-out");""")
        self.assertEqual((r["plain"], r["changed"]), (False, True))
        self.assertNotIn("connect the drive", r["words"])

    def test_history_offers_it_only_where_there_is_something_to_undo(self):
        r = run("""S.state.history = [past("a", "complete"), past("b", "restored"),
                     past("c", "partly_restored", { left: "2 songs and your Serato library" }),
                     past("d", "exported", { export_name: "Serato Sync.xml", source: "Serato DJ" }),
                     past("e", "damaged", { error: "The record is damaged." }), past("f", "running")];
                   await open(); const rows = $("#sy-list").querySelectorAll(".sy-row");
                   out.words = rows.map((x) => x.textContent);
                   out.buttons = rows.map((x) => x.querySelectorAll("button").length);""")
        self.assertEqual(r["buttons"], [1, 0, 1, 0, 0, 0])
        parts = ("rekordbox → Serato DJ, 3 playlists", "Undone", "2 songs and your Serato library", "Serato Sync.xml",
                 "The record is damaged.", "Working on it now")
        for words, part in zip(r["words"], parts):
            self.assertIn(part, words)

    def test_a_send_is_named_and_the_page_goes_on_when_it_ends(self):
        r = run("""S.state.sending = true; S.state.history = [past("a", "complete"), past("s", "running")];
                   await visit(); out.words = words(); out.off = button("Undo").disabled; out.stop = !!button("Stop");
                   out.reads = posts("catalog").length; await window.C9Sync.undo("a"); out.undo = posts("undo").length;
                   S.state.sending = false; S.state.history = [past("a", "complete"), past("s", "complete")];
                   await tick(); out.after = posts("catalog").length; await end("catalog", { tree: TREE });
                   out.done = words(); out.on = button("Undo").disabled;""")
        self.assertIn("Send to Serato, or its Undo, is running.", r["words"])
        self.assertNotIn("cut off", r["words"])
        self.assertEqual((r["off"], r["stop"], r["reads"], r["undo"]), (True, False, 0, 0))
        self.assertNotIn("is running", r["done"])
        self.assertEqual((r["after"], r["on"]), (1, False))

    def test_a_sync_that_was_cut_off_comes_first(self):
        r = run("""S.state.recovery = S.state.history = [past("z", "recovery_required")]; await check();
                   out.words = words("sy-recovery"); out.off = button("Sync to Serato").disabled;
                   $("#sy-recovery").querySelector("button").click(); await rest(); out.undo = posts("undo");""")
        self.assertIn("A sync was cut off before it finished.", r["words"])
        self.assertEqual((r["off"], r["undo"]), (True, [{"id": "z"}]))


ANALYZE_JS = (ROOT / "static" / "analyze.js").read_text(encoding="utf-8")
ANALYZE_PAGE = r"""
const els = {};
const el = () => ({ value: "", options: [], dataset: {}, on: {}, innerHTML: "",
                    addEventListener(type, f) { this.on[type] = f; }, add() {}, scrollIntoView() {} });
const $ = (s) => els[s] ||= el();
const document = { querySelector: $, querySelectorAll: () => [], addEventListener() {} };
const window = {}, GridPlayer = {}, confirm = () => true, esc = (s) => String(s);
const redraw = (list, html) => { list.innerHTML = html; }, busy = () => {}, isBusy = () => false;   // downloader.js
const batch = { id: "b", name: "Set", status: "done", counts: {}, options: {}, source: { label: "Set" } };
let undo;
const api = async (path) => {
  if (path === "/api/grid/serato/undo") return undo();
  if (path === "/api/grid/batches") return { batches: [batch], busy: false };
  return { status: "done", items: [] };
};
const click = async () => {
  const card = { dataset: { batch: "b" } }, button = { dataset: { act: "undo-serato" } };
  await $("#an-batches").on.click({ target: { closest: (s) => s === "[data-act]" ? button : card } });
  for (let i = 0; i < 12; i++) await new Promise((r) => setImmediate(r));
  return /role="status">([^<]*)</.exec($("#an-batches").innerHTML)[1];
};
"""


def undo_said(answer):
    """What the Analyze & Prep card says after its Serato Undo, for this answer (JavaScript) from the server."""
    code = "\n".join([ANALYZE_PAGE, ANALYZE_JS, f"undo = () => {answer}; click().then((t) => console.log(t));"])
    done = subprocess.run([NODE, "-"], input=code, capture_output=True, text=True, timeout=30)
    if done.returncode:
        raise AssertionError(done.stderr[-1500:])
    return done.stdout.strip()


class AnalyzeUndo(unittest.TestCase):
    def test_it_names_the_analysis_send_that_was_undone(self):
        said = undo_said('({ undone: "analysis of 3 tracks", kind: "analysis" })')
        self.assertEqual(said, "Undone: the analysis of 3 tracks. The Serato tags of the files in that send are back "
                               "to how they were before it.")

    def test_a_crate_that_was_undone_instead_is_named(self):
        said = undo_said('({ undone: "Cloud9 Music › Set" })')
        self.assertEqual(said, "Undone: the crate “Cloud9 Music › Set”, not this analysis. "
                               "To undo this analysis, click Undo again.")

    def test_songs_that_were_left_are_said_in_the_servers_words(self):
        said = undo_said('{ throw new Error("Undo restored 1 of 2 files. These songs changed."); }')
        self.assertEqual(said, "Undo restored 1 of 2 files. These songs changed.")


if __name__ == "__main__":
    unittest.main()
