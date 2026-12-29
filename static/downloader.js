// Download tab: paste links, watch each track download, and the "Didn't download" column (with where to
// get locked tracks). Cloud Catch reuses whereHTML and onToggle from here.
// The line under the link box. A plain line is a problem; "note" is a caution, "ok" is good news.
function say(text, kind = "") { $("#msg").className = "msg " + kind; $("#msg").textContent = text; }
const LABEL = { queued: "Queued", starting: "Starting…", downloading: "Downloading", converting: "Converting to MP3…",
                done: "Done", skipped: "Already in folder", error: "Failed", locked: "Locked",
                searching: "Searching YouTube…", waiting: "Waiting for the site's limit…",
                resolving: "Reading link…", cancelled: "Cancelled" };
const GROUPS = [
  ["verified", "✓ Exact match found", "v"],
  ["buy", "From the label / uploader", ""],
  ["free", "Free downloads", ""],
  ["pool", "DJ record pools (subscription)", ""],
  ["search", "Store searches", ""],
  ["link", "Other links", ""],
];
// Lists that redraw while work runs (here and in Analyze). Only what changed is touched, so the focus, selected text and
// opened details stay. An item carries data-k. When the focused button goes, its item takes the focus, or the nearest
// item left: never another button, so a second Return can't press something you didn't choose.
const sameNode = (a, b) => a.nodeName === b.nodeName && (a.nodeType !== 1 || (a.dataset.k === b.dataset.k
  && (a.nodeName === "BUTTON" ? JSON.stringify({ ...a.dataset }) === JSON.stringify({ ...b.dataset })
    : a.nodeName === "A" ? a.getAttribute("href") === b.getAttribute("href")
    : (a.getAttribute("class") || "").split(" ")[0] === (b.getAttribute("class") || "").split(" ")[0])));
const KEPT = ["open", "tabindex"];      // set by the person or by redraw, never by the new markup
function patch(old, now) {
  let at = old.firstChild;
  for (const n of [...now.childNodes]) {
    let o = at;
    while (o && !sameNode(o, n)) o = n.nodeType === 1 ? o.nextSibling : null;   // text only pairs with what is right here
    if (!o) { old.insertBefore(n, at); continue; }
    while (at !== o) { const gone = at; at = at.nextSibling; gone.remove(); }
    at = o.nextSibling;
    if (o.nodeType !== 1) { if (o.data !== n.data) o.data = n.data; continue; }
    for (const { name } of [...o.attributes]) if (!n.hasAttribute(name) && !KEPT.includes(name)) o.removeAttribute(name);
    for (const { name, value } of [...n.attributes]) if (o.getAttribute(name) !== value && !KEPT.includes(name)) o.setAttribute(name, value);
    patch(o, n);
  }
  while (at) { const gone = at; at = at.nextSibling; gone.remove(); }
}
function land(el) { el.tabIndex = -1; el.focus({ preventScroll: true }); }
function redraw(list, html) {
  const had = document.activeElement, held = list.contains(had);
  const items = held ? [...list.querySelectorAll("[data-k]")] : [], i = items.indexOf(had.closest("[data-k]"));
  const next = document.createElement("template");
  next.innerHTML = html;
  patch(list, next.content);
  if (!held || (list.contains(had) && !had.disabled)) return;
  land([...items.slice(Math.max(i, 0)), ...items.slice(0, Math.max(i, 0)).reverse()].find((x) => x.isConnected) || list);
}
// A button at work: looks off and does nothing, but keeps the focus, which disabled would drop.
const busy = (b) => b.setAttribute("aria-disabled", "true");
const isBusy = (b) => b.getAttribute("aria-disabled") === "true";

const openWhere = new Set();   // keep "where to get it" lists open across refreshes
let lastJSON = "";

function fmtSpeed(b) { if (!b) return ""; const k = b / 1024; return k > 1024 ? (k/1024).toFixed(1)+" MB/s" : k.toFixed(0)+" KB/s"; }

function whereHTML(t) {
  const s = t.sources;
  if (!s) return `<div class="where"><span class="n">Looking up where to get it…</span></div>`;
  const li = (x) => isWeb(x.url) ? `<li><a href="${esc(x.url)}" target="_blank" rel="noopener noreferrer">${esc(x.label)}</a>`
    + (x.note && x.note !== "Search" ? ` <span class="n">· ${esc(x.note)}</span>` : "") + `</li>` : "";
  const body = GROUPS.map(([kind, title, cls]) => {
    const xs = s.sources.filter((x) => x.kind === kind);
    return xs.length ? `<h4 class="${cls}">${title}</h4><ul>${xs.map(li).join("")}</ul>` : "";
  }).join("");
  const exact = s.sources.filter((x) => x.kind === "verified").length;
  const direct = s.sources.filter((x) => ["buy", "free"].includes(x.kind)).length;
  const sum = exact ? ` (✓ ${exact} exact match${exact > 1 ? "es" : ""})` : direct ? ` (${direct} direct link${direct > 1 ? "s" : ""})` : "";
  return `<details class="where" data-where="${t.id}" ${openWhere.has(t.id) ? "open" : ""}>
    <summary>Where to get it${sum}</summary>${body}</details>`;
}

// Official release info the label attached (label, catalog #, ISRC...).
function factsHTML(t) {
  const f = (t.sources || {}).facts;
  if (!f) return "";
  const parts = [["Label", f.label], ["Release", f.album && (f.album + (f.year ? ` (${f.year})` : ""))],
                 ["Cat #", f.catalog], ["ISRC", f.isrc], ["UPC", f.upc]].filter(([, v]) => v);
  return parts.length ? `<div class="facts">${parts.map(([k, v]) => `${k}: <b>${esc(v)}</b>`).join(" · ")}</div>` : "";
}

const isWeb = (u) => /^https?:\/\//i.test(u || "");
// "Original link" row: reopen or copy the song's page if it didn't download.
function linkRow(url, cls = "t-link") {
  if (!isWeb(url)) return "";
  return `<div class="${cls}"><span>Original link:</span>
    <a href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="${esc(url)}">${esc(url)}</a>
    <button class="link" data-copy="${esc(url)}">Copy</button></div>`;
}

const fmtDur = (sec) => { sec = Math.round(sec || 0); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), x = sec % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(x).padStart(2, "0")}` : `${m}:${String(x).padStart(2, "0")}`; };

// Artist · length · BPM · key (Camelot + name) under each track
function metaHTML(t) {
  const m = t.meta || {};
  const bits = [];
  if (m.artist) bits.push(`<span class="md-artist" title="Artist">${esc(m.artist)}</span>`);
  if (m.duration) bits.push(`<span class="md" title="Length">⏱ ${fmtDur(m.duration)}</span>`);
  if (m.bpm) bits.push(`<span class="md" title="Tempo"><b>${Math.round(m.bpm)}</b> BPM</span>`);
  if (m.camelot || m.key) bits.push(`<span class="md key" title="Key: Camelot / musical">${m.camelot ? `<b class="cam">${esc(m.camelot)}</b>` : ""}${m.key ? `<span class="kn">${esc(m.key)}</span>` : ""}</span>`);
  if (!m.bpm && m.analyzing) bits.push(`<span class="md muted">Analyzing BPM &amp; key…</span>`);
  if (m.lyrics) bits.push(lyricsBadge(m.lyrics));
  return bits.length ? `<div class="t-md">${bits.join("")}</div>` : "";
}

function trackHTML(t, fmt) {
  let meta = LABEL[t.status] || t.status;
  if (t.status === "downloading") meta = `${t.progress.toFixed(0)}% · ${fmtSpeed(t.speed)}${t.eta ? " · " + t.eta + "s" : ""}`;
  if (t.status === "converting" && fmt === "original") meta = "Tagging…";
  const tierBest = t.source_tier && t.source_tier !== "Standard stream";
  const tier = t.source_tier ? `<span class="tier ${tierBest ? "best" : ""}">${esc(t.source_tier)}</span>` : "";
  const src = t.source_kbps ? `<span class="t-src"> · ${esc(t.source_codec || "")} ${t.source_kbps} kbps</span>` : "";
  const actions = ["error", "locked", "cancelled"].includes(t.status) ? ` <button class="link" data-retry="${t.id}">Retry</button>`
                : ["queued", "starting", "downloading", "waiting", "searching"].includes(t.status)
                  ? ` <button class="link" data-cancel-track="${t.id}" title="Stop this song. Songs already finished stay.">Cancel</button>`
                : (["done","skipped"].includes(t.status) && t.file) ? ` <button class="link" data-reveal="${esc(t.file)}">Show in Finder</button>` : "";
  return `<div class="track" data-k="${t.id}" role="group" aria-label="${esc(t.title)}">
    <div class="t-title" title="${esc(t.url)}">${esc(t.title)}${tier}${src}</div>
    <div class="t-meta ${t.status}">${esc(meta)}${actions}</div>
    ${metaHTML(t)}
    <div class="bar ${t.status}"><i style="width:${t.progress}%"></i></div>
    ${t.note ? `<div class="t-note">${esc(t.note)}</div>` : ""}
    ${t.via && isWeb(t.via.url) ? `<div class="t-via">Downloaded from: <a href="${esc(t.via.url)}" target="_blank" rel="noopener noreferrer">${esc(t.via.label)} ↗</a></div>` : ""}
    ${t.error && t.status !== "skipped" ? `<div class="t-err ${t.status}">${esc(t.error)}</div>` : ""}
  </div>`;
}

const MISSED = ["error", "locked"];

// A card in the "Didn't download" column.
function missHTML(t, jobTitle) {
  return `<div class="miss ${t.status}" data-k="${t.id}" role="group" aria-label="${esc(t.title)}">
    <div class="m-title" title="${esc(t.title)}">${esc(t.title)}</div>
    <div class="t-meta ${t.status}">${t.status === "locked" ? "Locked" : "Failed"}
      <button class="link" data-retry="${t.id}">Retry</button></div>
    ${jobTitle && jobTitle !== t.title ? `<div class="m-from">from ${esc(jobTitle)}</div>` : ""}
    ${t.error ? `<div class="t-err ${t.status}">${esc(t.error)}</div>` : ""}
    ${t.note ? `<div class="t-note">${esc(t.note)}</div>` : ""}
    ${linkRow(t.page_url || t.url)}
    ${t.status === "locked" ? factsHTML(t) + whereHTML(t) : ""}
  </div>`;
}

// A link that couldn't be read at all (deleted, private, typo...).
function jobMissHTML(j) {
  return `<div class="miss error" data-k="${j.id}" role="group" aria-label="${esc(j.title)}">
    <div class="m-title" title="${esc(j.url)}">${esc(j.title)}</div>
    <div class="t-meta error">Failed
      <button class="link" data-retry="${j.id}">Retry</button></div>
    <div class="t-err">${esc(j.error)}</div>
    ${linkRow(j.url)}
  </div>`;
}

// "Saving to" picker: today's dated folder, a new one, an earlier one, or the main folder.
let destJSON = "";
function renderDest(d) {
  const sel = $("#dest"), j = JSON.stringify(d || null);
  if (!d || j === destJSON || document.activeElement === sel) return;   // don't rebuild it while it's open
  destJSON = j;
  sel.innerHTML = d.options.map((o) => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join("");
  sel.value = d.selected;
}
$("#dest").onchange = async (e) => {
  e.target.blur();
  try { renderDest(await api("/api/session", { dest: e.target.value })); }
  catch (err) { say(err.message); destJSON = ""; }
};

// SoundCloud / YouTube request limits: paused (with a countdown) or pacing a long playlist.
function limitsHTML(ls) {
  return (ls || []).map((l) => l.state === "paused"
    ? `<div class="limit"><b>${esc(l.site)} is limiting requests.</b> Downloads from ${esc(l.site)} are paused for
       ${fmtDur(l.seconds)}, then continue on their own at a slower pace. Nothing needs retrying.</div>`
    : `<div class="limit"><b>${esc(l.site)}: pacing a long download.</b> Requests are spread out to stay under
       ${esc(l.site)}'s limit, so every track gets through. It takes longer, but nothing will be cut off.</div>`).join("");
}

function render(data) {
  $("#limits").innerHTML = limitsHTML(data.limits);
  $("#folder").textContent = data.folder;
  if (data.app_version) $("#app-ver").textContent = data.app_version;
  renderDest(data.dest);
  $("#update").title = "yt-dlp " + data.version;
  let ok = 0;
  const missed = [];
  const left = data.jobs.map((j) => {
    const n = j.tracks.length;
    const good = j.tracks.filter((t) => !MISSED.includes(t.status));
    const bad = j.tracks.filter((t) => MISSED.includes(t.status));
    ok += good.filter((t) => ["done", "skipped"].includes(t.status)).length;
    bad.forEach((t) => missed.push(missHTML(t, j.title)));
    if (j.error && !n) { missed.push(jobMissHTML(j)); return ""; }
    // a single song that failed lives only on the right; one still being read shows here as "Reading link…"
    if (!good.length && j.kind !== "playlist" && j.status !== "resolving") return "";
    const done = good.filter((t) => ["done", "skipped"].includes(t.status)).length;
    const pill = j.status === "resolving" ? (j.note ? "Waiting…" : "Reading link…")
      : j.status === "cancelled" ? `Cancelled · ${done}/${n} done` : `${done}/${n} done`;
    const cancel = j.status === "resolving" || (j.kind === "playlist" && j.status === "downloading")
      ? `<button class="link" data-cancel="${j.id}" title="Stops this download. Songs already finished stay.">Cancel</button>` : "";
    return `<div class="card job" data-k="${j.id}" role="group" aria-label="${esc(j.title)}">
      <div class="job-head">
        <div class="job-title">${esc(j.kind === "playlist" ? "▤ " + j.title : j.title)}</div>
        ${cancel}<span class="pill ${j.status === "done" ? "done" : ""}">${pill}</span>
      </div>
      ${good.length ? `<div class="tracks">${good.map((t) => trackHTML(t, j.format)).join("")}</div>` : ""}
      ${bad.length ? `<div class="moved">${bad.length} track${bad.length > 1 ? "s" : ""} in <b>Didn't download</b> →</div>` : ""}
    </div>`;
  }).join("");
  $("#ok-count").textContent = ok;
  $("#miss-count").textContent = missed.length;
  redraw($("#jobs"), left || '<div class="empty">No downloads yet.</div>');
  redraw($("#missed"), missed.join("") || `<div class="empty">${ok ? "Nothing here. Every track downloaded." : "Songs that couldn't download show up here."}</div>`);
  if (!missed.length && document.activeElement === $("#retry-all")) land($("#missed"));
  $("#retry-all").style.display = missed.length ? "" : "none";
}

async function poll() {
  try {
    const data = await api("/api/status");
    const json = JSON.stringify(data);
    if (json !== lastJSON) { lastJSON = json; render(data); }
  } catch (e) { say("Lost connection to the app. Is it still running?"); }
  setTimeout(poll, 1000);
}

// ---- actions
$("#go").onclick = async () => {
  say("");
  const urls = $("#urls").value, format = document.querySelector("input[name=fmt]:checked").value;
  $("#go").disabled = true;
  try { const r = await api("/api/download", { urls, format }); $("#urls").value = ""; if (r.note) say(r.note, "note"); }
  catch (e) { say(e.message); }
  finally { $("#go").disabled = false; }
};
$("#urls").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) $("#go").click(); });
$("#open").onclick = () => api("/api/open", {});
$("#retry-all").onclick = () => api("/api/retry-all", {});
$("#clear").onclick = () => api("/api/clear", {});
$("#update").onclick = async () => {
  $("#update").textContent = "Updating…";
  try {
    const r = await api("/api/update", {});
    say(r.installed === r.running ? `The downloader is already up to date (${r.running}).`
      : `Downloader updated to ${r.installed}. Quit and reopen the app to use it.`, "ok");
  } catch (e) { say("Update failed: " + e.message); }
  $("#update").textContent = "Update downloader";
};
const onClick = (e) => {
  if (isBusy(e.target)) return;
  const r = e.target.dataset.retry, f = e.target.dataset.reveal, c = e.target.dataset.copy, x = e.target.dataset.cancel;
  if (x) { busy(e.target); api("/api/cancel/" + x, {}).catch((err) => { say(err.message); }); }
  const xt = e.target.dataset.cancelTrack;
  if (xt) { busy(e.target); api("/api/cancel-track/" + xt, {}).catch((err) => { say(err.message); }); }
  if (c) api("/api/copy", { text: c }).then(() => {
    e.target.textContent = "Copied"; setTimeout(() => { e.target.textContent = "Copy"; }, 1500);
  });
  if (r) api("/api/retry/" + r, {});
  if (f) api("/api/open", { path: f });
};
const onToggle = (e) => {
  const id = e.target.dataset && e.target.dataset.where;
  if (id) e.target.open ? openWhere.add(id) : openWhere.delete(id);
};
for (const el of [$("#jobs"), $("#missed")]) {
  el.addEventListener("click", onClick);
  el.addEventListener("toggle", onToggle, true);
}
poll();
