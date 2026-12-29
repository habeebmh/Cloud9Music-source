// Playlists tab: analyzed downloads (BPM / key / genre / energy) + the set builder.
(() => {
  const P = { music: [], groupOpen: {}, lib: null, set: null, exclude: [], undo: [], redo: [], editing: false, seed: 1, genres: new Set(), noGenres: new Set(),
    keys: new Set(), noKeys: new Set(), added: [], pollT: null };
  const fmtTime = (s) => { s = Math.round(s || 0); const h = Math.floor(s / 3600), m = Math.floor(s % 3600 / 60), x = s % 60;
    return h ? `${h}:${String(m).padStart(2, "0")}:${String(x).padStart(2, "0")}` : `${m}:${String(x).padStart(2, "0")}`; };
  const fmtLen = (s) => { const m = Math.round((s || 0) / 60); return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`; };
  const bpmOf = (t) => t.bpm ? t.bpm.toFixed(0) : "–";
  const ebar = (e) => e ? `<span class="ebar" title="Energy ${e}/10"><i style="width:${e * 10}%"></i></span> <span class="num">${Number(e).toFixed(0)}</span>` : "";
  const keyCell = (t) => t.camelot ? `<span class="cam">${esc(t.camelot)}</span> <span class="ta">${esc(t.key || "")}</span>` : `<span class="ta">${esc(t.key || "–")}</span>`;
  P.view = pageChoices.setView === "journey" ? "journey" : "table";

  // ------------------------------------------------ energy colors (journey view)
  // [upper limit, css class, name, levels]
  const BANDS = [[2.5, "calm", "Calm", "1–2"], [4.5, "easy", "Easy", "3–4"], [6.5, "groove", "Groove", "5–6"],
                 [8.5, "high", "High", "7–8"], [99, "peak", "Peak", "9–10"]];
  const band = (e) => BANDS.find(([max]) => (e ?? 5.5) < max);

  function journeyHTML() {
    const ts = P.set.tracks, colW = 132, plotH = 200, bub = 46;
    const y = (e) => 10 + (10 - Math.min(10, Math.max(1, e ?? 5.5))) / 9 * (plotH - bub - 20);
    const pts = ts.map((t, i) => [i * colW + colW / 2, y(t.energy) + bub / 2]);
    const eb = P.set.spec.energy, cy = (e) => y(e) + bub / 2;   // your energy range, shaded behind the bubbles
    const bandSvg = eb ? `<rect class="band" x="0" y="${cy(eb[1])}" width="${ts.length * colW}" height="${cy(eb[0]) - cy(eb[1])}" rx="8"></rect>
      <line class="band-mid" x1="0" x2="${ts.length * colW}" y1="${cy(eb[2])}" y2="${cy(eb[2])}"></line>` : "";
    const lines = bandSvg + ts.slice(1).map((t, i) =>
      `<line x1="${pts[i][0]}" y1="${pts[i][1]}" x2="${pts[i + 1][0]}" y2="${pts[i + 1][1]}" class="${t.harmonic ? "h" : "k"}"><title>${esc(t.transition || "")}</title></line>`).join("");
    const spotCount = {};
    P.ideas.forEach((x) => { spotCount[x.after] = (spotCount[x.after] || 0) + 1; });
    return `<div class="jlegend" aria-label="Energy colors">
        <span class="lg-title">Energy</span>
        ${BANDS.map(([, cls, name, lv]) => `<span class="lg-chip"><i class="e-${cls}"></i>${lv} ${name}</span>`).join("")}
        <span class="lg-chip"><i class="lg-est"></i>dashed ring = estimated</span>
        <span class="lg-chip"><i class="lg-line h"></i>harmonic mix</span>
        <span class="lg-chip"><i class="lg-line k"></i>key change to watch</span>
        ${eb ? `<span class="lg-chip"><i class="lg-band"></i>your range ${fmtE(eb[0])}–${fmtE(eb[1])}</span>
                <span class="lg-chip"><i class="lg-line mid"></i>middle ${fmtE(eb[2])}</span>` : ""}
      </div>
      <div class="journey"><div class="jtrack" style="width:${ts.length * colW}px">
        <svg class="jlines" width="${ts.length * colW}" height="${plotH}" aria-hidden="true">${lines}</svg>
        ${ts.map((t, i) => {
          const e = t.energy ?? 5.5, [, cls, name] = band(e);
          return `<div class="jcol" style="left:${i * colW}px;width:${colW}px">
            <div class="jbubble e-${cls}${t.energy_estimated ? " est" : ""}" style="top:${y(e)}px"
                 title="Energy ${Number(e).toFixed(1)}: ${name}${t.energy_estimated ? " (estimated)" : ""}">${Math.round(e)}</div>
            ${spotCount[t.uid] ? `<button class="jidea" data-jidea="${esc(t.uid)}" style="top:${plotH - 26}px"
                 title="${spotCount[t.uid]} idea${spotCount[t.uid] === 1 ? "" : "s"} for after this song">＋${spotCount[t.uid]} idea${spotCount[t.uid] === 1 ? "" : "s"}</button>` : ""}
            <div class="jinfo" style="top:${plotH}px">
              <div class="jnum">#${i + 1} · ${fmtTime(t.start)}</div>
              <div class="jtitle" title="${esc(t.title)}">${esc(t.title)}</div>
              <div class="ta jartist">${esc(t.artist || "")}</div>
              <div class="ta">${bpmOf(t)} BPM · ${esc(t.camelot || t.key || "–")}</div>
              <div class="jplay">${playBtn(t) || '<span class="ta">no file</span>'}</div>
            </div></div>`;
        }).join("")}
      </div></div>`;
  }

  // ---------------------------------------------------- 30-second previews
  // One player for the whole tab: ▶ plays from just before the song's first drop (or its loudest part).
  const player = new Audio();
  player.preload = "auto";
  const playBtn = (t) => t.on_disk ? `<button class="play" data-play="${esc(t.uid)}" title="Preview 30 seconds from the first drop"
      aria-label="Preview ${esc(t.title)}">▶</button>` : "";
  const PREVIEW_KIND = { drop: "just before the first drop", loudest: "its loudest 30 seconds (no clear drop found)",
                         start: "the start (short track)" };
  const findTrack = (uid) => P.set?.tracks.find((t) => t.uid === uid) || P.ideas?.find((x) => x.track.uid === uid)?.track;
  function playButtons() {
    document.querySelectorAll("#set-result [data-play]").forEach((b) => {
      const on = b.dataset.play === P.playing;
      b.classList.toggle("on", on);
      b.textContent = on ? (P.loading ? "…" : "■") : "▶";
      b.setAttribute("aria-label", `${on ? "Stop preview of" : "Preview"} ${findTrack(b.dataset.play)?.title || ""}`);
    });
  }
  function showNow() {
    const box = $("#s-now");
    playButtons();
    if (!box) return;
    if (P.previewError) { box.hidden = false; box.innerHTML = `<span class="warnx">${esc(P.previewError)}</span>`; return; }
    if (!P.playing) { box.hidden = true; box.innerHTML = ""; return; }
    const t = findTrack(P.playing), n = P.nowInfo;
    box.hidden = false;
    box.innerHTML = P.loading ? `Finding the drop in “${esc(t?.title || "")}”…`
      : `<button class="play on" data-play="${esc(P.playing)}" aria-label="Stop preview">■</button>
         <span>Previewing <b>${esc(t?.title || "")}</b> from ${fmtTime(n.start)}: ${PREVIEW_KIND[n.kind.split("+")[0]] || ""}${n.kind.includes("+cue") ? ", lined up with your rekordbox cue" : ""}.</span>
         <span class="pbar"><i style="width:${(player.currentTime / (n.seconds || 30)) * 100}%"></i></span>`;
  }
  function stopPreview() {
    player.pause();
    player.removeAttribute("src");
    player.load();
    P.playing = P.loading = P.nowInfo = null;
    showNow();
  }
  async function togglePreview(uid) {
    const again = P.playing === uid;
    stopPreview();
    P.previewError = null;
    if (again) return showNow();
    P.playing = P.loading = uid;
    showNow();
    try {
      const info = await api("/api/preview/info?uid=" + encodeURIComponent(uid));
      if (P.playing !== uid) return;            // you clicked something else meanwhile
      P.nowInfo = info;
      player.src = info.url;
      await player.play();
      P.loading = null;
    } catch (e) {
      if (P.playing === uid) { P.playing = P.loading = null; P.previewError = `Couldn't preview: ${e.message}`; }
    }
    showNow();
  }
  player.onended = stopPreview;
  window.addEventListener("c9:hide", stopPreview);          // the app's window was closed: nothing plays on unseen
  player.ontimeupdate = () => {
    const bar = document.querySelector("#s-now .pbar i");
    if (bar && P.nowInfo) bar.style.width = `${Math.min(100, (player.currentTime / (P.nowInfo.seconds || 30)) * 100)}%`;
  };

  // ---------------------------------------------------------------- tabs
  document.querySelectorAll(".tabs button").forEach((b) => b.onclick = () => {
    document.querySelectorAll(".apphead .tabs button").forEach((x) => {
      x.classList.toggle("on", x === b); x.setAttribute("aria-selected", x === b);
    });
    document.querySelectorAll("main > section[id^='tab-']").forEach((s) => { s.hidden = s.id !== `tab-${b.dataset.tab}`; });
    if (b.dataset.tab === "playlists") { loadLibrary(); loadMusic(); }
    remember("tab", b.dataset.tab);
    document.dispatchEvent(new CustomEvent("c9:tab", { detail: b.dataset.tab }));
  });
  document.querySelector(".apphead .tabs").addEventListener("keydown", (e) => {   // ← → Home End move between the tabs
    const all = [...e.currentTarget.children], i = all.indexOf(e.target);
    const to = { ArrowLeft: i - 1, ArrowRight: (i + 1) % all.length, Home: 0, End: -1 }[e.key];
    if (to === undefined || e.metaKey || e.ctrlKey || e.altKey || e.shiftKey) return;
    e.preventDefault(); e.stopPropagation();       // the player uses the arrows too
    all.at(to).click(); all.at(to).focus();
  });

  // -------------------------------------------------------- your downloads
  async function loadMusic() {
    clearTimeout(P.pollT);
    const wait = P.wait;                             // a folder set waiting for its songs, before asking
    try {
      const d = await api("/api/music" + ($("#m-days").value ? `?days=${$("#m-days").value}` : ""));
      P.music = d.tracks;
      const g = d.genres || {}, gq = d.genre_queue || 0, lq = d.lyrics_queue || 0;
      $("#m-busy").textContent = d.analyzing ? `Analyzing ${d.analyzing} track${d.analyzing > 1 ? "s" : ""}…`
        : gq ? `Finding genres for ${gq} track${gq > 1 ? "s" : ""}…`
        : lq ? `Checking lyrics of ${lq} track${lq > 1 ? "s" : ""}…`
        : g.learning ? `Learning your library's genres (${g.learned} of ${g.learning} songs)…` : "";
      renderMusic();
      renderGenreChips();
      if (wait && wait === P.wait) {
        if (d.analyzing) { const c = $("#s-wait"); if (c) c.textContent = wait.now = Math.min(d.analyzing, wait.left); }
        else if (P.undo.length || P.editing || P.setName != null) { P.wait = null; P.set.more = true; renderSet(); }   // you changed it: yours stays
        else buildSet(wait);
      }
      if ((d.analyzing || gq || lq) && !$("#tab-playlists").hidden) P.pollT = setTimeout(loadMusic, 2500);
    } catch (e) { $("#m-list").innerHTML = `<div class="empty">${esc(e.message)}</div>`; }
  }

  function groupOf(t, by) {
    if (by === "genre") return t.genre || "No genre yet";
    if (by === "key") return t.camelot || "Key unknown";
    if (by === "bpm") { if (!t.bpm) return "BPM unknown"; const b = Math.floor(t.bpm / 5) * 5; return `${b}–${b + 4} BPM`; }
    return "All downloads";
  }
  function groupSort(a, b, by) {
    const num = (x) => parseFloat(x) || 999;
    if (by === "key") return (num(a) - num(b)) || a.localeCompare(b);
    if (by === "bpm") return num(a) - num(b);
    return 0;
  }

  function renderMusic() {
    const q = $("#m-q").value.trim().toLowerCase();
    const by = $("#m-group").value;
    const rows = P.music.filter((t) => !q || `${t.title} ${t.artist || ""} ${t.genre || ""}`.toLowerCase().includes(q));
    $("#m-count").textContent = rows.length.toLocaleString();
    if (!rows.length) { $("#m-list").innerHTML = `<div class="empty">${P.music.length ? "No matches." : "No downloads yet. Tracks you download show up here, analyzed."}</div>`; return; }
    const groups = {};
    rows.forEach((t) => (groups[groupOf(t, by)] ||= []).push(t));
    let names = Object.keys(groups);
    names = by === "genre" ? names.sort((a, b) => groups[b].length - groups[a].length) : names.sort((a, b) => groupSort(a, b, by));
    const focused = document.activeElement?.dataset.genrePath;   // the list redraws while songs are analyzed
    $("#m-list").innerHTML = names.map((g) => {
      const list = groups[g].sort((a, b) => (a.bpm || 0) - (b.bpm || 0) || String(a.camelot).localeCompare(String(b.camelot)));
      return `<div class="grp"><div class="grp-head"><h4>${esc(g)}</h4><span class="count">${list.length}</span>
        <button class="link" data-export-group="${esc(g)}">Export rekordbox playlist</button>
        <button class="link" data-serato-group="${esc(g)}" title="A crate in Serato DJ (quit Serato first)">Send to Serato</button>
        ${list.some((t) => !t.lyrics) ? `<button class="link" data-lyrics-group="${esc(g)}" title="Mark the songs in this group without a badge Explicit or Clean (about 10-30 s a song, in the background)">Check lyrics</button>` : ""}</div>
        <table class="tl"><thead><tr><th>Track</th><th>BPM</th><th>Key</th><th>Energy</th><th>Genre</th><th>Length</th><th>Folder</th></tr></thead><tbody>
        ${list.map((t) => `<tr>
          <td><div class="tt">${esc(t.title)}${lyricsBadge(t.lyrics)}</div><div class="ta">${esc(t.artist || "")}</div></td>
          <td class="num">${t.status === "analyzing" ? '<span class="ta">…</span>' : t.bpm ? t.bpm.toFixed(0) : "–"}</td>
          <td>${t.status === "analyzing" ? "" : keyCell(t)}</td>
          <td>${ebar(t.energy)}</td>
          <td><button class="gtag${t.genre ? "" : " none"}" data-genre-path="${esc(t.path)}" title="Click to change" aria-label="${esc(`${t.genre || "set genre"}, genre of ${t.title}`)}" aria-haspopup="dialog">${esc(t.genre || "set genre")}</button>
              ${t.genre_source === "itunes" ? '<span class="ta" title="Looked up in the iTunes Store"> · iTunes</span>'
                : t.genre_source === "sound" ? '<span class="ta" title="Picked from how it sounds, compared with the genres in your library. Click the genre to change it."> · by sound</span>'
                : t.genre_source === "rekordbox" ? '<span class="ta" title="The same song\'s genre in your rekordbox library"> · rekordbox</span>' : ""}</td>
          <td class="num">${t.duration ? fmtTime(t.duration) : ""}</td>
          <td class="ta">${esc(t.folder || "")}</td></tr>`).join("")}
        </tbody></table></div>`;
    }).join("");
  }

  $("#m-days").onchange = loadMusic;
  $("#m-group").onchange = renderMusic;
  $("#m-q").oninput = renderMusic;
  $("#m-tags").onclick = async () => {
    const paths = P.music.filter((t) => t.bpm).map((t) => t.path);
    if (!paths.length) return;
    if (!confirm(`Write BPM, key and genre into ${paths.length.toLocaleString()} file${paths.length === 1 ? "" : "s"}?\n\n` +
      "This covers every analyzed song, even ones your search is hiding. " +
      "Cloud9Music's values replace any BPM, key or genre the files already have. This can't be undone.")) return;
    $("#m-tags").disabled = true; $("#m-tags").textContent = "Writing tags…";
    try {
      const r = await api("/api/music/write-tags", { paths });
      $("#m-tags").textContent = `Tags written to ${r.written.toLocaleString()} file${r.written === 1 ? "" : "s"}${r.failed.length ? ` · ${r.failed.length} failed` : ""}`;
    } catch (e) { $("#m-tags").textContent = "Couldn't write the tags: " + e.message; }
    setTimeout(() => { $("#m-tags").textContent = "Write BPM, key + genre to tags"; $("#m-tags").disabled = false; }, 3500);
  };

  // ---- Serato DJ: a crate under "Cloud9Music", with Undo
  let seratoUndo = null;   // one button only, because Undo always takes back the newest send
  async function sendSerato(body, where) {
    let box = where.querySelector(":scope > .serato-out");
    if (!box) { box = document.createElement("div"); box.className = "exported serato-out"; where.appendChild(box); }
    const earlier = box.querySelector("[data-serato-undo]");
    const keep = (undo) => { if (undo && undo === seratoUndo) box.append(" ", undo); };
    const failed = (err, undo) => { box.innerHTML = `<span class="t-err">${esc(err.message)}</span>`; keep(undo); };
    box.textContent = "Sending to Serato…";
    try {
      const r = await api("/api/serato/crate", body);
      const reasons = {};
      for (const s of r.skipped) reasons[s.why] = (reasons[s.why] || 0) + 1;
      box.innerHTML = `${r.backup ? "Sent to Serato" : "Already in Serato, so nothing changed"}: crate <b>${esc(r.crate)}</b> with ${r.songs} song${r.songs === 1 ? "" : "s"}${
        r.added ? ` (${r.added} new to Serato's library)` : ""}, on ${esc(r.libraries.join(" and "))}.${r.note ? ` ${esc(r.note)}` : ""} Open Serato DJ to see it.${r.backup ? " If you want to undo this, do it before you open Serato DJ." : ""}${
        Object.entries(reasons).map(([why, n]) => ` <span class="warnx">${n} not sent: ${esc(why)}.</span>`).join("")}
        ${r.backup ? '<button class="link" data-serato-undo>Undo</button>' : ""}`;
      if (!r.backup) return keep(earlier);
      if (seratoUndo) seratoUndo.remove();
      const undo = seratoUndo = box.querySelector("[data-serato-undo]");
      undo.onclick = async () => {
        undo.disabled = true;   // a second click would take back the send before this one
        try {
          const u = await api("/api/serato/undo", {});
          box.innerHTML = `Undone: <b>${esc(u.undone)}</b>. Serato is back as it was before that send.`;
        } catch (err) { undo.disabled = false; failed(err, undo); }
      };
    } catch (err) { failed(err, earlier); }
  }

  $("#m-list").addEventListener("click", async (e) => {
    const gp = e.target.dataset.genrePath, grp = e.target.dataset.exportGroup, sg = e.target.dataset.seratoGroup;
    const lg = e.target.dataset.lyricsGroup;
    if (lg) {
      const by = $("#m-group").value;
      const paths = P.music.filter((t) => groupOf(t, by) === lg && !t.lyrics).map((t) => t.path);
      e.target.disabled = true;
      await api("/api/music/check-lyrics", { paths }).catch(() => {});
      loadMusic();
    }
    if (sg) {
      const by = $("#m-group").value;
      sendSerato({ paths: P.music.filter((t) => groupOf(t, by) === sg).map((t) => t.path), name: sg }, e.target.closest(".grp"));
    }
    if (gp) openGenrePicker(e.target, P.music.find((x) => x.path === gp));
    if (grp) {
      const by = $("#m-group").value;
      const paths = P.music.filter((t) => groupOf(t, by) === grp && t.bpm).map((t) => t.path);
      const r = await api("/api/music/export-group", { paths, name: `Cloud9 · ${grp}` });
      showExported(r, e.target.closest(".grp"));
    }
  });

  // ---------------------------------------------------- genre bubbles (click a genre to set it)
  let gpick = null;
  const focusTag = (path) => document.querySelector(`#m-list [data-genre-path="${CSS.escape(path)}"]`)?.focus({ preventScroll: true });
  const closePicker = () => { if (gpick) { gpick.remove(); gpick = null; document.removeEventListener("mousedown", outside, true); } };
  const outside = (e) => { if (gpick && !gpick.contains(e.target)) closePicker(); };
  async function openGenrePicker(anchor, t) {
    closePicker();
    if (!t) return;
    gpick = document.createElement("div");
    gpick.className = "gpick"; gpick.setAttribute("role", "dialog"); gpick.setAttribute("aria-label", `Genre for ${t.title}`);
    gpick.innerHTML = `<input type="search" placeholder="Type a new genre, or filter" aria-label="Genre">
      <div class="gp-list"><div class="hint">Loading your genres…</div></div>
      <div class="gp-foot">${t.genre ? `<button class="link" data-clear>Clear genre</button>` : ""}<span class="spacer"></span>
        <span class="hint">Click a bubble, or type and press Return</span></div>`;
    document.body.appendChild(gpick);
    const r = anchor.getBoundingClientRect();
    gpick.style.left = `${Math.max(8, Math.min(window.innerWidth - 440, r.left + window.scrollX - 8))}px`;
    gpick.style.top = `${r.bottom + window.scrollY + 6}px`;
    setTimeout(() => document.addEventListener("mousedown", outside, true), 0);
    const input = gpick.querySelector("input");
    input.focus();
    if (!P.allGenres) { try { P.allGenres = (await api("/api/music/genres")).genres; } catch { P.allGenres = []; } }
    const suggest = (t.genre_suggest || []).filter((g) => g !== t.genre);
    const draw = () => {
      if (!gpick) return;
      const q = input.value.trim().toLowerCase();
      const all = P.allGenres.filter((g) => !q || g.name.toLowerCase().includes(q));
      const sug = suggest.filter((g) => !q || g.toLowerCase().includes(q));
      const bubble = (g, n, cls = "") => `<button type="button" class="chip ${cls} ${g === t.genre ? "on" : ""}" data-pick="${esc(g)}">${esc(g)}${n ? `<span class="n">${n}</span>` : ""}</button>`;
      gpick.querySelector(".gp-list").innerHTML =
        (sug.length ? `<div class="gp-sec">Sounds like</div><div class="chips">${sug.map((g) => bubble(g, 0, "sug")).join("")}</div>` : "") +
        `<div class="gp-sec">Your genres</div><div class="chips">${all.map((g) => bubble(g.name, g.count)).join("") ||
          `<span class="hint">No genre matches “${esc(input.value)}”. Press Return to use it as a new genre.</span>`}</div>`;
    };
    const save = async (genre) => {
      closePicker(); focusTag(t.path);
      await api("/api/music/genre", { path: t.path, genre });
      if (genre && !P.allGenres.some((g) => g.name === genre)) P.allGenres.push({ name: genre, count: 1 });
      loadMusic();
    };
    draw();
    input.oninput = draw;
    input.onkeydown = (k) => {
      if (k.key === "Enter" && input.value.trim()) {
        const exact = P.allGenres.find((g) => g.name.toLowerCase() === input.value.trim().toLowerCase());
        save(exact ? exact.name : input.value.trim());
      }
    };
    gpick.onkeydown = (e) => { if (e.key === "Escape") { e.preventDefault(); closePicker(); focusTag(t.path); } };
    gpick.onclick = (e) => {
      const b = e.target.closest("button"); if (!b) return;
      if (b.dataset.pick) save(b.dataset.pick);
      else if ("clear" in b.dataset) save("");
    };
  }

  // ------------------------------------------------------------- library
  const ago = (t) => { const s = Math.max(0, Date.now() / 1000 - t);
    return s < 60 ? "just now" : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago`
      : new Date(t * 1000).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }); };

  async function loadLibrary(path = "/api/library", body) {
    clearTimeout(P.libT);
    let d;
    try { d = await api(path, body); } catch (e) { $("#lib-status").textContent = "Couldn't check the rekordbox library: " + e.message; return; }
    if (d.cancelled) return;
    if ($("#b-type").options.length === 0 && d.presets)
      Object.entries(d.presets).forEach(([k, v]) => $("#b-type").add(new Option(v, k)));
    const prevTracks = P.lib && P.lib.tracks;
    P.lib = d;
    const el = $("#lib-status");
    const actions = `<button class="link" id="lib-refresh">Refresh</button>`
      + (d.kind === "xml" || d.source_setting === "xml"
        ? `<button class="link" id="lib-auto">Use rekordbox's library directly</button><button class="link" id="lib-choose">Choose another export…</button>`
        : `<button class="link" id="lib-choose">Use an XML export instead…</button>`);
    if (!d.loaded) {
      el.innerHTML = `rekordbox library: <b>not found</b>${d.error ? ` (${esc(d.error)})` : ""}. ${actions}
        ${d.note ? `<span class="warn">${esc(d.note)}</span>` : ""}`;
    } else {
      const files = `${d.on_disk.toLocaleString()} of ${d.tracks.toLocaleString()} files on this Mac or connected drives`
        + (d.relocated ? ` (${d.relocated.toLocaleString()} found at new locations)` : "")
        + (d.incomplete ? ` · <span class="warnx" title="These files are much smaller than rekordbox recorded, usually an interrupted copy. Sets treat them as missing; copy them again from the original.">${d.incomplete} cut-off ${d.incomplete > 1 ? "copies" : "copy"}</span>` : "");
      const head = d.live
        ? `rekordbox library <span class="live ${d.rekordbox_running ? "on" : ""}">● ${d.rekordbox_running ? "live: rekordbox is open, changes sync automatically" : "live"}</span>
           · <b>${esc(d.name)}</b> in ${esc(d.location)} · ${d.tracks.toLocaleString()} tracks · ${d.playlists} playlists · last changed ${ago(d.exported)}`
        : `rekordbox export: <b>${esc(d.name)}</b> · ${d.tracks.toLocaleString()} tracks · ${d.playlists} playlists · exported ${ago(d.exported)}`;
      el.innerHTML = `${head} · ${files} ${actions}
        ${prevTracks && prevTracks !== d.tracks ? `<span class="ok-note">Library updated: ${(d.tracks - prevTracks > 0 ? "+" : "") + (d.tracks - prevTracks)} tracks</span>` : ""}
        ${d.note ? `<span class="warn">${esc(d.note)}</span>` : ""}
        ${d.error ? `<span class="warn">${esc(d.error)}</span>` : ""}
        ${!d.note && d.on_disk < d.tracks * 0.5 ? `<span class="warn">Most of this library's files aren't on this Mac or a connected drive. Matching still uses their BPM, key, genre and playlists; connect the drive that has your music to include the files in exported sets.</span>` : ""}`;
    }
    const on = (id, fn) => { const b = document.getElementById(id); if (b) b.onclick = fn; };
    on("lib-choose", () => loadLibrary("/api/library/choose", {}));
    on("lib-auto", () => loadLibrary("/api/library/source", { source: "auto" }));
    on("lib-refresh", () => { $("#lib-status").insertAdjacentHTML("beforeend", ' <span class="hint">Refreshing…</span>'); loadLibrary("/api/library/refresh", {}); });
    renderGenreChips();
    // Keep checking while the Playlists tab is open (rekordbox edits, drives being connected)
    if (!$("#tab-playlists").hidden) P.libT = setTimeout(() => loadLibrary(), 15000);
  }

  function renderGenreChips() {
    const counts = {};
    P.music.forEach((t) => t.genre && (counts[t.genre] = (counts[t.genre] || 0) + 1));
    const base = ["Tech House", "House", "Techno", "Afro House", "Deep House", "Hip Hop", "Dance", "Pop", "Trap", "Drum & Bass", "Dubstep", "Latin", "R&B"];
    const always = ["Disco", "Disco House", "Nu Disco"];   // always offered, even when the library has many genres
    // picked and left-out genres always stay visible, even past the first 22
    const names = [...new Set([...P.genres, ...P.noGenres, ...Object.keys(counts).sort((a, b) => counts[b] - counts[a]), ...base])].slice(0, 24);
    always.forEach((g) => names.includes(g) || names.push(g));
    const tip = { on: "Included. Click again to leave this genre out.", ex: "Left out: no tracks with this genre. Click to clear.", "": "Click to include this genre." };
    $("#b-genres").innerHTML = names.map((g) => {
      const st = P.genres.has(g) ? "on" : P.noGenres.has(g) ? "ex" : "";
      return `<button type="button" class="chip ${st}" data-g="${esc(g)}" title="${tip[st]}" aria-label="${esc(g)}: ${st === "on" ? "included" : st === "ex" ? "left out" : "not picked"}">${st === "ex" ? "✕ " : ""}${esc(g)}${counts[g] ? `<span class="n">${counts[g]}</span>` : ""}</button>`;
    }).join("") + `<button type="button" class="chip" data-g="" title="Clear all genre picks">Any genre</button>`;
    const strict = $("#b-strict");
    strict.disabled = !P.genres.size;
    $("#b-strict-row").classList.toggle("off", !P.genres.size);
  }
  // Click a genre: include → leave out → clear.
  $("#b-genres").onclick = (e) => {
    const c = e.target.closest(".chip"); if (!c) return;
    const g = c.dataset.g;
    if (!g) { P.genres.clear(); P.noGenres.clear(); }
    else if (P.genres.has(g)) { P.genres.delete(g); P.noGenres.add(g); }
    else if (P.noGenres.has(g)) P.noGenres.delete(g);
    else P.genres.add(g);
    renderGenreChips();
    document.querySelector(`#b-genres [data-g="${CSS.escape(g)}"]`)?.focus({ preventScroll: true });
  };

  // Keys: the same clicks as genres, plus a range of wheel numbers (11 to 2 goes over the top).
  const KEY_NAMES = { A: ["Abm", "Ebm", "Bbm", "Fm", "Cm", "Gm", "Dm", "Am", "Em", "Bm", "F#m", "Dbm"],
                      B: ["B", "F#", "Db", "Ab", "Eb", "Bb", "F", "C", "G", "D", "A", "E"] };
  function renderKeys() {
    $("#b-keys").innerHTML = ["A", "B"].flatMap((l) => KEY_NAMES[l].map((name, i) => {
      const k = `${i + 1}${l}`, st = P.keys.has(k) ? "on" : P.noKeys.has(k) ? "ex" : "";
      return `<button type="button" class="chip ${st}" data-k="${k}" title="${name}" aria-label="${k}, ${name}: ${st === "on" ? "used" : st === "ex" ? "left out" : "not picked"}">${k}</button>`;
    })).join("");
    moreSummary();
  }
  $("#b-keys").onclick = (e) => {
    const k = e.target.closest(".chip")?.dataset.k; if (!k) return;
    if (P.keys.delete(k)) P.noKeys.add(k);
    else if (!P.noKeys.delete(k)) P.keys.add(k);
    $("#b-key1").value = $("#b-key2").value = "";      // hand-picked now
    renderKeys();
    document.querySelector(`#b-keys [data-k="${k}"]`).focus({ preventScroll: true });
  };
  for (const s of ["#b-key1", "#b-key2"]) {
    $(s).innerHTML = `<option value="">–</option>` + Array.from({ length: 12 }, (_, i) => `<option>${i + 1}</option>`).join("");
    $(s).onchange = () => {
      const a = +$("#b-key1").value, b = +$("#b-key2").value;
      if (!a || !b) return;
      P.keys.clear(); P.noKeys.clear();
      for (let n = a; ; n = n % 12 + 1) { P.keys.add(`${n}A`).add(`${n}B`); if (n === b) break; }
      renderKeys();
    };
  }
  $("#b-keys-any").onclick = () => { P.keys.clear(); P.noKeys.clear(); $("#b-key1").value = $("#b-key2").value = ""; renderKeys(); };
  const byWheel = (ks) => [...ks].sort((a, b) => parseInt(a) - parseInt(b) || a.localeCompare(b)).join(", ");

  // More options stays closed, so its line says what's switched on inside.
  function moreSummary() {
    const v = (s) => $(s).value, bpm = [v("#b-bpm1"), v("#b-bpm2")], share = +v("#b-share");
    $("#b-more-sum").textContent = [
      v("#b-desc").trim() && `“${v("#b-desc").trim()}”`,
      v("#b-play") !== "auto" && $("#b-play").selectedOptions[0].text,
      v("#b-buf") !== "15" && `${v("#b-buf")} min buffer`,
      bpm[0] && bpm[1] && `${bpm[0]}–${bpm[1]} BPM`,
      P.keys.size && `Keys ${byWheel(P.keys)}`, P.noKeys.size && `Not ${byWheel(P.noKeys)}`,
      $("#b-en").checked && `Energy ${fmtE(+v("#b-emid"))} ± ${fmtE(+v("#b-espan"))}`,
      P.folder ? `Folder: ${P.folder.split("/").pop()}` : share !== 40 && $("#b-share-v").textContent,
      $("#b-disk").checked && "Only files on hand",
    ].filter(Boolean).join(" · ");
  }
  $("#b-more").addEventListener("input", moreSummary);
  $("#b-more").addEventListener("change", moreSummary);
  $("#b-more").open = pageChoices.setMore === "1";
  $("#b-more").ontoggle = () => remember("setMore", $("#b-more").open ? "1" : "");

  // ----------------------------------------------------------- set builder
  const updTarget = () => {
    const m = +$("#b-min").value || 60, b = +$("#b-buf").value;
    $("#b-buf-v").textContent = b;
    const play = { auto: "a mix of whole songs, halves and quarters", full: "whole songs", most: "about ¾ of each song",
                   half: "about half of each song", quarter: "about a quarter of each song" }[$("#b-play").value];
    $("#b-target").textContent = P.folder ? "Every song in the folder, in the best order"
      : `Target length: ${fmtLen((m + b) * 60)} (${m} min + ${b} min buffer), counting ${play}`;
  };
  if ([...$("#b-play").options].some((o) => o.value === pageChoices.setPlay)) $("#b-play").value = pageChoices.setPlay;
  $("#b-min").oninput = updTarget; $("#b-buf").oninput = updTarget;
  $("#b-play").onchange = () => { remember("setPlay", $("#b-play").value); updTarget(); };
  updTarget();

  // ▲▼ next to Length: 1 minute per click; hold to keep changing (speeds up after a moment)
  const minInput = $("#b-min");
  const stepMinutes = (d) => {
    const v = Math.min(+minInput.max, Math.max(+minInput.min, (+minInput.value || 60) + d));
    minInput.value = v; updTarget();
  };
  document.querySelectorAll(".stepper [data-step]").forEach((btn) => {
    let hold, rep, n = 0;
    const stop = () => { clearTimeout(hold); clearInterval(rep); n = 0; };
    btn.addEventListener("mousedown", (e) => {
      e.preventDefault();
      const d = +btn.dataset.step;
      stepMinutes(d);
      hold = setTimeout(() => { rep = setInterval(() => { n++; stepMinutes(n > 15 ? d * 5 : d); }, 90); }, 400);
    });
    ["mouseup", "mouseleave"].forEach((ev) => btn.addEventListener(ev, stop));
    btn.addEventListener("click", (e) => { if (e.detail === 0) stepMinutes(+btn.dataset.step); });   // 0: Space / Return, not the mouse
  });
  minInput.addEventListener("keydown", (e) => {   // ↑/↓ keys also step by 1 (Shift: by 5)
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault(); stepMinutes((e.key === "ArrowUp" ? 1 : -1) * (e.shiftKey ? 5 : 1));
    }
  });
  // Downloads ↔ rekordbox: the ends are strict ("Only …"), in between is the share of each.
  function updShare() {
    const v = +$("#b-share").value;
    $("#b-share-v").textContent = v === 0 ? "Only your downloads" : v === 100 ? "Only rekordbox"
      : `${100 - v}% downloads · ${v}% rekordbox`;
  }
  $("#b-share").oninput = updShare;
  updShare();

  // Energy: an optional middle value and a range, e.g. 6 ± 2 keeps the set between 4 and 8, mostly around 6.
  const fmtE = (x) => String(Math.round(x * 10) / 10);
  function updEnergy() {
    const on = $("#b-en").checked, mid = +$("#b-emid").value, r = +$("#b-espan").value;
    const lo = Math.max(1, mid - r), hi = Math.min(10, mid + r);
    $("#b-emid-v").textContent = fmtE(mid);
    $("#b-espan-v").textContent = fmtE(r);
    $("#b-en-ctl").classList.toggle("off", !on);
    $("#b-emid").disabled = $("#b-espan").disabled = !on;
    $("#b-en-strip").innerHTML = Array.from({ length: 10 }, (_, i) => {
      const lv = i + 1, inside = !on || (lv >= lo && lv <= hi);
      return `<i class="e-${band(lv)[1]}${inside ? "" : " out"}${on && Math.round(mid) === lv ? " mid" : ""}">${lv}</i>`;
    }).join("");
    $("#b-en-sum").textContent = on ? `Keeps the set between ${fmtE(lo)} and ${fmtE(hi)}, mostly around ${fmtE(mid)}.`
                                    : "Off: the energy follows the set type.";
  }
  ["#b-en", "#b-emid", "#b-espan"].forEach((s) => { $(s).oninput = updEnergy; $(s).onchange = updEnergy; });
  updEnergy();

  function request() {
    return {
      set_type: $("#b-type").value, description: $("#b-desc").value, minutes: +$("#b-min").value || 60,
      buffer: +$("#b-buf").value, play: $("#b-play").value, genres: [...P.genres], exclude_genres: [...P.noGenres],
      strict_genres: P.genres.size > 0 && $("#b-strict").checked,
      bpm_min: +$("#b-bpm1").value || null, bpm_max: +$("#b-bpm2").value || null,
      include_downloads: true, include_library: +$("#b-share").value > 0 || !!P.folder, only_on_disk: $("#b-disk").checked,
      ...(P.folder ? { folder: P.folder } : {}),
      keys: [...P.keys], exclude_keys: [...P.noKeys],
      days: +$("#m-days").value || null, exclude: P.exclude, seed: P.seed, library_share: +$("#b-share").value,
      ...($("#b-en").checked ? { energy_mid: +$("#b-emid").value, energy_range: +$("#b-espan").value } : {}),
    };
  }

  // ---- build from: your downloads + rekordbox, or every song in one folder
  function showFrom() {
    $("#b-from").innerHTML = `<option value="">Your downloads + rekordbox</option>${
      P.folder ? `<option value="${esc(P.folder)}">Folder: ${esc(P.folder.split("/").pop())}</option>` : ""}<option value="pick">Choose a folder…</option>`;
    $("#b-from").value = P.folder || "";
    for (const id of ["#b-min", "#b-share"]) $(id).disabled = !!P.folder;   // a folder set is the whole folder
    updTarget();
    moreSummary();
  }
  P.folder = pageChoices.setFolder || null;
  $("#b-from").onchange = async (e) => {
    if (e.target.value === "pick") {
      const r = await api("/api/grid/choose-folder", {}).catch(() => ({ cancelled: true }));
      if (!r.cancelled && r.folder) P.folder = r.folder.path;
    } else P.folder = e.target.value || null;
    saveFrom();
  };
  function saveFrom() {
    remember("setFolder", P.folder || "");
    showFrom();
  }
  showFrom();
  window.C9Sets = { fromFolder(path) {              // Analyze & Prep: Build from a specific folder
    P.folder = path; saveFrom();
    $("#t-playlists").click();
    $("#b-go").focus({ preventScroll: true }); $("#b-go").click();
    $("#set-result").scrollIntoView({ block: "center" });
  },
  undo: () => undoEdit(), redo: () => redoEdit(), get canUndo() { return !!P.undo.length; }, get canRedo() { return !!P.redo.length; },
  library: (what) => loadLibrary(`/api/library/${what}`, {}) };
  renderKeys();

  async function buildSet(last) {             // last: what an earlier build of this folder was waiting for
    const byKeys = document.activeElement === $("#b-go"), say = (t) => { $("#b-said").textContent = t; };
    say("");
    $("#b-go").disabled = true; $("#b-go").textContent = "Building…";
    stopPreview();
    P.previewError = null;
    P.wait = null;
    try {
      P.set = await api("/api/sets/build", { ...request(), ...(last ? { folder: last.folder, include_library: true } : {}) });
      const left = P.set.folder?.analyzing;
      if (left && !(last && left >= last.left)) { P.wait = { left, folder: P.set.folder.path }; loadMusic(); }   // no fewer than last time: those can't be read
      P.ideas = P.set.suggestions || []; P.openIdeas = new Set(); P.setName = null; P.undo = []; P.redo = []; P.note = null; P.focusUid = null;
      renderSet();
      const again = P.added.filter((u) => !uidsNow().includes(u));      // Rebuild keeps the songs you added
      if (again.length && P.set.tracks.length) { await reorder(uidsNow(), { add: again }); P.undo = []; P.redo = []; renderSet(); }
      const n = P.set.tracks.length;
      say(n && !P.wait ? `Set ready, ${n} track${n === 1 ? "" : "s"}.` : ($("#set-result .wait") || $("#set-result")).textContent.trim());
    }
    catch (e) { $("#set-result").innerHTML = `<div class="setcard"><span class="t-err">${esc(e.message)}</span></div>`; say(e.message); }
    finally {
      $("#b-go").disabled = false; $("#b-go").textContent = "Build set";
      if (byKeys && document.activeElement === document.body) $("#b-go").focus({ preventScroll: true });
    }
  }

  // ------------------------------------------------- editing the set by hand
  // After a drag, an added idea or a removed track, the server works out the new start times,
  // "Mix in" notes and stats. Export uses this order.
  const uidsNow = () => P.set.tracks.map((t) => t.uid);
  // Undo puts back the order, the ideas and which tracks Rebuild leaves out.
  async function reorder(uids, { ideas = P.ideas, exclude = P.exclude, added = P.added, add = [], focus = null, from = null, to = null } = {}) {
    if (P.editing) return;                  // one edit at a time: a second would start from the old order
    P.editing = true;
    const set = P.set, before = { uids: uidsNow(), ideas: P.ideas, exclude: P.exclude, added: P.added };
    try {
      const r = await api("/api/sets/order", { uids, ...(add.length ? { add, spec: set.spec } : {}) });
      if (P.set !== set) return;            // a new set was built meanwhile
      if (add.length && !r.added.length) { P.note = { text: "That song is already in the set." }; renderSet(); return; }
      if (from) { from.pop(); to.push(before); } else { P.undo.push(before); P.redo = []; }
      Object.assign(P, { ideas, exclude, added, focusUid: focus, note: null });
      if (add.length) addedNote(r);
      Object.assign(set, { tracks: r.tracks, total: r.total, stats: Object.assign(set.stats, r.stats) });
      renderSet();
    } catch (e) { if (P.set === set) $("#s-out").innerHTML = `<div class="exported"><span class="t-err">${esc(e.message)}</span></div>`; }
    finally { P.editing = false; }
  }
  async function takeBack(from, to) {              // undo or redo: how it is now goes on the other pile
    const u = from[from.length - 1];
    if (!u) return;
    await reorder(u.uids, { ideas: u.ideas, exclude: u.exclude, added: u.added, from, to });
    ($("#s-undo") || $("#s-export"))?.focus({ preventScroll: true });
  }
  const undoEdit = () => takeBack(P.undo, P.redo), redoEdit = () => takeBack(P.redo, P.undo);
  function moveTrack(uid, toUid, before) {
    const u = uidsNow().filter((x) => x !== uid), i = u.indexOf(toUid);
    if (i < 0) return;
    u.splice(before ? i : i + 1, 0, uid);
    if (u.join("|") !== uidsNow().join("|")) reorder(u, { focus: uid });
  }

  // ---- add any song: a search of your downloads and rekordbox library
  function addedNote(r) {
    const uid = r.added[0], i = r.tracks.findIndex((t) => t.uid === uid);
    P.note = r.added.length > 1 ? { text: `Added your ${r.added.length} songs where they mix best.` }
      : { uid, text: `Added “${r.tracks[i].title}” as track ${i + 1}, where it mixes best. Drag it to move it.` };
  }
  const addSong = (uid) => reorder(uidsNow(), { add: [uid], added: [...P.added.filter((x) => x !== uid), uid],
    exclude: P.exclude.filter((x) => x !== uid), ideas: P.ideas.filter((x) => x.track.uid !== uid) });
  let addT, addSeq = 0;
  function renderFound() {
    const box = $("#s-found"); if (!box) return;
    const f = P.found, inSet = new Set(uidsNow());
    box.innerHTML = !f ? "" : f.error ? `<div class="t-err">${esc(f.error)}</div>` : f.results.map((t) => `<div class="in-res add-res">
        <span class="nm"><b>${esc(t.title)}</b> <span class="ta">${esc(t.artist || "")}</span></span>
        <span class="num ta">${bpmOf(t)} BPM · ${esc(t.camelot || t.key || "no key")} · ${fmtTime(t.duration)}</span>
        <span class="src ${t.source}">${t.source === "download" ? "Download" : "rekordbox"}</span>
        ${inSet.has(t.uid) ? `<span class="ta">In the set</span>` : `<button class="small" data-pick-song="${esc(t.uid)}" aria-label="Add ${esc(t.title)}">Add</button>`}
        ${t.on_disk ? "" : `<span class="warnx">File not found on this Mac or connected drives</span>`}</div>`).join("")
      || `<div class="hint">Nothing in your downloads or rekordbox library matches “${esc(P.addQ)}”.</div>`;
    if (f && f.total > f.results?.length) box.insertAdjacentHTML("beforeend", `<div class="hint">The first ${f.results.length} of ${f.total}. Type more to narrow it down.</div>`);
  }
  async function findSongs() {
    const q = P.addQ.trim(), my = ++addSeq;
    if (!q) P.found = null;
    else {
      const r = await api("/api/sets/search?q=" + encodeURIComponent(q)).catch((e) => ({ error: e.message }));
      if (my !== addSeq) return;
      P.found = r;
    }
    renderFound();
  }

  // Ideas: a track to lift the energy and one to bring it down, for spots through the set.
  const ideaHTML = (x) => {
    const t = x.track, up = x.kind === "up";
    return `<div class="idea ${x.kind}">
      <div class="idea-head"><span class="idea-kind">${up ? "↑ More energy" : "↓ Slow it down"}</span>
        <button class="primary small" data-add="${esc(t.uid)}">Add here</button></div>
      <div class="tt">${playBtn(t)}${esc(t.title)}</div>
      <div class="ta idea-facts">${esc(t.artist || "")} · ${fmtTime(t.duration)} · <span class="num">${t.bpm.toFixed(0)} BPM</span> ·
        ${keyCell(t)} · ${ebar(t.energy)}${t.energy_estimated ? " est." : ""}
        <span class="src ${t.origin || t.source}">${fromTxt(t)}</span></div>
      <ul class="idea-why">${x.why.map((w) => `<li>${esc(w)}</li>`).join("")}</ul></div>`;
  };
  function gapRow(uid) {
    const xs = P.ideas.filter((x) => x.after === uid);
    if (!xs.length) return "";
    const open = P.openIdeas.has(uid);
    const sum = xs.map((x) => x.kind === "up" ? `↑ lift to ${Number(x.track.energy).toFixed(0)}`
                                              : `↓ breather at ${Number(x.track.energy).toFixed(0)}`).join(" · ");
    return `<tr class="gap"><td colspan="12">
      <button class="link idea-toggle" data-ideas="${esc(uid)}" aria-expanded="${open}">${open ? "▾" : "▸"} Ideas for here: ${sum}</button>
      ${open ? `<div class="ideas">${xs.map(ideaHTML).join("")}</div>` : ""}</td></tr>`;
  }
  $("#b-go").onclick = () => { P.exclude = []; P.added = []; P.seed = Math.floor(Math.random() * 1e6); buildSet(); };

  function keyRules(s, tracks) {
    if (!s.keys?.length && !s.exclude_keys?.length) return "";
    const bad = tracks.filter((t) => s.exclude_keys.includes(t.camelot) || (s.keys.length && !s.keys.includes(t.camelot))).length;
    return `<span>Keys <b>${s.keys.length ? byWheel(s.keys) : "any"}</b>${s.exclude_keys.length ? ` without <b>${byWheel(s.exclude_keys)}</b>` : ""} ${
      bad ? `<span class="warnx">(${bad} track${bad > 1 ? "s" : ""} outside)</span>` : '<span class="ok-txt">✓</span>'}</span>`;
  }

  // "Only Tech House · leaving out Hip Hop, Trap ✓", checked against the tracks actually in the set.
  function genreRules(s, tracks) {
    const ex = s.exclude_genres || [], strict = s.strict_genres;
    if (!ex.length && !strict) return "";
    const low = (g) => String(g || "").toLowerCase();
    const picked = new Set(s.genres.map(low)), out = new Set(ex.map(low));
    const bad = tracks.filter((t) => out.has(low(t.genre)) || (strict && !picked.has(low(t.genre))));
    const parts = [strict ? `Only <b>${esc(s.genres.join(", "))}</b>` : "", ex.length ? `leaving out <b>${esc(ex.join(", "))}</b>` : ""].filter(Boolean);
    return `<span>${parts.join(" · ")} ${bad.length ? `<span class="warnx">(${bad.length} track${bad.length > 1 ? "s" : ""} outside)</span>` : '<span class="ok-txt">✓</span>'}</span>`;
  }

  function defaultName() {
    const s = P.set.spec;
    if (P.set.folder) return `Cloud9 · ${P.set.folder.name} · ${s.label}`;
    return `Cloud9 · ${s.label}${s.genres.length ? " · " + s.genres.join(", ") : ""} · ${s.minutes} min`;
  }

  // "plays about 2:10 of 4:20" when only part of the song counts toward the set's length
  const playedOf = (t) => t.play && t.duration && t.play < t.duration - 5
    ? `<span title="Counted toward the set's length">plays ~${fmtTime(t.play)}</span> of ${fmtTime(t.duration)}` : fmtTime(t.duration);

  const waitText = () => `<span id="s-wait">${P.wait.now ?? P.wait.left}</span> left`;
  // A folder set's own songs say Folder, wherever the folder is.
  const fromTxt = (t) => (t.origin || t.source) !== "download" ? "rekordbox"
    : P.set.folder && t.path?.startsWith(P.set.folder.path + "/") ? "Folder" : "Download";

  function renderSet() {
    const r = P.set, s = r.spec, st = r.stats;
    if (!r.tracks.length && r.folder && (P.wait || r.folder.failed + r.folder.analyzing === r.folder.songs)) {
      const f = r.folder, name = `<b>${esc(f.name)}</b>`;
      $("#set-result").innerHTML = `<div class="setcard">${P.wait ? `<span class="wait">Analyzing the songs in ${name}: ${waitText()}. Your set shows up here when they're done.</span>`
        : f.songs ? `None of the songs in ${name} could be read.` : `There are no songs in ${name}.`}</div>`;
      return;
    }
    if (!r.tracks.length) {
      const none = !P.music.length && !P.lib?.loaded;
      $("#set-result").innerHTML = `<div class="setcard"><b>${none ? "No music to build from yet." : "No tracks fit."}</b> <span class="hint">${none
        ? "Download some songs, or open rekordbox once and press Refresh above." : "Try another genre, more keys, or a wider BPM or energy range."}</span></div>`;
      return;
    }
    const inWindow = r.folder || (r.total >= s.target_min * 60 && r.total <= s.target_max * 60);   // a folder set has no target
    const inFolder = r.tracks.filter((t) => fromTxt(t) === "Folder").length;
    const spots = [...new Set(P.ideas.map((x) => x.after))];
    const ideaMin = Math.round(spots.reduce((n, u) => n + Math.max(...P.ideas.filter((x) => x.after === u).map((x) => x.track.play || x.track.duration)), 0) / 60);
    const allOpen = spots.length && spots.every((u) => P.openIdeas.has(u));
    $("#set-result").innerHTML = `<div class="setcard">
      <div class="sethead"><h3>${esc(s.label)}${s.genres.length ? " · " + esc(s.genres.join(", ")) : ""}</h3>
        <div class="spacer"></div>
        <input id="s-name" aria-label="Set name" value="${esc(P.setName ?? defaultName())}">
        <button id="s-again">Rebuild</button>
        <button class="primary" id="s-export">Export rekordbox playlist</button>
        <button id="s-serato" title="A crate in Serato DJ, in this order (quit Serato first)">Send to Serato</button></div>
      <div id="s-out" role="status" aria-atomic="false"></div>
      <div class="stats">
        <span title="The time you'll play, counting only the part of each song you use">Length <b>${fmtLen(r.total)}</b> ${inWindow ? "✓" : `<span class="warnx">(target ${s.target_min}–${s.target_max} min)</span>`}${
          st.music && st.music > r.total + 60 ? ` <span class="ta">from ${fmtLen(st.music)} of music</span>` : ""}</span>
        <span><b>${r.tracks.length}</b> tracks · ${r.folder ? `<b>${inFolder}</b> from the folder · ` : ""}${
          r.folder && st.downloads === inFolder ? "" : `<b>${st.downloads - inFolder}</b> from downloads · `}<b>${st.library}</b> from rekordbox</span>
        <span>Harmonic mixes <b>${st.harmonic}/${st.transitions}</b></span>
        ${r.folder ? `<span title="${esc(r.folder.path)}">Folder <b>${esc(r.folder.name)}</b>: ${r.folder.songs} song${r.folder.songs === 1 ? "" : "s"}${
          r.folder.bpm ? ` · BPM <b>${r.folder.bpm[0]}–${r.folder.bpm[1]}</b>, mostly around <b>${r.folder.bpm_mid}</b>` : ""}${
          P.wait ? ` · <span class="warnx wait">Still analyzing, ${waitText()}: they join the set when they're done</span>`
          : r.more ? ` · <span class="warnx">More songs are ready: press Rebuild to include them</span>`
          : r.folder.failed + r.folder.analyzing ? ` · <span class="warnx">${r.folder.failed + r.folder.analyzing} couldn't be read</span>` : ""}${
          r.folder.left_out > 0 ? ` · <span class="warnx">${r.folder.left_out} left out by your genre, key, BPM or energy choices</span>` : ""}</span>`
          : `<span>BPM <b>${s.bpm_range[0]}–${s.bpm_range[1]}</b></span>`}
        ${genreRules(s, r.tracks)}
        ${keyRules(s, r.tracks)}
        ${st.energy_median != null ? `<span>Energy median <b>${fmtE(st.energy_median)}</b> · <b>${fmtE(st.energy_low)}–${fmtE(st.energy_high)}</b>${
          !s.energy ? "" : st.energy_low >= s.energy[0] - 0.5 && st.energy_high <= s.energy[1] + 0.5
            ? ` <span class="ok-txt">within your ${fmtE(s.energy[0])}–${fmtE(s.energy[1])} ✓</span>`
            : ` <span class="warnx">(your range ${fmtE(s.energy[0])}–${fmtE(s.energy[1])})</span>`}</span>` : ""}
        ${st.missing ? `<span class="warnx">${st.missing} file${st.missing > 1 ? "s" : ""} not on this Mac</span>` : ""}
        ${spots.length ? `<span>Ideas: <b>${P.ideas.length}</b> songs for <b>${spots.length}</b> spots (about ${ideaMin} extra min)
          <button class="link" id="s-ideas">${allOpen ? "Hide ideas" : "Show all ideas"}</button></span>` : ""}
      </div>
      <div class="setview">
        <nav class="tabs small" role="tablist" aria-label="Set view">
          <button role="tab" data-view="table" class="${P.view === "table" ? "on" : ""}" aria-selected="${P.view === "table"}">Table</button>
          <button role="tab" data-view="journey" class="${P.view === "journey" ? "on" : ""}" aria-selected="${P.view === "journey"}">Journey</button>
        </nav>
        <span class="hint">${P.view === "journey" ? "Each bubble is a song, higher = more energy. Switch to Table to change the order."
          : "Drag ⋮⋮ to change the order (or click it and use the ↑ ↓ keys). Export follows the order you see."} ▶ plays 30 s from the first drop.</span>
        <span class="spacer"></span>
        ${P.undo.length ? `<button id="s-undo" title="Take back your last change to the set (⌘Z)">Undo</button>` : ""}
        <button id="s-add" aria-expanded="${!!P.adding}" aria-controls="s-adder">${P.adding ? "Close search" : "Add a song"}</button>
      </div>
      <div id="s-adder" class="adder" ${P.adding ? "" : "hidden"}>
        <input id="s-addq" type="search" placeholder="Search your downloads and rekordbox library" aria-label="Search your downloads and rekordbox library" value="${esc(P.addQ || "")}">
        <div id="s-found" class="in-results"></div></div>
      ${P.note ? `<div class="set-note" role="status">${esc(P.note.text)}${
        P.note.uid && P.view === "table" ? ` <button class="link" data-show="${esc(P.note.uid)}">Show it</button>` : ""}</div>` : ""}
      <div id="s-now" class="nowplay" hidden></div>
      ${P.view === "journey" ? journeyHTML() : `
      <table class="tl set"><thead><tr><th></th><th>#</th><th>Start</th><th>Track</th><th></th><th>BPM</th><th>Key</th><th>Energy</th><th class="t-genre">Genre</th><th class="tr">Mix in</th><th class="why">Why it's here</th><th></th></tr></thead><tbody>
      ${r.tracks.map((t, i) => `<tr data-uid="${esc(t.uid)}">
        <td class="grip-cell"><button class="grip" data-grip="${esc(t.uid)}" title="Drag to move (or use the ↑ ↓ keys)" aria-label="Move ${esc(t.title)}">⋮⋮</button></td>
        <td class="num ta">${i + 1}</td><td class="num ta">${fmtTime(t.start)}</td>
        <td><div class="tt">${playBtn(t)}${esc(t.title)}</div><div class="ta">${esc(t.artist || "")} · ${playedOf(t)}</div>
            ${t.on_disk ? (t.moved ? `<div class="ta" title="${esc(t.found_path)}">File moved; found it at its new location</div>` : "")
              : t.incomplete ? `<div class="warnx" title="${esc(t.found_path || t.path)}">File is cut off (an incomplete copy); copy it again</div>`
              : t.cloud_only ? `<div class="warnx" title="${esc(t.found_path || t.path)}">Only in the cloud. Make it available offline, then press Refresh</div>`
              : '<div class="warnx">File not found on this Mac or connected drives</div>'}
            <div class="ta t-mix">${t.transition ? `Mix in: ${esc(t.transition)}` : "Opener"}</div>
            <div class="ta t-why">${esc([t.genre, ...(t.why || [])].filter(Boolean).join(" · "))}</div></td>
        <td><span class="src ${t.origin || t.source}">${fromTxt(t)}</span></td>
        <td class="num">${bpmOf(t)}</td><td class="nw">${keyCell(t)}</td>
        <td class="nw">${ebar(t.energy)}${t.energy_estimated ? '<span class="ta" title="Estimated from BPM and playlist names"> est.</span>' : ""}</td>
        <td class="ta t-genre">${esc(t.genre || "")}</td>
        <td class="tr ${t.transition && t.transition.includes("✓") ? "ok" : ""}">${esc(t.transition || "Opener")}</td>
        <td class="why">${esc((t.why || []).join(" · "))}</td>
        <td><button class="link bare" data-drop="${esc(t.uid)}" title="Remove from the set (Rebuild won't bring it back)" aria-label="Remove ${esc(t.title)} from the set">✕</button></td></tr>${gapRow(t.uid)}`).join("")}
      </tbody></table>`}</div>`;
    showNow();
    renderFound();
    $("#s-add").onclick = () => { P.adding = !P.adding; P.note = null; renderSet(); (P.adding ? $("#s-addq") : $("#s-add")).focus(); };
    $("#s-addq").oninput = (e) => { P.addQ = e.target.value; clearTimeout(addT); addT = setTimeout(findSongs, 200); };
    $("#s-addq").onkeydown = (e) => { if (e.key === "Escape") $("#s-add").click(); };
    $("#s-name").oninput = (e) => { P.setName = e.target.value; };
    const tog = $("#s-ideas");
    if (tog) tog.onclick = () => { spots.forEach((u) => allOpen ? P.openIdeas.delete(u) : P.openIdeas.add(u)); renderSet(); };
    if ($("#s-undo")) $("#s-undo").onclick = undoEdit;
    if (P.focusUid) { document.querySelector(`[data-grip="${CSS.escape(P.focusUid)}"]`)?.focus(); P.focusUid = null; }
    $("#s-again").onclick = () => { P.seed = Math.floor(Math.random() * 1e6); buildSet(); };
    $("#s-serato").onclick = () => sendSerato({ name: $("#s-name").value, uids: P.set.tracks.map((t) => t.uid) }, $("#s-out"));
    $("#s-export").onclick = async () => {
      const res = await api("/api/sets/export", { name: $("#s-name").value, uids: P.set.tracks.map((t) => t.uid),
                                                   history_key: P.set.history_key })
        .catch((e) => ({ error: `Couldn't export this set: ${e.message}` }));
      showExported(res, $("#s-out"), true);
    };
  }
  $("#set-result").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || !P.set) return;
    const { drop, add, ideas, play, view, jidea, pickSong, show } = b.dataset;
    if (pickSong) addSong(pickSong).then(() => $("#s-addq")?.focus({ preventScroll: true }));
    if (show) {
      const g = document.querySelector(`[data-grip="${CSS.escape(show)}"]`);
      g?.closest("tr").scrollIntoView({ block: "center" });
      g?.focus({ preventScroll: true });
    }
    if (play) togglePreview(play);
    if (view && view !== P.view) {
      P.view = view;
      remember("setView", view);
      renderSet();
    }
    if (jidea) {                      // "+2" in the journey: show those ideas in the table
      P.view = "table"; P.openIdeas.add(jidea); renderSet();
      document.querySelector(`#set-result [data-ideas="${CSS.escape(jidea)}"]`)?.scrollIntoView({ block: "center" });
    }
    if (drop) {                       // remove in place (keeps your order); Rebuild leaves it out too
      const u = uidsNow(), i = u.indexOf(drop), prev = u[i - 1];
      reorder(u.filter((x) => x !== drop), { exclude: [...P.exclude, drop], added: P.added.filter((x) => x !== drop), focus: u[i + 1] || prev,
        ideas: P.ideas.map((x) => x.after === drop ? { ...x, after: prev } : x).filter((x) => x.after) });
    }
    if (add) {                        // put the idea right after the track it was picked for
      const x = P.ideas.find((y) => y.track.uid === add), u = uidsNow();
      u.splice(u.indexOf(x.after) + 1, 0, add);
      reorder(u, { ideas: P.ideas.filter((y) => y !== x), focus: add });
    }
    if (ideas) { P.openIdeas.has(ideas) ? P.openIdeas.delete(ideas) : P.openIdeas.add(ideas); renderSet(); }
  });

  // Drag ⋮⋮ to move a track: a copy of the row stays under the pointer, a line shows where it will land.
  let drag = null;
  const clearDrop = () => document.querySelectorAll("#set-result .drop-before, #set-result .drop-after")
    .forEach((x) => x.classList.remove("drop-before", "drop-after"));
  $("#set-result").addEventListener("pointerdown", (e) => {
    const g = e.target.closest("[data-grip]");
    if (!g || e.button !== 0 || drag) return;
    e.preventDefault();
    g.focus({ preventScroll: true });
    drag = { uid: g.dataset.grip, tr: g.closest("tr"), y0: e.clientY, y: e.clientY, target: null };
    g.setPointerCapture(e.pointerId);
  });
  function lift() {                         // after a few pixels, so a click on ⋮⋮ is still just a click
    const box = drag.tr.getBoundingClientRect(), table = drag.tr.closest("table").cloneNode(false), row = drag.tr.cloneNode(true);
    [...row.cells].forEach((c, i) => { c.style.width = `${drag.tr.cells[i].getBoundingClientRect().width}px`; });
    table.append(row);
    table.classList.add("row-ghost");
    table.setAttribute("aria-hidden", "true");
    Object.assign(table.style, { left: `${box.left}px`, width: `${box.width}px`, top: "0" });
    document.body.append(table);
    document.body.classList.add("dragging-set");
    drag.tr.classList.add("dragging");
    Object.assign(drag, { ghost: table, grab: drag.y0 - box.top });
    drag.raf = requestAnimationFrame(follow);
  }
  function follow() {                       // every frame, so holding still at an edge keeps scrolling
    if (!drag) return;
    const dock = $("#gp"), end = dock && !dock.hidden ? dock.getBoundingClientRect().top : innerHeight, edge = 90;
    const top = document.querySelector("#set-result .setview").getBoundingClientRect().bottom;   // the bar that stays in view
    const up = Math.max(top, 0) + edge - drag.y, down = drag.y - (end - edge);
    if (up > 0) window.scrollBy(0, -Math.min(14, 2 + up / 5)); else if (down > 0) window.scrollBy(0, Math.min(14, 2 + down / 5));
    drag.ghost.style.transform = `translateY(${drag.y - drag.grab}px)`;
    const rows = [...document.querySelectorAll("#set-result tr[data-uid]")];
    const next = rows.find((r) => { const b = r.getBoundingClientRect(); return drag.y < b.top + b.height / 2; });
    const over = next || rows[rows.length - 1];
    clearDrop();
    drag.target = { uid: over.dataset.uid, before: !!next };
    if (over !== drag.tr) over.classList.add(next ? "drop-before" : "drop-after");
    drag.raf = requestAnimationFrame(follow);
  }
  $("#set-result").addEventListener("pointermove", (e) => {
    if (!drag) return;
    drag.y = e.clientY;
    if (!drag.ghost && Math.abs(drag.y - drag.y0) > 4) lift();
  });
  const endDrag = (drop) => {
    if (!drag) return;
    const d = drag;
    drag = null;
    cancelAnimationFrame(d.raf);
    d.ghost?.remove();
    clearDrop();
    d.tr.classList.remove("dragging");
    document.body.classList.remove("dragging-set");
    if (drop && d.target && d.target.uid !== d.uid) moveTrack(d.uid, d.target.uid, d.target.before);
  };
  $("#set-result").addEventListener("pointerup", () => endDrag(true));
  $("#set-result").addEventListener("pointercancel", () => endDrag(false));
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && drag) { e.preventDefault(); endDrag(false); } });
  $("#set-result").addEventListener("keydown", (e) => {   // ↑ ↓ on a focused ⋮⋮ moves the track
    const g = e.target.closest("[data-grip]");
    if (!g || !["ArrowUp", "ArrowDown"].includes(e.key)) return;
    e.preventDefault();
    const u = uidsNow(), i = u.indexOf(g.dataset.grip), j = i + (e.key === "ArrowUp" ? -1 : 1);
    if (j < 0 || j >= u.length) return;
    moveTrack(g.dataset.grip, u[j], e.key === "ArrowUp");
  });

  function showExported(r, where, replace) {
    const box = document.createElement("div");
    box.className = "exported";
    box.innerHTML = r.error ? `<span class="t-err">${esc(r.error)}</span>` : `Saved <b>${r.tracks}</b> tracks as a playlist, in two formats:
      <b>${esc(r.m3u.split("/").pop())}</b> and <b>${esc(r.xml.split("/").pop())}</b>
      <button class="link" data-reveal="${esc(r.m3u)}">Show in Finder</button><br>
      To add it in rekordbox, choose <b>File → Import → Import Playlist</b> and pick the .m3u8 file.
      Or use the .xml: in rekordbox Preferences → Advanced → Database, set it as the “rekordbox xml” file, then right-click the playlist under <b>rekordbox xml</b> in the tree and import it.
      ${r.missing ? `<br><span class="warnx">${r.missing} track${r.missing > 1 ? "s aren't" : " isn't"} on this Mac. rekordbox will show ${r.missing > 1 ? "them" : "it"} as missing until you re-export your library or relocate the files.</span>` : ""}`;
    box.querySelector("[data-reveal]")?.addEventListener("click", (e) => api("/api/open", { path: e.target.dataset.reveal }));
    if (replace) { where.innerHTML = ""; }
    where.appendChild(box);
  }
})();
