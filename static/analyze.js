// Analyze & Prep tab: re-analyze a download folder or a rekordbox playlist / playlist folder (BPM / beat grid, bar 1,
// key, phrases, vocals, energy) with automatic hot cues A-H, then send it all to rekordbox, export it as XML, or write
// BPM and key into the files.
(() => {
  const A = { src: null, open: new Set(), full: {}, note: {}, pollT: null, loaded: false, pickedFolder: null };
  const BLURB = {
    normal: "One steady BPM and a constant beat grid, with the BPM to two decimals. For any music: live drummers, " +
            "older records, anything not made on a grid.",
    electronic: "One steady BPM and a constant beat grid, locked to the whole (or half) number the track was made at, " +
                "with the grid on the kicks. The BPM never changes while the track plays; if part of an edit is at " +
                "another tempo, the grid follows its main tempo and the track gets a note.",
  };
  const STATUS = { queued: "Waiting", analyzing: "Analyzing…", done: "", error: "Failed", missing: "Not found",
                   cancelled: "Cancelled" };
  const fmtT = (s) => { s = Math.max(0, s || 0); return `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`; };
  const bpmTxt = (b) => (b == null ? "–" : Number(b).toFixed(2).replace(/\.00$/, ""));

  // ------------------------------------------------------------ options
  function options() {
    const [lo, hi] = $("#an-range").value.split("-").map(Number);
    return { bpm_grid: $("#an-bpm").checked, mode: $("#an-mode").value, high_precision: $("#an-hp").checked,
             min_bpm: lo, max_bpm: hi, first_beat_cue: $("#an-cue").checked, key: $("#an-key").checked,
             energy: $("#an-energy").checked, write_tags: $("#an-tags").checked,
             phrase: $("#an-phrase").checked, vocal: $("#an-vocal").checked, hot_cues: $("#an-cues").checked };
  }
  function showOptions(o) {
    $("#an-bpm").checked = o.bpm_grid; $("#an-mode").value = o.mode; $("#an-hp").checked = o.high_precision;
    $("#an-cue").checked = o.first_beat_cue; $("#an-key").checked = o.key; $("#an-energy").checked = o.energy;
    $("#an-phrase").checked = o.phrase !== false; $("#an-vocal").checked = o.vocal !== false;
    $("#an-tags").checked = !!o.write_tags; $("#an-cues").checked = o.hot_cues !== false;
    const want = `${o.min_bpm}-${o.max_bpm}`;
    if (![...$("#an-range").options].some((x) => x.value === want)) $("#an-range").add(new Option(`${o.min_bpm}–${o.max_bpm}`, want));
    $("#an-range").value = want;
    syncOptions();
  }
  function syncOptions() {
    $("#an-grid-opts").disabled = !$("#an-bpm").checked;
    $("#an-phrase").disabled = !$("#an-bpm").checked;            // phrases are counted in bars of the grid
    $("#an-phrase-l").title = $("#an-bpm").checked ? "" : "Phrases need the beat grid";
    $("#an-cues").disabled = !$("#an-bpm").checked;               // cues sit on the grid's bars
    $("#an-mode-blurb").textContent = BLURB[$("#an-mode").value];
    const none = !$("#an-bpm").checked && !$("#an-key").checked && !$("#an-energy").checked && !$("#an-vocal").checked;
    const pl = srcKind() === "playlist" && A.src ? A.src.playlists.find((x) => x.id === $("#an-playlist").value) : null;
    const cr = srcKind() === "serato" && A.src ? (A.src.serato || []).find((x) => x.id === $("#an-crate").value) : null;
    const offline = (pl && pl.on_disk === 0) || (cr && cr.on_disk === 0);
    $("#an-go").disabled = none || offline || !currentSource();
    $("#an-msg").textContent = none ? "Pick at least one thing to analyze."
      : offline ? "None of these files are on this Mac or a connected drive. Connect the drive, then try again." : "";
  }
  ["#an-bpm", "#an-mode", "#an-key", "#an-energy", "#an-vocal"].forEach((s) => $(s).addEventListener("change", syncOptions));

  // ------------------------------------------------------------ sources
  const srcKind = () => document.querySelector("input[name=an-src]:checked").value;
  function currentSource() {
    if (srcKind() === "folder") {
      const v = $("#an-folder").value;
      return v ? { kind: "folder", path: v } : null;
    }
    if (srcKind() === "serato") {
      const v = $("#an-crate").value;
      return v ? { kind: "serato", id: v } : null;
    }
    const v = $("#an-playlist").value;
    return v ? { kind: "playlist", id: v } : null;
  }
  function renderCrates() {
    const sel = $("#an-crate"), keep = sel.value, cs = A.src.serato || [];
    sel.innerHTML = cs.length ? "" : `<option value="">No Serato crates found</option>`;
    cs.forEach((c) => sel.add(new Option(`${c.name} · ${c.tracks.toLocaleString()} track${c.tracks === 1 ? "" : "s"}${
      c.library !== "this Mac" ? ` (on ${c.library})` : ""}`, c.id)));
    if (keep && cs.some((c) => c.id === keep)) sel.value = keep;
  }
  function renderFolders() {
    const sel = $("#an-folder"), keep = A.pickedFolder || sel.value;
    sel.innerHTML = A.src.folders.length ? "" : `<option value="">No download folders with tracks yet</option>`;
    A.src.folders.forEach((f) => sel.add(new Option(`${f.name} · ${f.tracks.toLocaleString()} track${f.tracks === 1 ? "" : "s"}`, f.path)));
    if (keep && A.src.folders.some((f) => f.path === keep)) sel.value = keep;
    A.pickedFolder = null;
  }
  const plPath = (p) => [...p.path, p.name].join(" › ");
  function plLabel(p, flat) {
    const n = `${p.tracks.toLocaleString()} track${p.tracks === 1 ? "" : "s"}`;
    const off = p.on_disk < p.tracks ? ` (${p.on_disk.toLocaleString()} on this Mac)` : "";
    const name = flat ? plPath(p) : "   ".repeat(p.depth) + p.name;
    if (p.kind === "folder") return `▸ ${name} · ${n} in ${p.lists} playlist${p.lists === 1 ? "" : "s"}${off}`;
    if (p.kind === "smart") return `✦ ${name} (intelligent) · ${n}${off}`;
    return `${flat ? "" : "  "}${name} · ${n}${off}`;
  }
  function renderPlaylists() {
    if (!A.src) return;
    const q = $("#an-pl-q").value.trim().toLowerCase(), sel = $("#an-playlist"), keep = sel.value;
    const pls = (A.src.playlists || []).filter((p) => !q || plPath(p).toLowerCase().includes(q));
    sel.innerHTML = "";
    if (!A.src.playlists.length) sel.add(new Option("No rekordbox playlists found", ""));
    else if (!pls.length) sel.add(new Option("Nothing matches", ""));
    pls.forEach((p) => sel.add(new Option(plLabel(p, !!q), p.id)));
    if (keep && pls.some((p) => p.id === keep)) sel.value = keep;
  }
  function renderSourceInfo() {
    const box = $("#an-src-info");
    if (!A.src) { box.textContent = "Loading…"; $("#an-go").disabled = true; return; }
    if (srcKind() === "folder") {
      const f = A.src.folders.find((x) => x.path === $("#an-folder").value);
      box.innerHTML = f ? `${f.tracks.toLocaleString()} track${f.tracks === 1 ? "" : "s"} in <b>${esc(f.name)}</b>` : "";
    } else if (srcKind() === "serato") {
      const c = (A.src.serato || []).find((x) => x.id === $("#an-crate").value);
      let h = (A.src.serato || []).length ? `${A.src.serato.length} Serato crate${A.src.serato.length === 1 ? "" : "s"} found.`
        : "No Serato crates yet. Make a crate in Serato DJ, then come back.";
      if (c && c.on_disk < c.tracks) h += `<br><span class="warn">${(c.tracks - c.on_disk).toLocaleString()} of these ${c.tracks.toLocaleString()} files aren't on this Mac or a connected drive; those are skipped.</span>`;
      box.innerHTML = h;
    } else {
      const lib = A.src.library || {}, all = A.src.playlists, p = all.find((x) => x.id === $("#an-playlist").value);
      const count = (k) => all.filter((x) => x.kind === k).length;
      const parts = [[count("playlist"), "playlist"], [count("smart"), "intelligent playlist"], [count("folder"), "folder"]]
        .filter(([n]) => n).map(([n, w]) => `${n} ${w}${n === 1 ? "" : "s"}`);
      let h = lib.loaded
        ? `${lib.live ? "rekordbox library" : `rekordbox export ${esc(lib.name || "")}`}: ${parts.join(", ") || "no playlists"}.`
        : "The rekordbox library wasn't found.";
      if (lib.note) h += `<br><span class="warn">${esc(lib.note)}</span>`;
      if (lib.error) h += `<br><span class="warn">${esc(lib.error)}</span>`;
      if (p) {
        if (p.path.length) h += `<br>In ${esc(p.path.join(" › "))}`;
        if (p.kind === "folder") h += `<br>Every track from the ${p.lists} playlist${p.lists === 1 ? "" : "s"} in this folder and its subfolders, each track once.`;
        if (p.kind === "smart") h += `<br>Intelligent playlist: the tracks its rules pick from your library right now.`;
        if (p.note) h += `<br><span class="warn">${esc(p.note)}</span>`;
        if (p.on_disk < p.tracks) h += `<br><span class="warn">${(p.tracks - p.on_disk).toLocaleString()} of these ${p.tracks.toLocaleString()} files aren't on this Mac or a connected drive; those are skipped.</span>`;
      }
      box.innerHTML = h;
    }
    syncOptions();
  }
  function showSourceKind() {
    $("#an-folder-box").hidden = srcKind() !== "folder";
    $("#an-pl-box").hidden = srcKind() !== "playlist";
    $("#an-se-box").hidden = srcKind() !== "serato";
    renderSourceInfo();
  }
  document.querySelectorAll("input[name=an-src]").forEach((r) => r.addEventListener("change", showSourceKind));
  $("#an-folder").addEventListener("change", renderSourceInfo);
  $("#an-playlist").addEventListener("change", renderSourceInfo);
  $("#an-crate").addEventListener("change", renderSourceInfo);
  $("#an-pl-q").addEventListener("input", () => { renderPlaylists(); renderSourceInfo(); });

  async function loadSources(first) {
    try {
      A.src = await api("/api/grid/sources");
    } catch (e) { $("#an-msg").textContent = e.message; return; }
    const rs = $("#an-range");
    if (!rs.options.length) A.src.bpm_ranges.forEach((r) => rs.add(new Option(r.replace("-", "–"), r)));
    if (first) showOptions(A.src.options);
    GridPlayer.palette = A.src.cue_palette;
    renderFolders(); renderPlaylists(); renderCrates(); showSourceKind();
  }
  async function pickFolder(path) {                 // path: one from Open Recent, already picked before
    let r;
    try { r = await api("/api/grid/choose-folder", path ? { path } : {}); } catch (e) { $("#an-msg").textContent = e.message; return; }
    if (r.cancelled) return;
    const src = $("input[name=an-src][value=folder]");
    if (!src.checked) src.click();
    A.pickedFolder = r.folder.path;
    await loadSources(false);
  }
  $("#an-pick").onclick = () => pickFolder();
  async function openSongs(paths) {                 // from Finder, the Dock or the welcome: analyzed right away
    await (A.loaded ||= loadSources(true));          // your saved options first
    try {
      const b = await api("/api/grid/start", { source: { kind: "files", paths }, options: options() });
      A.open.add(b.id);
      await loadBatches();
      $("#an-batches").scrollIntoView({ block: "start" });
    } catch (e) { $("#an-msg").textContent = e.message; }
  }
  window.C9Analyze = { pickFolder, openSongs, get source() { return A.src; }, load: () => loadSources(false) };
  $("#an-build").onclick = async () => {
    const say = (t) => { $("#an-build-msg").textContent = t; };
    say("");
    try {
      const r = await api("/api/grid/choose-folder", {});
      if (r.cancelled) return;
      const { path, name, tracks: n } = r.folder;
      if (!n) return say(`There are no songs in “${name}”. Pick another folder.`);
      if (n > 500 && !confirm(`Build a set from all ${n.toLocaleString()} songs in “${name}”?\n\nEvery song goes in the set, and songs Cloud9Music hasn't analyzed yet are analyzed first. With this many, that can take a long time.`)) return;
      window.C9Sets.fromFolder(path);
    } catch (e) { say(e.message); }
  };
  $("#an-open-exports").onclick = () => api("/api/grid/open-exports", {});

  $("#an-go").onclick = async () => {
    const source = currentSource();
    if (!source) return;
    $("#an-go").disabled = true; $("#an-msg").textContent = "";
    try {
      const b = await api("/api/grid/start", { source, options: options(), force: $("#an-force").checked });
      A.open.add(b.id);
      await loadBatches();
    } catch (e) { $("#an-msg").textContent = e.message; }
    syncOptions();
  };

  // ------------------------------------------------------------ batches
  function strip(t) {
    const secs = t.sections || [], dur = t.duration || (secs.length ? secs[secs.length - 1].end : 0);
    if (!secs.length || !dur) return "";
    const tempos = [...new Set(secs.map((s) => s.bpm))];
    return `<div class="gstrip">${secs.map((s, i) => {
      const from = i === 0 ? 0 : s.start, to = i + 1 < secs.length ? secs[i + 1].start : dur;
      const tip = `${bpmTxt(s.bpm)} BPM from ${fmtT(from)}` + (s.reason ? ` · changes here: ${s.reason}` : "")
        + (s.fit_ms == null ? "" : ` · grid fits within ${s.fit_ms} ms`);
      return `<i class="s${tempos.indexOf(s.bpm) % 4}" style="flex:${Math.max(0.5, to - from)}" title="${esc(tip)}">${bpmTxt(s.bpm)}</i>`;
    }).join("")}</div>`;
  }
  function phraseStrip(t) {
    const ps = t.phrases, dur = t.duration || ps[ps.length - 1].end;
    const lead = ps[0].start > 0.5 ? `<i style="flex:${ps[0].start};background:transparent"></i>` : "";
    return `<div class="pstrip">${lead}${ps.map((p) => {
      const tip = `${p.kind} at ${fmtT(p.start)} · ${p.bars} bars`;
      return `<i class="${esc(p.kind)}" style="flex:${Math.max(0.5, p.end - p.start)}" title="${esc(tip)}">${esc(p.kind)}</i>`;
    }).join("")}</div>`;
  }
  function vocalLine(t) {
    if (!t.vocals) return "";
    const dur = t.duration || 1;
    return `<div class="vline" title="Vocals (pink)">${t.vocals.map((v) =>
      `<i style="left:${(v.start / dur) * 100}%;width:${((v.end - v.start) / dur) * 100}%" title="Vocal ${fmtT(v.start)}–${fmtT(v.end)}"></i>`).join("")}</div>`;
  }
  function cueLine(t) {
    if (!t.cues || !t.cues.length || !t.duration) return "";
    return `<div class="cline" title="Hot cues${t.cues_edited ? " (edited by you)" : ""}">${t.cues.map((c) =>
      `<i class="${c.end != null ? "loop" : ""}" style="left:${(c.start / t.duration) * 100}%;--cue:${esc(c.rgb)}" title="${esc(c.pad)}${c.name ? " · " + esc(c.name) : ""} · ${fmtT(c.start)}${c.end != null ? ` · loop to ${fmtT(c.end)}` : ""}">${esc(c.pad)}</i>`).join("")}</div>`;
  }
  function meta(t) {
    const bits = [];
    if (t.edited) bits.push(`<span class="an-edited">grid edited</span>${t.restructuring ? " redoing phrases…" : ""}`);
    if (t.phrases_edited) bits.push(`<span class="an-edited">phrases edited</span>`);
    if (t.cues_edited) bits.push(`<span class="an-edited">cues edited</span>`);
    if (t.sections && t.sections.length && t.sections[0].fit_ms != null) bits.push(`grid within ${t.sections[0].fit_ms} ms`);
    if (t.vocals) bits.push(t.has_vocals ? `vocals in ${Math.round((t.vocal_share || 0) * 100)}% of it` : "mostly instrumental");
    return bits.length ? `<div class="gmeta">${bits.join(" · ")}</div>` : "";
  }
  function bpmCell(t) {
    if (t.bpm == null) return "–";
    return t.variable ? `${bpmTxt(t.bpm)} <span class="ta">(${bpmTxt(t.bpm_min)}–${bpmTxt(t.bpm_max)})</span>` : bpmTxt(t.bpm);
  }
  function rowHTML(t) {
    const notes = (t.grid_notes || []).map((n) => `<div class="gnote">${esc(n)}</div>`).join("");
    const st = t.status === "done" ? (t.cached ? "Done before" : "Done") : STATUS[t.status] || t.status;
    const play = t.status === "done" ? `<button class="an-play" data-act="play" data-i="${t.i}" title="Play and see the grid" aria-label="Play ${esc(t.title)}">▶</button>` : "";
    return `<tr data-k="${t.i}">
      <td class="num ta">${play || t.i + 1}</td>
      <td><div>${esc(t.title)}</div><div class="ta">${esc(t.artist || "")}</div></td>
      <td class="num">${bpmCell(t)}</td>
      <td class="grid">${t.phrases && t.phrases.length ? phraseStrip(t) : strip(t)}${vocalLine(t)}${cueLine(t)}${meta(t)}${notes}</td>
      <td class="nw">${t.camelot ? `<span class="cam">${esc(t.camelot)}</span> <span class="ta">${esc(t.key || "")}</span>` : esc(t.key || "–")}</td>
      <td class="num">${t.energy != null ? Number(t.energy).toFixed(1) : "–"}</td>
      <td class="an-st ${t.status}" title="${esc(t.error || "")}">${esc(t.status === "error" ? t.error : st)}</td>
    </tr>`;
  }
  function batchHTML(b) {
    const c = b.counts || {}, done = c.done || 0, failed = (c.error || 0), missing = c.missing || 0;
    const finished = done + failed + missing + (c.cancelled || 0), running = b.status === "running" || b.status === "writing tags";
    const o = b.options, chips = [];
    if (o.bpm_grid) chips.push(o.mode === "electronic" ? "Electronic: whole-number BPM" : "Normal: BPM to 2 decimals",
                               `${o.min_bpm}–${o.max_bpm} BPM`, o.high_precision ? "High precision" : "Standard precision");
    if (o.bpm_grid && o.first_beat_cue) chips.push("Cue on bar 1");
    if (o.key) chips.push("Key"); if (o.bpm_grid && o.phrase) chips.push("Phrase"); if (o.vocal) chips.push("Vocal");
    if (o.energy) chips.push("Energy"); if (o.bpm_grid && o.hot_cues !== false) chips.push("Hot cues");
    if (o.write_tags) chips.push("Tags when done");
    const full = A.full[b.id], open = A.open.has(b.id);
    let rows = "";
    if (open && full) {
      const shown = full.items.filter((t) => t.status !== "missing");
      const miss = full.items.filter((t) => t.status === "missing");
      rows = (shown.length ? `<table class="tl an-t"><thead><tr><th>#</th><th>Track</th><th>BPM</th><th>Beat grid · phrases · vocals · cues</th><th>Key</th><th>Energy</th><th></th></tr></thead>
        <tbody>${shown.map(rowHTML).join("")}</tbody></table>` : "")
        + (miss.length ? `<details class="an-missing"><summary>${miss.length} track${miss.length === 1 ? "" : "s"} not found on this Mac or a connected drive</summary>
            <ul>${miss.slice(0, 500).map((t) => `<li>${esc(t.artist ? `${t.artist} – ${t.title}` : t.title)}</li>`).join("")}${miss.length > 500 ? `<li>… and ${miss.length - 500} more</li>` : ""}</ul></details>` : "");
    }
    const ex = b.export, tags = b.tags, sent = b.sent;
    const skipped = sent ? sent.skipped || [] : [];
    const sentHTML = sent ? `<div class="an-done">Sent ${sent.sent} track${sent.sent === 1 ? "" : "s"} to rekordbox${sent.phrases ? ` (${sent.phrases} with phrases)` : ""}${
          sent.hot_cues ? `, with ${sent.hot_cues} hot cue${sent.hot_cues === 1 ? "" : "s"}` : ""}${
          sent.copies ? `, including ${sent.copies} other cop${sent.copies === 1 ? "y" : "ies"} of the same songs in your collection` : ""}.${
          sent.kept_yours ? ` ${sent.kept_yours} automatic cue${sent.kept_yours === 1 ? " was" : "s were"} left out because you already had a cue on that pad or at that spot; yours stayed.` : ""}
        Open rekordbox to see the new grids, phrases and cues.
        <button class="link" data-act="undo">Undo</button></div>
      ${skipped.length ? `<details class="an-missing"><summary>${skipped.length} track${skipped.length === 1 ? "" : "s"} not sent</summary>
        <ul>${skipped.slice(0, 300).map((s) => `<li>${esc(s.title)}: ${esc(s.why)}</li>`).join("")}</ul>
        <p class="hint">Tracks need to be in your rekordbox collection, and analyzed there once, before the app can send to them.
          A song in another folder is found by title, artist and length when it's the same file.
          Add missing ones in rekordbox, let it analyze them, then send again.</p></details>` : ""}` : "";
    const ss = b.sent_serato, sSkip = ss ? ss.skipped || [] : [];
    const seratoHTML = ss ? `<div class="an-done">Sent ${ss.sent} track${ss.sent === 1 ? "" : "s"} to Serato${
          ss.hot_cues ? `, with ${ss.hot_cues} hot cue${ss.hot_cues === 1 ? "" : "s"} and loops` : ""}.${
          ss.kept_yours ? ` ${ss.kept_yours} automatic cue${ss.kept_yours === 1 ? " was" : "s were"} left out because you already had a cue on that pad or within a bar of it; yours stayed.` : ""}
        Open Serato DJ to see the locked grids and cues. If BPM or key doesn't update there, select the tracks and use Rescan ID3 Tags.
        <button class="link" data-act="undo-serato">Undo</button></div>
      ${sSkip.length ? `<details class="an-missing"><summary>${sSkip.length} track${sSkip.length === 1 ? "" : "s"} not sent to Serato</summary>
        <ul>${sSkip.slice(0, 300).map((s) => `<li>${esc(s.title)}: ${esc(s.why)}</li>`).join("")}</ul></details>` : ""}` : "";
    return `<div class="card an-batch" data-batch="${b.id}" data-k="${b.id}" role="group" aria-label="${esc(b.name)}">
      <div class="an-head"><h3>${esc(b.name)}</h3>${b.source.label !== b.name ? `<span class="src">${esc(b.source.label)}</span>` : ""}
        <span class="spacer"></span>
        ${running ? `<button class="small" data-act="cancel">Cancel</button>` : `<button class="link" data-act="remove">Remove from list</button>`}
      </div>
      <div class="an-opts">${chips.map((x) => `<span>${esc(x)}</span>`).join("")}</div>
      <div class="an-prog ${running ? "" : "done"}"><i style="width:${b.total ? (finished / b.total) * 100 : 100}%"></i></div>
      <div class="an-stats"><span><b>${done}</b> of ${b.total} analyzed</span>
        ${b.variable ? `<span><b>${b.variable}</b> with tempo changes</span>` : ""}
        ${failed ? `<span><b>${failed}</b> failed</span>` : ""}${missing ? `<span><b>${missing}</b> not found</span>` : ""}
        <span>${running ? (b.status === "writing tags" ? "Writing tags…" : "Analyzing…") : b.status === "cancelled" ? "Cancelled" : "Finished"}</span></div>
      <div class="an-acts">
        <button class="primary" data-act="send" ${done && !running ? "" : "disabled"}
          title="Writes the grids, phrases, hot cues, BPM and key straight into your rekordbox library (rekordbox must be closed)">Send to rekordbox</button>
        <button data-act="send-serato" ${done && !running ? "" : "disabled"}
          title="Writes the beat grids (locked), hot cues, loops, BPM and key into the files' tags, where Serato DJ reads them (Serato must be closed)">Send to Serato</button>
        <button data-act="export" ${done ? "" : "disabled"}>Export as XML</button>
        <button data-act="tags" ${done && !running ? "" : "disabled"}>Write BPM + key to tags</button>
        <button class="link" data-act="toggle">${open ? "Hide tracks" : "Show tracks"}</button>
      </div>
      ${A.note[b.id] ? `<div class="an-done ${A.note[b.id].bad ? "bad" : ""}" role="status">${esc(A.note[b.id].text)}</div>` : ""}
      ${sentHTML}
      ${seratoHTML}
      ${ex ? `<div class="an-done">Saved ${ex.tracks} track${ex.tracks === 1 ? "" : "s"}${ex.variable ? ` (${ex.variable} with tempo changes)` : ""} to “${esc(ex.xml.split("/").pop())}”.
          <button class="link" data-act="reveal" data-path="${esc(ex.xml)}">Show in Finder</button></div>
        <details class="an-how"><summary>How to load it in rekordbox</summary><ol>
          <li>Preferences → Advanced → Database → rekordbox xml: choose this file as the Imported Library.</li>
          <li>Preferences → View → Layout: turn on “rekordbox xml” so it shows in the sidebar.</li>
          <li>In the sidebar, open rekordbox xml → Playlists, right-click “${esc(b.name)}” → Import To Collection.</li>
          <li>Check one track's grid afterwards. If rekordbox analyzes imported tracks again and replaces the grids,
              turn off its auto analysis for the import.</li></ol>
          <p class="hint">Phrases arrive as colored memory cues named Intro, Up, Chorus, Down and Outro (“- vocal” where a
            voice runs through most of the phrase). Exported to a USB, your CDJs show them as named memory cues on the
            waveform and in the cue list, not as rekordbox's phrase color strip. Without phrases, each stretch of vocals
            gets a “Vocal” memory cue.${b.options.hot_cues !== false ? " Hot cues arrive on pads A–H with their names and colors." : ""}</p></details>` : ""}
      ${tags ? `<div class="an-done ${tags.failed.length ? "bad" : ""}">Wrote BPM and key into ${tags.written} file${tags.written === 1 ? "" : "s"}.${tags.failed.length ? ` ${tags.failed.length} couldn't be written: ${esc(tags.failed.slice(0, 3).join("; "))}` : ""}</div>` : ""}
      ${rows}
    </div>`;
  }
  async function loadBatches() {
    clearTimeout(A.pollT);
    let d;
    try { d = await api("/api/grid/batches"); } catch (_) { return; }
    for (const b of d.batches) {
      if (A.open.size === 0 && d.batches[0] === b) A.open.add(b.id);      // newest batch opens by itself
      if (A.open.has(b.id)) {
        const need = !A.full[b.id] || b.status === "running" || b.status === "writing tags" || A.full[b.id].status !== b.status;
        if (need) {
          try { A.full[b.id] = await api(`/api/grid/batch/${b.id}`); GridPlayer.update(A.full[b.id]); } catch (_) { /* removed */ }
        }
      }
    }
    redraw($("#an-batches"), d.batches.map(batchHTML).join(""));
    if (d.busy && !$("#tab-analyze").hidden) A.pollT = setTimeout(loadBatches, 1200);
  }
  $("#an-batches").addEventListener("click", async (ev) => {
    const btn = ev.target.closest("[data-act]"), card = ev.target.closest("[data-batch]");
    if (!btn || !card || isBusy(btn)) return;
    const id = card.dataset.batch, act = btn.dataset.act;
    const say = (text, bad) => { A.note[id] = { text, bad }; };       // said on the card, not in a pop-up
    if (act !== "toggle") delete A.note[id];
    try {
      if (act === "toggle") { A.open.has(id) ? A.open.delete(id) : A.open.add(id); }
      else if (act === "cancel") await api(`/api/grid/batch/${id}/cancel`, {});
      else if (act === "play") {
        GridPlayer.open(A.full[id], Number(btn.dataset.i), true, !ev.detail);   // no click count: pressed with a key
        return;
      }
      else if (act === "remove") { await api(`/api/grid/batch/${id}/remove`, {}); A.open.delete(id); delete A.full[id]; }
      else if (act === "send") {
        const cuesOn = A.full[id] ? (A.full[id].items || []).some((x) => (x.cues || []).length) : true;
        if (!confirm(`Send these grids, phrases, ${cuesOn ? "hot cues, " : ""}BPM and key straight into your rekordbox library?\n\n`
            + (cuesOn ? "Hot cues only go on empty pads: a pad that already holds one of your cues keeps yours.\n\n" : "")
            + "rekordbox must be closed while this runs. A backup is made first, and Undo puts it back.")) return;
        busy(btn); btn.textContent = "Sending…";
        const r = await api(`/api/grid/batch/${id}/send-rekordbox`, {});
        delete A.full[id];
        if (!r.sent) say("Nothing was sent. " + (r.skipped && r.skipped.length ? r.skipped.slice(0, 3).map((s) => `${s.title}: ${s.why}`).join("; ") + (r.skipped.length > 3 ? `; and ${r.skipped.length - 3} more.` : ".") : ""), true);
      }
      else if (act === "send-serato") {
        const cuesOn = A.full[id] ? (A.full[id].items || []).some((x) => (x.cues || []).length) : true;
        if (!confirm(`Send these beat grids, ${cuesOn ? "hot cues, loops, " : ""}BPM and key to Serato DJ?\n\n`
            + "Serato keeps these inside the music files' tags, so the app writes them there. The audio isn't touched.\n\n"
            + (cuesOn ? "Your own cues and loops in Serato stay: the app's only go on empty pads, and never within a bar of yours.\n\n" : "")
            + "Serato DJ must be closed while this runs. The old tags are backed up first, and Undo puts them back.")) return;
        busy(btn); btn.textContent = "Sending…";
        const r = await api(`/api/grid/batch/${id}/send-serato`, {});
        delete A.full[id];
        if (!r.sent) say("Nothing was sent to Serato. " + (r.skipped || []).slice(0, 3).map((s) => `${s.title}: ${s.why}`).join("; "), true);
      }
      else if (act === "undo-serato") {
        if (!confirm("Undo the last thing sent to Serato? For a send from here, this puts back the files' Serato grids, cues, BPM and key as they were just before it. Serato DJ must be closed.")) return;
        const u = await api("/api/grid/serato/undo", {}); delete A.full[id];
        say(u.kind === "analysis"
          ? `Undone: the ${u.undone}. The Serato tags of the files in that send are back to how they were before it.`
          : `Undone: the crate “${u.undone}”, not this analysis. To undo this analysis, click Undo again.`);
      }
      else if (act === "undo") {
        if (!confirm("Undo the last send to rekordbox? This puts back your whole rekordbox library and those analysis files as they were just before it, so anything you changed in rekordbox since then is lost too. rekordbox must be closed.")) return;
        await api("/api/grid/rekordbox/undo", {}); delete A.full[id];
        say("Undone. rekordbox's library is back to how it was before that send.");
      }
      else if (act === "export") { busy(btn); await api(`/api/grid/batch/${id}/export`, {}); delete A.full[id]; }
      else if (act === "tags") {
        if (!confirm("Write the analyzed BPM and key into these files' tags? This changes the files (not the audio). Cloud9Music's values replace any BPM or key the files already have. This can't be undone.")) return;
        busy(btn); await api(`/api/grid/batch/${id}/write-tags`, {}); delete A.full[id];
      }
      else if (act === "reveal") { await api("/api/grid/reveal", { path: btn.dataset.path }); return; }
    } catch (e) { say(e.message, true); }
    loadBatches();
  });

  // after a grid edit in the player: show it in the list (refetch that batch)
  GridPlayer.onEdited = (bid) => { delete A.full[bid]; if (!$("#tab-analyze").hidden) loadBatches(); };
  document.addEventListener("c9:tab", (e) => {
    if (e.detail !== "analyze") return;
    if (A.loaded) loadSources(false); else A.loaded = loadSources(true);
    loadBatches();
  });
})();
