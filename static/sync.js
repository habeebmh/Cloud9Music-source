// Sync tab: pick playlists, check what a sync would change, then sync, save a file or undo (synctab.py).
// Names from a library only ever become text nodes, never markup.
window.C9Sync = (() => {
  const P = { st: null, source: "rekordbox", file: null, target: "serato", trees: {}, failed: {}, reading: null,
              asked: null, want: null, review: null, outcome: null, wait: null, stopping: false, seen: new Set(),
              owed: false, watched: false, msg: "", lost: "", seq: 0, applied: 0, timer: 0, drawn: {}, live: null };
  const TARGETS = { rekordbox: ["serato", "m3u"], serato: ["xml", "m3u"], file: ["serato", "xml", "m3u"] };
  const READING = { rekordbox: "Reading your rekordbox library…", serato: "Reading your Serato DJ library…" };
  const NO_SERATO = "Sync needs Serato DJ 4. Open it once, add a song, then quit it and come back.";
  const NO_REKORDBOX = "Cloud9Music can't find your rekordbox library. Open rekordbox once, then come back.";
  const NOTHING = "None of these songs are on this Mac, so there's nothing to sync.";
  const CUT_OFF = "A sync was cut off before it finished. "
    + "Undo puts your Serato library, cues and beat grids back as they were.";
  const SENDING = "Send to Serato, or its Undo, is running. You can sync when it's done.";
  const UNDO_FIRST = "If you want to undo this, do it before you open Serato DJ.";
  const NO_PLACE = "What Serato has no place for", NO_PLACE_XML = "What a rekordbox XML file has no place for";
  const LOST = "Cloud9Music isn't answering. This page tries again every second. "
    + "If it stays like this, quit Cloud9Music and open it again.";
  const ALL = "You picked everything, so the whole library goes, with a crate “All Tracks” that holds every song.";
  const GONE = /isn't there any more/;           // the engine's words for a song or library it can't find
  const num = (n) => Number(n || 0).toLocaleString("en-US");
  const many = (n, one) => `${num(n)} ${one}${n === 1 ? "" : "s"}`;

  const plain = (e) => e instanceof TypeError ? "Cloud9Music didn't answer. Try again." : e.message;

  function h(tag, props, ...kids) {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") e.className = v;
      else if (k === "click") e.onclick = v;
      else e.setAttribute(k, v);
    }
    e.append(...kids.flat(2).filter((x) => x !== null && x !== undefined && x !== false));
    return e;
  }
  const p = (...kids) => h("p", null, ...kids);
  const button = (text, click, main) => h("button", { class: main ? "primary" : null, click }, text);
  const acts = (...kids) => h("div", { class: "sy-acts" }, ...kids);

  // ------------------------------------------------------------ the playlist tree
  const keyOf = (x) => x.source === "file" ? `file:${x.file}` : x.source;    // of a job or a request
  const treeKey = () => P.source === "file" ? P.file && keyOf({ source: "file", file: P.file.file }) : P.source;
  const tree = () => P.trees[treeKey()];
  const fullName = (r) => [...r.path, r.name].join(" › ");

  // `old` is the same source read earlier: what was picked and open in it stays so
  function plant(rows, old) {
    const byId = new Map(rows.map((r) => [r.id, { ...r, kids: [], up: null }])), top = [], order = [];
    for (const r of byId.values()) {
      const up = byId.get(r.parent);
      if (up && up !== r) { r.up = up; up.kids.push(r); } else top.push(r);
    }
    const walk = (rows, level, path) => rows.forEach((r, i) => {
      Object.assign(r, { level, path, place: i + 1, among: rows.length });
      order.push(r);
      walk(r.kids, level + 1, [...path, r.name]);
    });
    walk(top, 1, []);
    const still = (ids, fits) => new Set([...(ids || [])].filter((id) => byId.has(id) && fits(byId.get(id))));
    return { byId, top, order, shown: [], q: old?.q || "", at: old?.at ?? null,
             picked: still(old?.picked, (r) => !r.kids.length), open: still(old?.open, (r) => r.kids.length) };
  }
  const leaves = (r) => r.kids.length ? r.kids.flatMap(leaves) : [r];

  // "true", "false" or "mixed" for every row, from the bottom up
  function marks(t) {
    const m = new Map();
    for (const r of [...t.order].reverse()) {
      const kids = new Set(r.kids.map((k) => m.get(k.id)));
      m.set(r.id, !kids.size ? String(t.picked.has(r.id)) : kids.size === 1 ? [...kids][0] : "mixed");
    }
    return m;
  }

  const whole = (t) => P.source === "rekordbox" && P.target === "serato" && t.order.length > 0
    && t.order.every((r) => r.kids.length || t.picked.has(r.id));
  // What the server gets: a folder picked whole stands for everything in it, and null for the whole library.
  function selected(t) {
    if (whole(t)) return null;
    const m = marks(t), out = [];
    const walk = (r) => {
      if (m.get(r.id) === "true") out.push(r.id);
      else if (m.get(r.id) === "mixed") r.kids.forEach(walk);
    };
    t.top.forEach(walk);
    return out;
  }
  const inOrder = (ids) => JSON.stringify(ids && [...ids].sort());
  const readingWords = () => READING[P.source] || `Reading ${P.file?.name}…`;

  function treeRow(t, r, mark, i) {
    const flat = !!t.q.trim(), opens = !flat && r.kids.length > 0;
    const songs = typeof r.songs === "number" && !(r.folder && !r.songs);
    const row = h("div", {
        class: "sy-item", role: "treeitem", tabindex: r.id === t.at ? 0 : -1, title: fullName(r), "aria-checked": mark,
        "aria-level": flat ? 1 : r.level, "aria-posinset": flat ? i + 1 : r.place,
        "aria-setsize": flat ? t.shown.length : r.among, "aria-expanded": opens ? String(t.open.has(r.id)) : null },
      h("span", { class: opens ? "sy-tri on" : "sy-tri", "aria-hidden": "true" }),
      h("span", { class: "sy-tick", "aria-hidden": "true" }),
      h("span", { class: "sy-label" }, h("span", { class: "sy-name" }, r.name),
        flat && r.path.length ? h("span", { class: "sy-path" }, r.path.join(" › ")) : null),
      songs ? h("span", { class: "sy-n" }, num(r.songs),
        h("span", { class: "sr-only" }, r.songs === 1 ? " song" : " songs")) : null);
    row.style.setProperty("--lv", flat ? 0 : r.level - 1);
    row.rowId = r.id;
    return row;
  }
  function drawTree() {
    const t = tree(), box = $("#sy-tree");
    if (!t) { box.replaceChildren(); return; }
    const q = t.q.trim().toLowerCase(), m = marks(t), top = box.scrollTop;
    const held = box.contains(document.activeElement);
    const inOpen = (r) => !r.up || (t.open.has(r.up.id) && inOpen(r.up));
    t.shown = t.order.filter(q ? (r) => fullName(r).toLowerCase().includes(q) : inOpen);
    if (!t.shown.some((r) => r.id === t.at)) t.at = t.shown[0]?.id ?? null;
    box.replaceChildren(...t.shown.map((r, i) => treeRow(t, r, m.get(r.id), i)));
    box.scrollTop = top;
    if (held) rowAt(t.at)?.focus({ preventScroll: true });
  }
  const rowAt = (id) => [...$("#sy-tree").children].find((x) => x.rowId === id);
  function moveTo(id) {
    const t = tree(), old = rowAt(t.at), now = rowAt(id);
    if (!now) return;
    if (old) old.tabIndex = -1;
    t.at = id; now.tabIndex = 0; now.focus();
  }
  function repick() {                               // the ticks change in place, so the row keeps the focus
    const m = marks(tree());
    for (const row of $("#sy-tree").children) row.setAttribute("aria-checked", m.get(row.rowId));
    P.msg = ""; paint();
  }
  function pick(r) {
    const t = tree(), on = marks(t).get(r.id) !== "true";
    leaves(r).forEach((l) => on ? t.picked.add(l.id) : t.picked.delete(l.id));
    repick();
  }
  function unfold(r, on) {
    const t = tree();
    if (on) t.open.add(r.id); else t.open.delete(r.id);
    drawTree();
    moveTo(r.id);
  }
  $("#sy-tree").onclick = (e) => {
    const row = e.target.closest(".sy-item");
    if (!row) return;
    const r = tree().byId.get(row.rowId);
    moveTo(r.id);
    if (e.target.closest(".sy-tri") && row.getAttribute("aria-expanded")) unfold(r, !tree().open.has(r.id));
    else pick(r);
  };
  $("#sy-tree").addEventListener("keydown", (e) => {
    const t = tree();
    if (!t?.shown.length || e.metaKey || e.ctrlKey || e.altKey) return;
    const last = t.shown.length - 1, i = t.shown.findIndex((r) => r.id === t.at), r = t.shown[i], flat = !!t.q.trim();
    const opens = !flat && r.kids.length > 0, isOpen = opens && t.open.has(r.id);
    const to = (n) => () => moveTo(t.shown[Math.max(0, Math.min(last, n))].id);
    const act = {
      ArrowDown: to(i + 1), ArrowUp: to(i - 1), Home: to(0), End: to(last), " ": () => pick(r),
      Enter: () => opens ? unfold(r, !isOpen) : pick(r),
      ArrowRight: () => isOpen ? moveTo(r.kids[0].id) : opens && unfold(r, true),
      ArrowLeft: () => isOpen ? unfold(r, false) : !flat && r.up && moveTo(r.up.id),
    }[e.key];
    if (!act) return;
    e.preventDefault(); act();
  });
  $("#sy-q").addEventListener("input", () => {
    const t = tree();
    if (!t) return;
    t.q = $("#sy-q").value;
    drawTree(); paint();
  });
  $("#sy-all").onclick = () => {
    const t = tree();
    t.order.forEach((r) => { if (!r.kids.length) t.picked.add(r.id); });
    repick();
  };
  $("#sy-none").onclick = () => { tree().picked.clear(); repick(); };
  $("#sy-again").onclick = () => read();

  function pickedWords(t) {
    if (!t) return "";
    if (!t.picked.size) return "Nothing picked yet.";
    const m = marks(t), crates = P.source === "serato";
    const rows = t.order.filter((r) => m.get(r.id) === "true" && (!r.folder || crates));
    const what = many(rows.length, crates ? "crate" : "playlist");
    if (!rows.length || rows.some((r) => typeof r.songs !== "number")) return what;
    const inside = new Set(rows.flatMap((r) => r.kids.map((k) => k.id)));   // a crate's number has its sub-crates in it
    const songs = many(rows.reduce((n, r) => n + (inside.has(r.id) ? 0 : r.songs), 0), "song");
    return `${what}, ${rows.length > 1 ? "up to " : ""}${songs}`;   // a song can be in several
  }

  // ------------------------------------------------------------ jobs
  const visible = () => !$("#tab-sync").hidden && document.visibilityState !== "hidden";
  const running = () => P.st?.job?.status === "running" ? P.st.job : null;
  const busy = () => !!P.wait || !!running() || !!P.st?.sending;
  const busyWith = () => P.wait?.kind || running()?.kind;

  function schedule() {
    clearTimeout(P.timer);
    if (visible()) P.timer = setTimeout(load, 1000);
  }
  // P.wait stands for a job from the click until the state shows it, so its words are there at once.
  async function start(kind, body, message) {
    if (busy()) return;
    const wait = P.wait = { kind, message, old: P.st?.job?.id }, key = P.reading;
    let refused = false;
    P.msg = ""; P.watched = true; P.stopping = false;
    if (kind !== "catalog") { P.asked = { kind, ...body, sync_id: body.id }; P.outcome = null; drawOut(); }
    $("#sy-said").textContent = message;
    paint(); schedule();
    if (kind !== "catalog") {
      $("#sy-stop").focus({ preventScroll: true });
      $("#sy-work").scrollIntoView({ block: "nearest" });
    }
    try { await api(`/api/sync/${kind}`, body); }
    catch (e) {
      if (P.wait === wait) P.wait = null;
      if (kind === "catalog") { P.failed[key] = plain(e); P.reading = null; refused = true; } else P.msg = plain(e);
    }
    await load();
    if (refused && P.st.job?.id !== wait.old) {       // another page's job was in the way: read now, or when it ends
      delete P.failed[key]; paint(); ensureTree();
    }
    if (P.msg && P.outcome?.job.error === P.msg) { P.msg = ""; paint(); }   // an export's job has the same error
  }
  // Another page can start jobs too. This one shows the answer to what it asked, and what became of its review.
  const request = (j) => JSON.stringify(j.sync_id ? [j.kind, j.sync_id]
    : [j.kind, keyOf(j), j.target, inOrder(j.selected), j.tags ?? null, j.destination_mode || "replace"]);
  const isOurs = (j) => j.kind === "catalog" ? keyOf(j) === P.reading
    : (!!P.asked && request(j) === request(P.asked)) || (!!j.sync_id && j.sync_id === P.review?.report.id);

  // A new page takes up the last job, with the choices it was made for.
  function takeUp(j) {
    if (!j || j.kind === "catalog") return;
    P.asked = j;
    if (!j.source) return;
    P.source = j.source; P.target = j.target;
    if (j.file) P.file = { file: j.file, name: j.file.split("/").pop() };
    if (j.tags !== null) $("#sy-tags").checked = j.tags;
    P.want = { key: keyOf(j), ids: j.selected };
  }
  async function load() {
    const n = ++P.seq;
    let st;
    try { st = await api("/api/sync/state"); }
    catch (_) { P.lost = LOST; paint(); schedule(); return; }
    if (n < P.applied) return;
    const first = !P.st;
    P.applied = n; P.st = st;
    if (P.wait && st.job && st.job.id !== P.wait.old) P.wait = null;
    if (!running()) P.stopping = false;
    if (first) takeUp(running()?.kind !== "catalog" && running() || st.last);
    P.owed = false;
    for (const j of [...st.ended, st.job]) {
      if (!j || j.status === "running" || P.seen.has(j.id)) continue;
      P.seen.add(j.id);
      if (!isOurs(j)) continue;
      let result = null;
      if (j.status === "done") {
        try { result = await api(`/api/sync/result?id=${encodeURIComponent(j.id)}`); }
        catch (_) { P.seen.delete(j.id); P.owed = true; continue; }
      }
      settle(j, result);
    }
    P.lost = P.owed ? LOST : "";
    const used = P.review?.report.id;
    if (used && P.st.history.some((e) => e.id === used && e.status !== "running")) { P.review = null; drawOut(); }
    paint();
    if (busy() || P.owed) { P.watched = visible(); schedule(); } else ensureTree();
  }
  function settle(j, result) {
    if (j.kind === "catalog") {
      const key = keyOf(j);
      P.reading = null;
      if (result) {
        P.trees[key] = plant(result.tree, P.trees[key]);
        delete P.failed[key];
        if (P.want?.key === key) { pickAgain(P.trees[key], P.want.ids); P.want = null; }
        if (P.review?.key === key && !P.review.tree) {                       // this page opened before the playlists
          P.review.tree = P.trees[key];
          drawOut();
        }
      } else if (j.status === "error" || key === treeKey()) P.failed[key] = j.error || "Stopped.";
      $("#sy-said").textContent = result ? "Your playlists are here." : "";
      drawTree();
      return;
    }
    if (j.kind === "preview" && result) P.review = { report: result, key: keyOf(j), tree: P.trees[keyOf(j)] };
    else {
      P.outcome = { job: j, result };
      if (result) P.review = null;
    }
    P.msg = "";
    drawOut(); paint();
    $("#sy-said").textContent = "";
    if (P.watched && visible()) {
      const title = $("#sy-out").querySelector("h2");
      title?.focus({ preventScroll: true });
      title?.closest("section").scrollIntoView({ block: "start" });
    }
  }
  function pickAgain(t, ids) {
    const rows = ids ? ids.map((id) => t.byId.get(id)).filter(Boolean) : t.top;
    rows.flatMap(leaves).forEach((r) => t.picked.add(r.id));
  }

  const ofSource = () => P.source === "file" ? { source: "file", file: P.file.file } : { source: P.source };
  const canRead = () => P.source === "file" ? !!P.file : !!P.st?.[P.source === "serato" ? "serato4" : "rekordbox"];
  function read() {
    const key = treeKey();
    if (busy() || !key) return;
    P.reading = key;
    delete P.failed[key];
    start("catalog", ofSource(), readingWords());
  }
  function ensureTree() {
    if (P.st && !busy() && canRead() && !tree() && !P.failed[treeKey()]) read();
  }

  const picks = () => ({ ...ofSource(), target: P.target, selected: selected(tree()) });
  const canAsk = () => !busy() && !!tree()?.picked.size && !(P.target === "serato" && !P.st?.serato4);
  function check(newCrates) {
    if (!canAsk() || P.target === "m3u") return;
    const body = { ...picks(), tags: $("#sy-tags").checked };
    if (newCrates) body.destination_mode = "new";
    start("preview", body, "Reading your libraries…");
  }
  $("#sy-go").onclick = () => check();
  $("#sy-save").onclick = () => { if (canAsk()) start("export", picks(), "Making the playlist files…"); };
  function undo(id) {
    if (busy() || !confirm("Undo this sync?\n\nThis puts back your Serato library, and the cues and beat grids in your "
                           + "music files. Quit rekordbox and Serato DJ first.")) return;
    return start("undo", { id }, "Undoing the sync…");
  }
  async function stop() {
    const job = running();
    if (!job || P.stopping || job.stopping) return;
    P.stopping = true; paint();
    try { await api("/api/sync/stop", { id: job.id }); } catch (e) { P.msg = plain(e); }
    P.stopping = false;                             // from here the state says it
    await load();
  }
  $("#sy-stop").onclick = stop;

  // ------------------------------------------------------------ choices
  const radios = (name) => [...document.querySelectorAll(`input[name=${name}]`)];
  function showSource() {
    P.msg = "";
    $("#sy-q").value = tree()?.q || "";
    drawTree(); paint();
  }
  radios("sy-from").forEach((r) => r.addEventListener("change", () => {
    P.source = r.value;
    if (!TARGETS[P.source].includes(P.target)) P.target = TARGETS[P.source][0];
    showSource();
    if (P.reading && P.reading !== treeKey() && running() && isOurs(running())) stop(); else ensureTree();
  }));
  radios("sy-to").forEach((r) => r.addEventListener("change", () => { P.target = r.value; P.msg = ""; paint(); }));
  $("#sy-tags").addEventListener("change", () => paint());
  $("#sy-file").onclick = async () => {
    try {
      const r = await api("/api/sync/choose-file", {});
      if (r.cancelled) return;
      P.file = r;
      delete P.failed[treeKey()];
      showSource(); ensureTree();
    } catch (e) { P.msg = plain(e); paint(); }
  };

  // ------------------------------------------------------------ what a review says
  // Each kind of warning: its heading, then what to do or know. LEFT_OUT ones mean the song isn't sent.
  const LEFT_OUT = {
    cloud_placeholder: ["In the cloud, not on this Mac", "Cloud9Music never downloads them. Download them yourself, "
      + "then check again. Songs already in Serato DJ keep their place there."],
    missing_file: ["Not found on this Mac", "Put the files back or connect their drive, then check again."],
    external_volume: ["On an external drive", "Cloud9Music can't sync these to Serato DJ yet. "
      + "Move them to this Mac, then check again."],
    case_collision: ["Paths that differ only in upper and lower case",
      "Cloud9Music couldn't confirm that both are the same file."],
    playlist_remote: ["In the playlist, but not a file on this Mac"],
    collection_skipped: ["Missing, or a kind of file rekordbox XML can't list"],
    reverse_skipped: ["Missing, or a kind of file rekordbox XML can't list"],
  };
  const NO_GRID = "No beat grid from rekordbox: the one in Serato stays";
  const NOTES = {
    not_writable: ["Cues and beat grids left alone: these files can't be changed",
      "Unlock the files and their folders, then check again. The songs still go in their crates."],
    unsupported_tags: ["Cues and beat grids left alone: Serato can't keep them in these files"],
    tag_read: ["Cues and beat grids left alone: these files couldn't be read"],
    missing_grid: [NO_GRID, "Analyze these songs in rekordbox to send theirs."],
    analysis_path: [NO_GRID],
    grid_read: [NO_GRID],
    playlist_grid: ["Beat grids that couldn't be used"],
    grid_mapping: ["Beat grids that stay as they are"],
    cue_mapping: ["Cues that change a little", "Serato has other kinds of cues than rekordbox."],
    smart_snapshot: ["Intelligent playlists", "They're sent as the songs they hold now."],
    smart_unsupported: ["Intelligent playlists that were skipped",
      "Cloud9Music can't work out which songs they hold, so it left them out."],
    duplicate_source: ["The same file more than once", "Each file is sent once."],
    mp3_timing: ["Cues in MP3 files"],
    ownership_damaged: ["Crates from earlier syncs"],
    cloud_unverified: ["Cloud files that couldn't be matched"],
    cloud_size_changed: ["Cloud files that changed"],
  };
  const FIELD = { gain: "Gain", my_tags: "My Tag", last_played: "Last played", color: "Color", hot_cues: "Hot cues",
                  memory_cues: "Memory cues" };
  const STANDARD = /^(?:In the cloud|Cloud9Music can't find)[^]*?: (\/[^]*)$/;   // the heading says the rest

  function example(code, x) {
    if (LEFT_OUT[code] || code === "not_writable") return x.path || STANDARD.exec(x.message)?.[1] || x.message;
    return x.path && !x.message.includes(x.path) ? `${x.path}: ${x.message}` : x.message;
  }
  function list(label, texts, total = texts.length) {
    const scrolls = texts.length > 8;               // a list that scrolls must take the keyboard
    return h("ul", scrolls ? { tabindex: 0, "aria-label": label } : null, texts.map((t) => h("li", null, t)),
      total > texts.length ? h("li", null, `and ${num(total - texts.length)} more`) : null);
  }
  const fold = (title, ...kids) => h("details", { class: "sy-fold" }, h("summary", null, title), ...kids);
  const group = (w, [title, why]) => [h("h3", null, `${title} (${num(w.count)})`), why ? p(why) : null,
    list(title, w.examples.map((x) => example(w.code, x)), w.count)];
  const total = (groups) => groups.reduce((n, w) => n + w.count, 0);

  function leftOut({ warnings, summary: s }) {
    const groups = warnings.filter((w) => LEFT_OUT[w.code]);
    if (!groups.length) return null;
    const remote = total(groups.filter((w) => w.code === "playlist_remote")), rest = total(groups) - remote;
    const gap = s.source_tracks - s.available_tracks;                 // one song can have two of these reasons
    const songs = remote + (gap > 0 ? Math.min(rest, gap) : rest);
    return fold(`${many(songs, "song")} won't be sent`, groups.flatMap((w) => group(w, LEFT_OUT[w.code])));
  }
  function losses(entries, title) {
    if (!entries?.length) return null;
    return fold(title, entries.flatMap((l) => {
      const what = FIELD[l.field] || l.field;
      return [h("h3", null, `${what} (${many(l.count, "song")})`), p(l.reason), list(what, l.tracks, l.count)];
    }));
  }
  function notes({ warnings }) {
    const apart = ["kept_crate", "library_locked", "stale_preview"];
    const groups = warnings.filter((w) => !LEFT_OUT[w.code] && !apart.includes(w.code));
    if (!groups.length) return null;
    return fold("Other things to know", groups.flatMap((w) => group(w, NOTES[w.code] || ["Also"])));
  }
  function keptCrates({ warnings }) {
    const w = warnings.find((x) => x.code === "kept_crate");
    if (!w) return null;
    return fold(w.count === 1 ? "1 crate stays as it is, because none of its songs are on this Mac"
      : `${num(w.count)} crates stay as they are, because none of their songs are on this Mac`,
      list("Crates that stay", w.examples.map((x) => x.message), w.count));
  }
  // The report has the name each crate gets. A number after it means the plain name was taken.
  function renamed({ playlists, summary: s }, from) {
    const pairs = playlists.map((x) => [from?.byId.get(x.id)?.name, x.name]).filter(([a, b]) => a && a !== b);
    const crate = s.crates_added ? "a new crate" : "the crate";
    return [...pairs.slice(0, 5).map(([name, to]) => p(`“${name}” goes in ${crate}, “${to}”. `
        + `A crate called “${name}” is already there, for example one you edited in Serato DJ, `
        + "and it stays as it is.")),
      pairs.length > 5 ? p(`The same goes for ${many(pairs.length - 5, "more playlist")}.`) : null];
  }
  function sent({ playlists }, title) {
    const rows = playlists.filter((x) => !x.folder || x.tracks);
    if (!rows.length) return null;
    return fold(`${many(rows.length, "playlist")} in this ${title}`, list("Playlists", rows.map((x) => {
      const all = many(x.transferred + x.skipped, "song");
      return `${x.name}: ${x.skipped ? `${num(x.transferred)} of ${all}` : all}`;
    })));
  }
  const stat = (n, one) => h("span", null, h("b", null, num(n)), ` ${one}${n === 1 ? "" : "s"}`);
  const statIn = (what, n) => h("span", null, `${what} in `, h("b", null, num(n)), n === 1 ? " file" : " files");
  function stats(s) {
    const parts = [s.tracks_added && stat(s.tracks_added, "new song"),
      s.tracks_updated && stat(s.tracks_updated, "updated song"), s.crates_added && stat(s.crates_added, "new crate"),
      s.cue_files && statIn("cues", s.cue_files),
      s.grid_updates && statIn("beat grids", s.grid_updates)].filter(Boolean);
    if (parts.length) return h("div", { class: "stats" }, parts);
    return p(s.memberships_changed || s.crates_updated || s.tag_files
      ? "Songs or their order change in crates you already have." : "Nothing has changed since the last sync.");
  }

  function save() {
    const { report } = P.review;
    if (whyNot()) return;
    if (report.target === "xml") start("export", { id: report.id }, "Making the XML file…");
    else {
      start("apply", { id: report.id, tags: report.tags },
        "Checking that nothing changed since the review…");
    }
  }
  function cancel() {
    P.review = null;
    drawOut(); paint();
    $("#sy-go").focus();
  }
  function card(id, title, ...kids) {
    return h("section", { class: "card sy-panel sy-review", "aria-labelledby": id },
      h("h2", { id, tabindex: -1 }, title), ...kids);
  }
  function reviewCard({ report, tree: read }) {
    const s = report.summary, xml = report.target === "xml", folder = report.destination_folder;
    const cues = h("div"), why = h("p", { class: "hint", id: "sy-stops", role: "status" });
    const go = button(xml ? "Save XML file" : "Sync to Serato", save, true);
    go.setAttribute("aria-describedby", "sy-stops");
    P.live = { cues, why, go };
    const locked = report.warnings.find((w) => w.code === "library_locked");
    return card("sy-review-h", xml ? "What goes in the XML file" : "What will change in Serato DJ",
      locked ? h("p", { class: "msg note" }, locked.examples[0].message) : null,
      xml ? h("div", { class: "stats" }, stat(s.playlists, "playlist"), stat(s.available_tracks, "song"))
        : s.available_tracks ? stats(s) : null,
      cues,
      folder && s.available_tracks ? p(xml ? `They go in the folder “${folder}”.`
        : `The crates are inside “${folder}” in Serato DJ.`) : null,
      report.destination_mode === "new" ? p("This makes new crates. The crates you have now stay as they are.") : null,
      xml ? null : renamed(report, read), keptCrates(report), leftOut(report),
      losses(report.not_transferred, xml ? NO_PLACE_XML : NO_PLACE), notes(report), sent(report, xml ? "file" : "sync"),
      acts(why, button("Cancel", cancel), go));
  }
  function whyNot() {
    const { report, key } = P.review, serato = report.target !== "xml";
    if (!report.summary.available_tracks) return NOTHING;
    if (report.stale) {
      return "A library changed while Cloud9Music was checking. Close the DJ apps, then check the changes again.";
    }
    if (serato && P.st?.recovery.length) return "Undo the sync that was cut off first.";
    if (P.owed) return "Cloud9Music still has to say how the last job ended.";
    if (key === treeKey() && report.target === P.target) {
      if (!tree()) return "Your playlists aren't here yet.";
      if (inOrder(selected(tree())) === inOrder(report.selected)
          && (!serato || report.tags === $("#sy-tags").checked)) return "";
    }
    return "You changed what's picked. Check the changes again.";
  }
  // The parts of a review that follow the choices above it. The rest is drawn once, so what's open stays open.
  function paintReview() {
    const { report } = P.review, { cues, why, go } = P.live, n = report.summary.cues_replaced;
    const serato = report.target !== "xml", apps = serato && P.st?.running || [], stops = whyNot();
    const say = stops || (apps.length ? `Quit ${apps.join(" and ")} before you sync.` : "");
    go.disabled = busy() || !!stops;
    if (why.textContent !== say) why.textContent = say;
    if (!serato || !report.summary.available_tracks) return;
    const from = report.source === "rekordbox" ? "rekordbox's" : `the ones from ${report.source}`;
    if (!report.tags) {
      cues.replaceChildren(p("Cues and beat grids won't be sent, so your music files stay as they are."));
    } else if (!n) cues.replaceChildren(p("No cues in Serato are replaced."));
    else {
      cues.replaceChildren(h("p", { class: "sy-cues" }, `Cues in Serato are replaced by ${from} in `,
        h("b", null, num(n)), n === 1 ? " file." : " files."));
    }
  }

  // ------------------------------------------------------------ how a job ended
  const FAILED = { preview: "The check didn't finish", apply: "The sync didn't finish", undo: "Undo didn't finish",
                   export: "The files weren't saved" };
  function outcomeCard({ job, result: r }) {
    const ended = (title, ...kids) => card("sy-end-h", title, ...kids);
    if (job.status === "cancelled") return ended(job.message || "Stopped.");
    if (job.status === "error") {
      const fresh = h("button", { class: "primary sy-fresh", click: () => check(true) }, "Use new crates");
      return ended(FAILED[job.kind], job.can_keep ? leaving(job) : p(job.error),
        job.new_crates ? acts(h("p", { class: "hint" }, "Cloud9Music checks again first. "
          + "The crates you have now stay as they are."), fresh) : null);
    }
    if (job.kind === "export") return exported(ended, job, r);
    if (job.kind === "undo") {
      return ended(r.message || "Undone.", r.kept?.length ? [p("These stayed as they are now. "
        + "You can use Undo again for them later."),
        ...stays("What stayed", r.kept, r.kept_count)] : null);
    }
    const wrote = P.st?.history.some((x) => x.id === job.sync_id && x.status === "complete");
    return ended(r.message || "Synced. Open Serato DJ to see it.", wrote && r.summary ? stats(r.summary) : null,
      losses(r.not_transferred, NO_PLACE),
      wrote ? acts(h("p", { class: "hint" }, UNDO_FIRST), undoButton(job.sync_id)) : null);
  }
  function exported(ended, job, r) {
    const path = r.file || r.folder;
    const show = () => api("/api/open", { path }).catch((e) => { P.msg = plain(e); paint(); });
    const unread = r.warnings?.length
      ? group({ code: "smart_unsupported", count: r.warnings.length, examples: r.warnings }, NOTES.smart_unsupported)
      : null;
    return ended(r.file ? job.message || "Your XML file is ready. Import it in rekordbox."
        : `Saved ${many(r.playlists, "playlist file")} with ${many(r.songs, "song")}`,
      r.skipped ? p(`${many(r.skipped, "song")} left out, because Cloud9Music can't find the files. `
        + "Songs that are only in the cloud are included, and never downloaded.") : null,
      unread, p(path), acts(button("Show in Finder", show)));
  }
  // Each reason once, with the songs it is about under it.
  function stays(label, kept, count) {
    const reasons = new Map();
    for (const { kind, path, message } of kept) {
      const why = message.replace(`: ${path}`, "");
      if (!reasons.has(why)) reasons.set(why, []);
      if (kind === "song") {
        const cut = path.lastIndexOf("/");
        reasons.get(why).push([path.slice(cut + 1), h("span", { class: "sy-in" }, ` ${path.slice(0, cut)}`)]);
      }
    }
    return [...[...reasons].flatMap(([why, songs]) => [p(why), songs.length ? list(label, songs) : null]),
      count > kept.length ? p(`and ${num(count - kept.length)} more`) : null];
  }
  function leaving({ sync_id: id, error, kept, kept_count: count }) {
    const gone = GONE.test(error) || kept.some((k) => GONE.test(k.message)) || count > kept.length;
    const first = kept[0]?.message, rest = first && error.startsWith(first) ? error.slice(first.length).trim() : error;
    return [rest ? p(rest) : null,
      ...(kept.length ? [p("These would stay as they are now:"), ...stays("What would stay", kept, count)] : []),
      gone ? p(h("b", null, "If a file is on a drive, connect the drive first, then use Undo again."),
        " That puts it back too.") : null,
      acts(undoButton(id, "Undo again"), button("Keep my newer changes and finish",
        () => start("undo", { id, keep_changes: true }, "Undoing the sync…")))];
  }
  function drawOut() {
    P.live = null;
    const out = $("#sy-out"), held = out.contains(document.activeElement);
    out.replaceChildren(...[P.outcome && outcomeCard(P.outcome), P.review && reviewCard(P.review)].filter(Boolean));
    if (held) (out.querySelector("h2") || sourceRadio()).focus({ preventScroll: true });
  }

  // ------------------------------------------------------------ earlier syncs
  function when(ts) {
    const d = new Date(ts * 1000), now = new Date(), midnight = (x) => new Date(x).setHours(0, 0, 0, 0);
    const days = Math.round((midnight(now) - midnight(d)) / 864e5);
    const year = d.getFullYear() === now.getFullYear() ? undefined : "numeric";
    const day = ["Today", "Yesterday"][days] || d.toLocaleDateString([], { day: "numeric", month: "short", year });
    return `${day} ${d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`;
  }
  const undoButton = (id, label = "Undo", name) =>
    h("button", { class: "sy-undo", "aria-label": name, click: () => undo(id) }, label);
  const CAN_UNDO = ["applying", "recovery_required", "complete", "partly_restored"];
  function pastRow(e, note) {
    const to = e.status === "exported" ? "rekordbox XML file" : "Serato DJ", date = when(e.date);
    return h("div", { class: "sy-row" }, h("time", null, date),
      h("div", null, e.source ? `${e.source} → ${to}, ${many(e.playlists, "playlist")}` : "A sync",
        note ? h("small", null, note) : null),
      CAN_UNDO.includes(e.status) ? undoButton(e.id, "Undo", `Undo the sync of ${date}`) : null);
  }
  const pastNote = (e) => ({ restored: "Undone", running: "Working on it now", damaged: e.error,
    exported: e.export_name,
    partly_restored: `Partly undone. Not put back yet: ${e.left || "some songs"}.`,
    applying: "Cut off before it finished", recovery_required: "Cut off before it finished" })[e.status];

  // ------------------------------------------------------------ everything that follows from the state
  function drawIf(name, data, draw) {               // only when it changed, so a button keeps the focus
    const now = JSON.stringify(data);
    if (P.drawn[name] !== now) { P.drawn[name] = now; draw(); }
  }
  function emptyWords(t) {
    const q = t?.q.trim();
    if (t) return t.shown.length ? "" : q ? `Nothing matches “${q}”.` : "There are no playlists here.";
    if (!P.st) return "";
    const job = running(), reads = P.reading || (job?.kind === "catalog" && keyOf(job));
    if (canRead() && reads === treeKey()) return readingWords();
    if (canRead()) return P.failed[treeKey()] || "Your playlists show up here.";
    return { rekordbox: NO_REKORDBOX, serato: NO_SERATO, file: "Choose a playlist file first." }[P.source];
  }
  function paintChoices(t) {
    radios("sy-from").forEach((r) => { r.checked = r.value === P.source; });
    radios("sy-to").forEach((r) => {
      r.checked = r.value === P.target;
      r.closest("label").hidden = !TARGETS[P.source].includes(r.value);
    });
    $("#sy-file-box").hidden = P.source !== "file";
    $("#sy-file-name").textContent = P.file ? P.file.name : "M3U, M3U8 or XML.";
    $("#sy-tags-l").hidden = P.target !== "serato";

    const empty = emptyWords(t), again = !t && !!P.failed[treeKey()];
    $("#sy-tree").hidden = !t || !!empty;
    $("#sy-empty").hidden = !empty;
    drawIf("empty", [empty, again], () => {
      $("#sy-empty").replaceChildren(h("span", null, empty), ...(again ? [button("Try again", read)] : []));
    });
    $("#sy-q").disabled = !t;
    $("#sy-picked").textContent = pickedWords(t);
    $("#sy-all").disabled = !t?.order.length;
    $("#sy-none").disabled = !t?.picked.size;
    $("#sy-again").disabled = busy() || !t;

    const files = P.target === "m3u";
    $("#sy-go").hidden = files;
    $("#sy-save").hidden = !files;
    $("#sy-go").disabled = $("#sy-save").disabled = !canAsk();
    $("#sy-why").textContent = P.st && P.target === "serato" && !P.st.serato4 ? NO_SERATO
      : t && !t.picked.size ? "Pick at least one playlist."
      : files ? "Each playlist becomes one file. No library changes." : t && whole(t) ? ALL : "";
  }
  const sourceRadio = () => radios("sy-from").find((r) => r.checked);
  const canFocus = (e) => e?.isConnected && !e.disabled && !e.closest("[hidden]");
  // `at` had the focus. When a job turned it off or took it away, Stop gets the focus, and `at` has it back later.
  function keepFocus(at) {
    if (canFocus(at)) return;
    const stop = $("#sy-stop"), next = [stop, P.back, sourceRadio()].find(canFocus);
    if (at !== stop) P.back = at;
    next?.focus({ preventScroll: true });
  }
  function paint() {
    const at = document.activeElement, ours = $("#tab-sync").contains(at);
    const is = busy(), job = running(), cut = P.st?.recovery || [], past = P.st?.history || [];
    paintChoices(tree());
    $("#sy-msg").textContent = P.msg || P.lost;

    const stopping = P.stopping || !!job?.stopping;
    $("#sy-work").hidden = !is;
    $("#sy-doing").textContent = !is ? "" : stopping ? "Stopping…" : job?.message || P.wait?.message
      || (P.st?.sending ? SENDING : "Working…");
    $("#sy-stop").hidden = !job && !P.wait;
    $("#sy-stop").setAttribute("aria-disabled", stopping || !job);
    $("#sy-out").hidden = is && busyWith() !== "catalog";
    if (P.review) paintReview();

    $("#sy-recovery").hidden = !cut.length;
    drawIf("cut", cut, () => $("#sy-recovery").replaceChildren(h("h2", null, "A sync needs to be undone"), p(CUT_OFF),
      ...cut.map((e) => pastRow(e, e.error))));
    $("#sy-past").hidden = !past.length;
    drawIf("past", past, () => $("#sy-list").replaceChildren(...past.map((e) => pastRow(e, pastNote(e)))));
    document.querySelectorAll(".sy-undo").forEach((b) => { b.disabled = is; });
    document.querySelectorAll(".sy-fresh").forEach((b) => { b.disabled = !canAsk() || P.target === "m3u"; });
    if (ours) keepFocus(at);
  }

  const arrive = () => { if (visible()) load(); else { clearTimeout(P.timer); P.watched = false; } };
  document.addEventListener("c9:tab", arrive);
  document.addEventListener("visibilitychange", arrive);
  window.addEventListener("focus", () => { if (visible()) load(); });       // back from quitting a DJ app
  return { load, check: () => check(), undo };
})();
