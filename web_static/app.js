"use strict";
// Atrinik observer dashboard. Polls a small live slice of /api/state every
// second and the heavy lists less often. The map is drawn_map.js.

const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const clean = v => String(v ?? "").replace(/\[\/?[a-z]+(=[^\]]*)?\]/gi, "");
// The Content-Security-Policy refuses inline style attributes, so rendered
// HTML carries sizes and colours as data attributes and this sets them
// through CSSOM: data-width (percent), data-indent (pixels), data-color (hex).
function applyStyles(root) {
  root.querySelectorAll("[data-width]").forEach(el => { el.style.width = `${el.dataset.width}%`; });
  root.querySelectorAll("[data-indent]").forEach(el => { el.style.paddingLeft = `${el.dataset.indent}px`; });
  root.querySelectorAll("[data-color]").forEach(el => { el.style.color = `#${el.dataset.color}`; });
}

const LIVE_KEYS = "phase,connected,character,stats,level_progress,target,current_action,task,last_task,inventory,inventory_ready,ground,messages,interface,economy,conditions,protections,skills,party,alerts,engine_error";
const SLOW_KEYS = "build,farming_analysis,post_mortems,trends,decisions,actions,quests,quest_journal,navigation_spots,unlocks,key_hunts,equipment,route_blocks,route_learned,dialogue_edges,route_shadow,interpreter,choices,embeddings,internals";
// Server inventory also carries objects the real client keeps out of the bag.
const HIDDEN_TYPES = new Set([29, 43, 105, 114]); // spell, skill, poisoning, force
const CATEGORIES = [
  ["all", "All items", () => true],
  ["equipped", "Equipped", i => i.equipped || i.applied],
  ["weapons", "Weapons & armour", i => [14, 15, 16, 33, 34, 35, 87, 99, 100, 104, 113, 39, 70].includes(i.type)],
  ["consumables", "Food, potions & scrolls", i => [5, 6, 54, 111, 109].includes(i.type)],
  ["missiles", "Missiles", i => i.type === 13],
  ["valuables", "Money & valuables", i => [36, 59, 60, 116, 117].includes(i.type)],
  ["containers", "Containers & keys", i => [21, 122].includes(i.type)],
  ["books", "Books & notes", i => [8, 80, 85].includes(i.type)],
];

let live = {}, slow = {}, selectedTag = null, unreadChat = 0, lastMessageTime = null, lastMessageSig = "";

// ---------- feedback ----------
let toastTimer = 0;
function toast(text, error = false, ms = 3200) {
  const el = $("#toast");
  el.textContent = text;
  el.className = error ? "show error" : "show";
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (el.className = ""), ms);
}
async function post(path, data) {
  const r = await fetch(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(data) });
  const out = await r.json().catch(() => ({}));
  if (!r.ok) throw Error(out.error || r.statusText);
  return out;
}
// Run a request from a button: disable it, show progress, report the outcome.
async function act(button, label, path, data) {
  const original = button ? button.textContent : "";
  if (button) { button.disabled = true; button.textContent = "…"; }
  try {
    await post(path, data);
    toast(label);
    setTimeout(pollLive, 250);
    return true;
  } catch (e) {
    toast(`${label} failed: ${e.message}`, true);
    return false;
  } finally {
    if (button) { button.disabled = false; button.textContent = original; }
  }
}
const task = (button, label, data) => act(button, label, "/api/task", data);

// ---------- face images ----------
const faceUrl = name => (name ? `/api/face/${encodeURIComponent(name)}` : "");

// ---------- header, vitals, automation ----------
function bar(label, value, max, cls) {
  const pct = Math.max(0, Math.min(100, ((+value || 0) / Math.max(1, +max || 1)) * 100));
  const low = cls === "hp" && pct < 30 ? " low" : "";
  return `<div class="vital"><b>${label}</b><div class="bar ${cls}${low}"><i data-width="${pct}"></i><span>${value ?? "—"} / ${max ?? "—"}</span></div></div>`;
}
let lastAlertsSig = "";
function renderAlerts() {
  // The region is aria-live: rewrite it only when the alerts change.
  // An alert's detail (the loop stall's last stack) shows with its text.
  const html = (live.alerts || []).map(a =>
    `<button type="button" class="alert ${esc(a.level)}" data-id="${esc(a.id)}" title="${esc(a.detail ? `${a.text}\n${a.detail}` : a.text)}">${esc(a.text)}</button>`).join("");
  if (html === lastAlertsSig) return;
  lastAlertsSig = html;
  $("#alerts").innerHTML = html;
}
// An alert is cut to one line in the top bar: a tap, click or Enter shows
// its full text (touch screens and keyboards get no tooltip).
$("#alerts").addEventListener("click", e => {
  const alert = e.target.closest(".alert");
  // Long alerts stay long enough to read: 60 ms a character, 3.2 to 15 s.
  if (alert) toast(alert.title, false, Math.min(15000, Math.max(3200, 60 * alert.title.length)));
});
function renderHeader() {
  const s = live.stats || {}, lp = live.level_progress || {}, m = live.map || {};
  const on = live.phase === "playing";
  $("#connection-dot").classList.toggle("on", on);
  $("#connection").textContent = on ? "Playing" : live.phase || "offline";
  $("#character").textContent = live.character || "No character";
  $("#level-chip").textContent = `LV ${s.level ?? "—"}`;
  $("#xp-bar").style.width = `${lp.progress_percent ?? 0}%`;
  $("#xp-text").textContent = lp.next_experience == null ? `${(+lp.experience || 0).toLocaleString()} XP` : `${lp.progress_percent ?? 0}% · ${(+lp.remaining_experience || 0).toLocaleString()} to go`;
  $("#map-name").textContent = clean(m.name) || "No map";
  $("#map-region").textContent = m.region || "";
  // Between left-to-right marks: phones cut the line at its start (CSS
  // direction: rtl), and the marks keep its slashes and brackets in place.
  $("#coords").textContent = m.path ? `\u200e${m.path}  (${m.x}, ${m.y})\u200e` : "—";
}
// The build never changes while the process runs; it arrives with the slow poll.
function renderBuild() {
  const b = slow.build;
  if (!b) return;
  const link = (text, href, title) => href
    ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer" title="${esc(title)}">${esc(text)}</a>`
    : `<span title="${esc(title)}">${esc(text)}</span>`;
  const parts = [];
  if (b.commit) {
    parts.push(link(b.version || "unreleased", b.release_url,
      b.distance ? `${b.distance} commit(s) after ${b.tag}` : (b.tag ? `Release ${b.tag}` : "No release tag")));
    parts.push(link(b.short_commit, b.commit_url, `Commit ${b.commit}`));
  } else {
    parts.push(link("unknown build", "", "Built without Git metadata"));
  }
  if (b.dirty) parts.push('<span class="warn-text" title="Built from a checkout with local changes">modified</span>');
  $("#build").innerHTML = parts.join(" · ");
}
// Farming analyzer: status, the objective she farms for and its ranking.
const rate = v => { v = +v || 0; return v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${Math.round(v / 1e3)}k` : `${Math.round(v)}`; };
// Money is held in copper and shown in the game's coins, largest first:
// coins(768192) is "76g 81s 92c"; coins(v, 2) keeps the two largest coins.
const COIN_LABELS = [[1e8, " amber"], [1e7, " mithril"], [1e6, " jade"], [1e4, "g"], [100, "s"], [1, "c"]];
const coins = (v, limit = COIN_LABELS.length) => {
  v = Math.round(+v || 0);
  const sign = v < 0 ? "-" : "";
  v = Math.abs(v);
  const parts = [];
  for (const [worth, label] of COIN_LABELS) {
    const count = Math.floor(v / worth);
    v -= count * worth;
    if (count && parts.length < limit) parts.push(`${count}${label}`);
  }
  return sign + (parts.join(" ") || "0c");
};
const since = t => { const s = Math.max(0, Date.now() / 1000 - t); return s < 90 ? `${Math.round(s)}s` : s < 5400 ? `${Math.round(s / 60)}m` : `${(s / 3600).toFixed(1)}h`; };
let lastFarmingSig = "";
// The way to a spot from her savebed (analyzer approach danger).
const pct = v => `${Math.round((+v || 0) * 100)}%`;
function approachLine(r, fromBed) {
  if (!r.approach_status || r.approach_status === "disabled") return "";
  const worst = String(r.approach_worst_map || "").replace(/^.*\//, "");
  const text = r.approach_status === "unreachable"
    ? `Approach unknown: no modelled path from ${fromBed ? "her savebed" : "any savebed or town"}`
    : r.approach_status === "origin" ? "Approach: starts at an origin"
    : `Approach ${pct(r.approach_safety_score)} safe${worst ? ` · worst ${esc(worst)} (danger ${Math.round(+r.approach_danger || 0)})` : ""} · ${(r.approach_maps || []).length} maps`;
  return `<small class="${r.approach_risky ? "warn-text" : "muted"}" title="Spot safety ${pct(r.spot_safety_score)} · overall ${pct(r.safety_score)}${r.approach_risky ? " · farmed only when no spot with a safe approach is usable" : ""}">${text}</small>`;
}
// The spot's own safety, seam exposure included (farm_analyzer.seam_adjusted).
function spotLine(r) {
  const seam = +r.seam_casters || +r.seam_aggressive_spawns
    ? ` · seam ${+r.seam_aggressive_spawns || 0} aggressive, ${+r.seam_casters || 0} casters` : "";
  if (!r.spot_risky && !seam) return "";
  return `<small class="${r.spot_risky ? "warn-text" : "muted"}" title="${r.spot_risky ? "One encounter is expected to cost more than her health bar: farmed only when no safe spot is usable" : "Neighbouring maps across a seam"}">Spot ${pct(r.spot_safety_score)} safe · pack ${Math.round(+r.max_aggro_pack || 0)}${seam}</small>`;
}
// Warn only: the analyzer's encounter model (schema 2) for her combat style,
// flagged when farm_analyzer.encounter_warning (below 0.8 encounter safety
// or above a bad pull of 6) names the spot.
function encounterLine(r) {
  if (!(+r.analyzer_schema_version >= 2 && r.encounter_applied === true)) return "";
  const warn = !!r.encounter_warning;
  const reasons = (Array.isArray(r.encounter_reasons) ? r.encounter_reasons : []).map(String).join("\n");
  const title = (warn ? "Warning only: the choice is unchanged\n" : "") + reasons;
  return `<small class="${warn ? "warn-text" : "muted"}" title="${esc(title)}">Encounters (${esc(r.encounter_style || "")}): ${pct(r.encounter_safety)} safe · pack ${(+r.expected_pack || 0).toFixed(1)}, bad pull ${Math.round(+r.worst_pack || 0)}${r.encounter_warning ? ` · ${esc(r.encounter_warning)}` : ""}</small>`;
}
function renderFarming() {
  const fa = slow.farming_analysis;
  if (!fa) return;
  const sig = JSON.stringify([fa.status, fa.objective, fa.selected_objective, fa.objective_override, fa.finished_at, fa.error, fa.running, fa.self_improvement, fa.savebed, fa.farmed_spot && fa.farmed_spot.path]);
  const status = $("#fa-status");
  status.classList.toggle("warn-text", fa.status === "failed" || fa.status === "unsupported");
  status.textContent = fa.running ? "Analyzing…"
    : fa.status === "ready" ? `Updated ${since(fa.finished_at)} ago · ${fa.duration}s run${fa.encounter_error ? ` · encounter run failed: ${fa.encounter_error}` : ""}`
    : fa.status === "failed" ? `Last run failed: ${fa.error}`
    : fa.status === "unsupported" ? `Not analyzed: ${fa.error}`
    : fa.status === "unavailable" ? "Analyzer unavailable" : "Waiting for the first run";
  if (sig === lastFarmingSig) return;
  lastFarmingSig = sig;
  const chosen = fa.selected_objective || fa.objective;
  const p = fa.profile;
  const override = fa.objective_override
    ? `Farming for ${(fa.objectives || {})[fa.objective] || fa.objective} while depleted (${fa.objective_override.points} points); back to ${(fa.objectives || {})[chosen] || chosen} once cured. `
    : `Farming for ${(fa.objectives || {})[chosen] || chosen}. `;
  $("#fa-profile").textContent = override + (p
    ? `Simulating ${p.skill} ${p.skill_level}${p.max_aggro_pack ? ` (≤${p.max_aggro_pack} aggro)` : ''} · ${p.spell_damage > 0 ? `spells only${p.spell ? ` (${p.spell})` : ''}: ${p.spell_damage} ${p.spell_attack}/hit · ${p.cast_delay}s/cast · ${p.mana_cost} of ${p.max_mana} SP${p.mana_reserve ? ` (${p.mana_reserve} kept for heals)` : ''}${p.mana_crystal ? ` + crystal ${p.crystal_charge}/${p.mana_crystal}` : ''} · ${p.mana_regen} SP/s${p.health_regen ? ` · ${p.health_regen} HP/s` : ''}${p.heal_amount ? ` · heal ${p.heal_amount} HP for ${p.heal_cost} SP` : ''}` : `DAM ${p.damage} · WC ${p.weapon_class} · ${p.weapon_speed}s/swing`} · HP ${p.max_health} · AC ${p.armour_class}${p.combat_style ? ` · ${p.combat_style}, heals ${p.healing_per_second} HP/s, speed ${p.speed}` : ""}`
    : "") + (fa.approach_origin ? ` · approach from ${String(fa.approach_origin).replace(/^.*\//, "")}` : "")
    + (fa.spell_model === undefined ? "" : fa.spell_model ? " · analyzer: server spell model" : " · analyzer: legacy caster inputs");
  // Mark the spot autoplay farms; list it first when it ranks below the top five.
  const farmed = fa.farmed_spot;
  const shown = (fa.ranking || []).map((r, i) => [r, i + 1]);
  if (farmed && !shown.some(([r]) => r.path === farmed.path)) shown.unshift([farmed, farmed.rank]);
  $("#fa-ranking").innerHTML = shown.map(([r, rank]) => `
    <div class="spot${(farmed ? r.path === farmed.path : rank === 1) ? " top" : ""}">
      <div class="spot-head"><b>#${rank ?? "?"} ${esc(r.name)}</b>${farmed && r.path === farmed.path ? '<span class="flag">farming</span>' : ""}<span class="flag">${esc(String(r.region || "").replace(/_/g, " "))}</span></div>
      <small>${esc(r.location || (r.map_paths || []).join(", "))}</small>
      <div class="spot-metrics"><span title="Estimated XP per hour">XP ${rate(r.xp_hour)}/h</span><span title="Estimated money per hour">${coins(r.money_hour, 2)}/h</span><span title="Estimated loot drops per hour">Loot ${rate(r.loot_hour)}/h</span><span title="Estimated incoming damage per clear">Danger ${Math.round(+r.danger || 0)}</span></div>
      ${approachLine(r, !!fa.approach_origin)}
      ${spotLine(r)}
      ${encounterLine(r)}
      <small class="muted">${esc((r.monsters || []).slice(0, 5).join(", "))}${(r.monsters || []).length > 5 ? " …" : ""}</small>
    </div>`).join("") || '<span class="muted">No ranking yet.</span>';
  const learning = fa.self_improvement || {};
  const goals = learning.goals || {};
  const goalText = [goals.area_spells ? "area spells for packs" : "",
    goals.offence ? "better weapon and armour" : "", goals.healing ? "more healing" : "",
    ...Object.keys(goals.protection || {}).map(k => `${k} protection`)].filter(Boolean).join(", ");
  const bed = fa.savebed;
  const bedText = bed ? `<small class="muted">Respawns at the savebed on ${esc(bed.map.replace(/^.*\//, ""))} (${bed.x}, ${bed.y}).</small>` : "";
  $("#fa-learning").innerHTML = bedText + ((learning.spots || []).map(s => `
    <div class="spot">
      <div class="spot-head"><b>${esc(s.spot.split("|")[0].replace(/^.*\//, ""))}</b><span class="flag">adaptation ${s.effective_level ?? s.level}/${s.max_level}</span></div>
      ${(s.reviews || []).slice().reverse().map(r => `<small>${new Date(r.time * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })} · ${esc(r.kind)} · <b>${esc(r.cause)}</b>: ${esc(r.detail)}${(r.remedies || []).length ? ` → ${esc(r.remedies.join(", "))}` : ""}</small>`).join("")}
    </div>`).join("") + (goalText ? `<small class="muted">Improvement goals: ${esc(goalText)}</small>` : ""))
    || '<span class="muted">No deaths or emergency recalls to learn from yet.</span>';
}
// Death post-mortems: the minute before each recent death.
let lastDeathsSig = "";
function vitalsChart(pm) {
  const v = pm.vitals || [];
  if (!v.length) return "";
  const t0 = pm.time - 60, w = 240, h = 48;
  // The window is the 60 seconds ending at the death.
  const x = t => Math.max(0, Math.min(w, ((t - t0) / 60) * w)).toFixed(1);
  // Samples are taken only when a vital changes: it holds its value until
  // the next one, and the last until the death, so each trace is drawn as
  // steps (not interpolated) through the death time; one sample is flat.
  const y = (pick, s) => (h - Math.max(0, Math.min(1, pick(s))) * h).toFixed(1);
  const line = (pick, cls) => `<polyline class="${cls}" points="${v.map((s, i) =>
    (i ? `${x(s[0])},${y(pick, v[i - 1])} ` : "") + `${x(s[0])},${y(pick, s)}`).join(" ")} ${x(pm.time)},${y(pick, v[v.length - 1])}"/>`;
  return `<svg class="vitals-chart" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="Health, spell points and food over the last minute">`
    + line(s => s[1] / Math.max(1, s[2]), "hp") + line(s => s[3] / Math.max(1, s[4]), "sp")
    + line(s => s[5] / 1000, "food") + "</svg>";
}
function renderDeaths() {
  const deaths = slow.post_mortems || [];
  // The whole reports: a death's record is rebuilt in place after its
  // post-death window, under the same time.
  const sig = JSON.stringify(deaths);
  if (sig === lastDeathsSig) return;
  lastDeathsSig = sig;
  $("#fa-deaths").innerHTML = deaths.map(d => {
    const when = new Date(d.time * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
    const who = Object.entries(d.attackers || {}).map(([k, n]) => `${esc(k)} ×${n}`).join(", ");
    const types = Object.entries(d.damage_by_type || {}).map(([k, n]) => `${esc(k)} ${n}`).join(", ");
    const last = (d.messages || []).slice(-6).map(m => `<small class="muted">${esc(clean(m[1]))}</small>`).join("");
    // What the bot was doing: its last decisions before the death.
    // The death's own bookkeeping (the death, its depletion points) is not
    // a decision that explains it.
    const did = (d.decisions || []).filter(r => r.action !== "death" && r.action !== "depletion").slice(-4).map(r =>
      `<small>${esc(r.action)}${r.detail ? `: ${esc(r.detail)}` : ""}</small>`).join("");
    return `<div class="spot">
      <div class="spot-head"><b>${when} · ${esc(String(d.map || "").replace(/^.*\//, ""))} (${d.x}, ${d.y})</b><span class="flag">${esc(d.cause)}</span></div>
      <small>${esc(d.detail)}${d.damage_taken ? ` · ${d.damage_taken} damage${types ? ` (${types})` : ""}` : ""}${who ? ` · ${who}` : ""}</small>
      ${vitalsChart(d)}${did}${last}
    </div>`;
  }).join("") || '<span class="muted">No deaths recorded yet.</span>';
}
// Key hunts (web_server key_hunts): each key she hunted and still lacks,
// its carrier, the last try and when the back-off lets her try again.
let lastKeyHuntsSig = "";
const HUNT_FLAGS = { hunting: ["hunting", "flag good"], failed: ["failed", "flag bad"], dropped: ["dropped", "flag warn"], interrupted: ["interrupted", "flag warn"], done: ["key lost since", "flag warn"] };
function renderKeyHunts() {
  const hunts = slow.key_hunts, box = $("#key-hunts");
  if (!box) return;
  // Minutes in the signature keep the "next try" countdown current.
  const sig = JSON.stringify([hunts ?? null, Math.floor(Date.now() / 60000)]);
  if (sig === lastKeyHuntsSig) return;
  lastKeyHuntsSig = sig;
  if (!Array.isArray(hunts)) { box.innerHTML = '<span class="muted">Not available.</span>'; return; }
  const now = Date.now() / 1000;
  box.innerHTML = hunts.map(h => {
    const [label, cls] = HUNT_FLAGS[h.outcome] || [h.outcome || "unknown", "flag"];
    const where = `${esc(String(h.map || "").replace(/^.*\//, ""))}${h.x !== null && h.x !== undefined ? ` (${h.x}, ${h.y})` : ""}`;
    const carrier = `<small title="${esc(h.map)}">Carried by <b>${esc(h.carrier)}</b>${h.level ? ` (level ${h.level})` : ""} on ${where}</small>`;
    let last;
    if (h.outcome === "hunting") {
      last = `<small>Hunting for ${blockSpan(h.elapsed_seconds || 0)} of ${blockSpan(h.total_seconds || 0)}${h.on_map_seconds === null || h.on_map_seconds === undefined ? " · not on its map yet" : ` · ${blockSpan(h.on_map_seconds)} of ${blockSpan(h.max_seconds || 0)} on its map`}</small>`;
    } else {
      const at = h.ended_at || h.started_at;
      last = `<small>Last try ${at ? blockWhen(at) : "unknown"}${h.reason ? `: ${esc(h.reason)}` : h.outcome === "interrupted" ? ": stopped before it ended (a restart or a lost circuit)" : ""}</small>`;
    }
    const careful = h.fallback_at ? `<small class="muted">Walk took the careful route clear at ${blockWhen(h.fallback_at)}</small>` : "";
    const next = h.outcome === "hunting" ? ""
      : h.backed_off ? `<small class="muted">Next try after ${blockWhen(h.next_at)} (in ${blockSpan(h.next_at - now)}, back-off)</small>`
      : '<small class="muted">Next try: due when a ranked spot needs this key (checked every 10 min while she farms)</small>';
    return `<div class="spot">
      <div class="spot-head"><b>${esc(h.key || h.lock)}</b><span>${h.attempts > 1 ? `<span class="flag">${h.attempts} tries</span>` : ""}<span class="${cls}">${esc(label)}</span></span></div>
      <small class="muted">Lock ${esc(h.lock)}</small>
      ${carrier}${last}${careful}${next}
    </div>`;
  }).join("") || '<span class="muted">No key hunts: none was needed yet, or she holds every key she hunted.</span>';
}
// Day-long trends: hourly rates and levels from per-minute samples.
const TREND_SERIES = [
  ["xp_per_hour", "XP per hour", v => rate(v)],
  ["deaths_per_hour", "Deaths per hour", v => `${v}`],
  ["heals_per_hour", "Heals per hour", v => `${v}`],
  ["depletion", "Depletion points", v => `${v}`],
  ["food", "Food", v => `${v}`],
];
function trendLine(points, key) {
  const vals = points.map(p => p[key]).filter(v => v !== null && v !== undefined);
  if (vals.length < 2) return "";
  const t0 = points[0].t, t1 = points[points.length - 1].t || t0 + 1;
  const max = Math.max(1, ...vals), w = 240, h = 32;
  const pts = points.filter(p => p[key] !== null && p[key] !== undefined)
    .map(p => `${(((p.t - t0) / Math.max(1, t1 - t0)) * w).toFixed(1)},${(h - (p[key] / max) * h).toFixed(1)}`).join(" ");
  return `<svg class="trend-chart" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none" role="img" aria-label="${esc(key)} over the last day"><polyline points="${pts}"/></svg>`;
}
let lastTrendsSig = "";
function renderTrends() {
  const points = (slow.trends || {}).points || [];
  // The current minute's values change between buckets.
  const sig = points.length ? `${points.length}:${JSON.stringify(points[points.length - 1])}` : "";
  if (sig === lastTrendsSig) return;
  lastTrendsSig = sig;
  if (points.length < 2) { $("#fa-trends").innerHTML = '<span class="muted">Collecting samples…</span>'; return; }
  const last = points[points.length - 1];
  $("#fa-trends").innerHTML = TREND_SERIES.map(([key, label, fmt]) => {
    const value = last[key];
    return `<div class="trend"><div class="spot-head"><small>${label}</small><b>${value === null || value === undefined ? "–" : esc(fmt(value))}</b></div>${trendLine(points, key)}</div>`;
  }).join("");
}
// Combat build per spot (builds.py): the build she fields and why, its
// gaps, and the best owned set for it.
let lastBuildSig = "";
function renderCombatBuild() {
  const fa = slow.farming_analysis;
  const b = fa && fa.build;
  if (!b) return;
  const sig = JSON.stringify(b);
  if (sig === lastBuildSig) return;
  lastBuildSig = sig;
  const st = b.status;
  const label = k => (b.labels || {})[k] || k;
  const pinned = [["this spot", b.spot_choice], ["every spot", b.every_spot]].filter(([, k]) => k && k !== "auto").map(([where, k]) => `<small class="warn-text">Set for ${where}: ${esc(label(k))} (until the next Start)</small>`).join("");
  if (!st) { $("#build-status").innerHTML = `<span class="muted small">Not farming an analyzer spot.</span>${pinned}`; return; }
  const gaps = Object.entries(st.gaps || {}).map(([k, v]) => `<small class="muted">${esc(label(k))}: ${esc((v || []).join("; "))}</small>`).join("");
  const sug = b.suggestion || {};
  const slots = Object.entries(sug.slots || {}).map(([slot, items]) => `<small>${esc(slot)}: ${(items || []).map(i => `${esc(i.name)} <span class="muted">(${esc(i.where)})</span>`).join(", ")}</small>`).join("");
  $("#build-status").innerHTML = `<div class="spot">
    <div class="spot-head"><b>${esc(label(st.build) || "none")}</b>${st.active && st.active !== st.build ? `<span class="flag">fielding ${esc(label(st.active))}</span>` : ""}</div>
    ${pinned}
    <small class="${st.fallback ? "warn-text" : "muted"}">${esc(st.reason || "")}</small>
    ${st.shortfall ? `<small class="warn-text">Get this build: ${esc(st.shortfall)}</small>` : ""}
    ${st.errand_failed ? `<small class="warn-text">Learn errand failed: ${esc(st.errand_failed)} (Start tries it again)</small>` : ""}
    ${gaps}
    ${slots ? `<small class="muted">Suggested ${esc(sug.label || "")} set (owned):</small>${slots}` : ""}
    ${(sug.consumables || []).length ? `<small class="muted">Stored consumables: ${esc(sug.consumables.join(", "))}</small>` : ""}
  </div>`;
}
function renderVitals() {
  const s = live.stats || {};
  $("#vitals").innerHTML = bar("HP", s.hp, s.maxhp, "hp") + bar("SP", s.sp, s.maxsp, "sp") + bar("Food", s.food, 999, "food");
  applyStyles($("#vitals"));
  const t = live.target;
  $("#target").innerHTML = t && t.id ? `Target: <b>${esc(t.name)}</b> · ${t.hp ?? "?"}% HP${t.combat ? " · fighting" : ""}` : "No target";
}
function renderTask() {
  const t = live.task, last = live.last_task;
  if (t) {
    const steps = t.trace || [];
    const leaf = steps[steps.length - 1];
    const circuit = steps.map(x => x.detail).filter(Boolean)[0];
    $("#task").innerHTML = `${esc(t.name)}<span class="state ${esc(t.status)}">${esc(t.status)}</span>${leaf && leaf !== steps[0] ? `<small>${esc(leaf.name)}</small>` : ""}${circuit ? `<small>${esc(circuit)}</small>` : ""}${t.error ? `<small class="flag bad">${esc(t.error)}</small>` : ""}`;
    $("#trace").innerHTML = steps.map(x => `<div data-indent="${(+x.depth || 0) * 10}">${esc(x.name)} · ${esc(x.status)}${x.error ? ` · ${esc(x.error)}` : ""}${x.detail ? `<br>${esc(x.detail)}` : ""}</div>`).join("");
    applyStyles($("#trace"));
  } else {
    $("#task").innerHTML = `Idle<span class="state idle">no task</span>${last ? `<small>Last: ${esc(last.name)} · ${esc(last.status)}${last.error ? ` · ${esc(last.error)}` : ""}</small>` : ""}`;
    $("#trace").innerHTML = "";
  }
  const a = live.current_action;
  $("#action-now").textContent = a ? `Now: ${a.action} ${a.detail || ""}` : "";
  renderDoing();
}
// ---------- what she does and why, Start, Stop and Go here ----------
// Her task as {what, why, note}: autoplay and Go here say both themselves
// ("what: why", their trace's detail).
function doingNow(t, last, now) {
  const failed = last && String(last.name || "").startsWith("go-here:") && last.status === "failed" && now - (last.ended_at || 0) < 600;
  if (!t) {
    if (last && String(last.error || "").startsWith("stopped by operator")) return { what: "Stopped", why: "she only keeps herself alive until you press Start", note: last.error === "stopped by operator" ? "" : last.error };
    return { what: "Idle", why: `press Start and she plays by herself`, note: last ? `${last.name} ${last.status}${last.error ? `: ${last.error}` : ""}` : "" };
  }
  const detail = String(((t.trace || [])[0] || {}).detail || ""), note = failed ? `Go here ended early: ${last.error}` : "";
  if (/^(autoplay|go-here:)/.test(t.name)) {
    const cut = detail.indexOf(": ");
    return { what: cut < 0 ? detail || "Starting" : detail.slice(0, cut), why: cut < 0 ? "" : detail.slice(cut + 2), note };
  }
  if (t.name.startsWith("reading-trip:")) return { what: `Reading trip to ${t.name.slice(13)}`, why: detail, note };
  return { what: `Not on autoplay: ${t.name}`, why: "press Start and she plays by herself", note };
}
let lastDoingSig = "";
function renderDoing() {
  const d = doingNow(live.task, live.last_task, Date.now() / 1000), sig = JSON.stringify(d);
  if (sig === lastDoingSig) return;
  lastDoingSig = sig;
  const line = document.createElement("span"), what = document.createElement("b"), parts = [line];
  what.textContent = d.what;
  line.append(what, d.why ? `: ${d.why}` : "");
  if (d.note) { const note = document.createElement("small"); note.className = "warn-text"; note.textContent = d.note; parts.push(note); }
  $("#doing").replaceChildren(...parts);
}
// The place typed: a listed one by its name, or the only one (or the only
// town) whose name holds the words; else a map path as it is.
function findPlace(text, spots) {
  const words = text.trim().toLowerCase();
  if (!words) return { error: "Name a place, or tap a square on the live map" };
  if (words.startsWith("/")) return { place: { destination: text.trim() } };
  const exact = spots.find(s => s.name.toLowerCase() === words);
  if (exact) return { place: exact };
  const some = spots.filter(s => s.name.toLowerCase().includes(words)), towns = some.filter(s => s.category === "town");
  if (some.length === 1) return { place: some[0] };
  if (towns.length === 1) return { place: towns[0] };
  return { error: some.length ? `Which one: ${some.slice(0, 5).map(s => s.name).join(", ")}?` : `No place called “${text.trim()}”: choose one from the list, or tap the live map` };
}
let goSquare = null; // The square tapped on the live map: {map, x, y, text}.
$("#start").onclick = e => task(e.target, "Started: she plays by herself", { type: "autoplay", until_level: 115 });
$("#stop").onclick = e => task(e.target, "Stopped: she only keeps herself alive", { type: "stop" });
$("#go-place").oninput = () => { goSquare = null; showOnMap(); };
$("#go-form").onsubmit = e => {
  e.preventDefault();
  const text = $("#go-place").value;
  const found = goSquare ? { place: { name: goSquare.text, destination: goSquare.map, x: goSquare.x, y: goSquare.y } } : findPlace(text, slow.navigation_spots || []);
  if (found.error) return toast(found.error, true, 6000);
  const p = found.place;
  task($("#go-form button"), `Going to ${p.name || p.destination}, then back to autoplay`, { type: "navigate", destination: p.destination, x: p.x ?? "", y: p.y ?? "" })
    .then(ok => { if (ok) { $("#go-place").value = ""; goSquare = null; showOnMap(); } });
};
function renderCharacter() {
  const s = live.stats || {};
  const stat = (k, label) => `<div class="stat"><b>${s[k] ?? "—"}</b><span>${label}</span></div>`;
  $("#stats").innerHTML = [["str", "STR"], ["dex", "DEX"], ["con", "CON"], ["int", "INT"], ["pow", "POW"], ["wc", "WC"], ["ac", "AC"], ["dam", "DAM"]].map(([k, l]) => stat(k, l)).join("");
  $("#skills").innerHTML = (live.skills || []).filter(k => k.level > 0).sort((a, b) => b.level - a.level).map(k =>
    `<div class="skill"><span>${esc(k.name)}</span><b>${k.level}</b><div class="bar"><i data-width="${+k.progress_percent || 0}"></i></div></div>`).join("") || '<span class="muted">No skills yet</span>';
  applyStyles($("#skills"));
  $("#protections").innerHTML = Object.entries(live.protections || {}).filter(([, v]) => v).map(([k, v]) => `<span>${esc(k)} ${v}%</span>`).join("") || '<span class="muted">None</span>';
  const e = live.economy || {};
  $("#wealth").textContent = `Carried ${coins(e.carried)} · Bank ${e.bank_known ? coins(e.banked) : "unknown"}` +
    (e.operator_assisted_copper ? ` · ${coins(e.operator_assisted_copper)} given by an operator, not earned` : "");
  const cond = live.conditions || {};
  $("#depletion").textContent = cond.depletion_points_known
    ? `Depletion ${cond.depletion_points} / ${cond.depletion_threshold} before a priest visit`
    : "Depletion unknown";
  $("#depletion").classList.toggle("warn-text", !!cond.depletion_points_known && cond.depletion_points > 0);
}

// ---------- map (drawn_map.js, docs/LIVE_MAP.md) ----------
// One drawing, on the Live view or, small, on the Mind view.
const MAP_RETRY_MS = 10000;
let drawn = null, mapOpening = false, mapRetry = 0;
let mapDrew = false; // Whether this browser has shown one: then it can.
let mapTrouble = false; // From a failure until the next map: its note stays meanwhile.
function placeMap(element) {
  const home = mindShown() ? $("#m-map-open") : $("#map-wrap");
  if (element.parentElement === home) return;
  home.prepend(element);
  tipFor(null);
  mapDrew = true;
  mapTrouble = false;
  mapNote("");
}
function showOnMap() {
  if (!drawn) return;
  const t = live.target, m = live.map || {};
  drawn.place();
  drawn.show({
    names: $("#show-names").checked && !mindShown(),
    target: t && t.id ? { id: t.id, name: clean(t.name), health: t.hp } : undefined,
    marked: goSquare && goSquare.map === m.path ? [goSquare.x, goSquare.y] : undefined,
  });
}
// What stands in the map's place while there is none. The small map is a
// button, so what it says goes into its name.
function mapNote(text, again = false) {
  $("#map-again").hidden = !again;
  if ($("#map-note p").textContent === text) return;
  $("#map-note").hidden = $("#m-map-note").hidden = !text;
  $("#map-note p").textContent = $("#m-map-note").textContent = text;
  $("#m-map-open").setAttribute("aria-label", text ? `Open the live map. ${text}` : "Open the live map");
}
function canDraw() {
  const gl = window.WebAssembly && document.createElement("canvas").getContext("webgl2");
  if (gl) gl.getExtension("WEBGL_lose_context")?.loseContext();
  return !!gl;
}
function mapFailed(reason) {
  console.warn("the map:", reason);
  drawn = null;
  mapTrouble = true;
  tipFor(null);
  mapNote("The map is not working. It is tried again every few seconds; if that does not help, reload the page. Everything else here still works.", true);
  clearTimeout(mapRetry);
  mapRetry = setTimeout(openMap, MAP_RETRY_MS);
}
async function openMap() {
  clearTimeout(mapRetry);
  if (drawn || mapOpening) return;
  if (!mapDrew && !canDraw()) return mapNote("The map cannot be drawn in this browser: it needs WebGL 2 and WebAssembly. Everything else here still works.", true);
  mapOpening = true;
  if (!mapTrouble) mapNote("Loading the map…");
  try {
    const { openDrawnMap } = await import("/drawn_map.js");
    drawn = await openDrawnMap({
      place: placeMap,
      shown: () => (mindShown() ? $("#m-map-open") : $("#map-wrap")).offsetParent !== null,
      pointed: (_, square, x, y) => tipFor(square, x, y),
      chosen: (path, square) => chooseSquare(path, square.x, square.y),
      none: () => { mapTrouble = false; mapNote("She is not on a map yet."); },
      failed: mapFailed,
    });
    showOnMap();
  } catch (e) { mapFailed(e.message); } finally { mapOpening = false; }
}
$("#map-again").onclick = openMap;
// What is on a square, {x, y, own, named: [{name, health}]}, at the pointer.
function tipFor(t, x, y) {
  const tip = $("#map-tip");
  if (!t) { tip.style.display = "none"; return; }
  const names = t.named.map(o => `${esc(o.name)}${o.health ? ` (${o.health}%)` : ""}`);
  tip.innerHTML = `<b>${t.x}, ${t.y}</b>${t.own ? " · Sera" : ""}${names.length ? `<br>${names.join("<br>")}` : ""}<br><span class="muted">Click to choose it for Go here</span>`;
  const wr = $("#map-wrap").getBoundingClientRect();
  tip.style.left = `${x - wr.left + 14}px`;
  tip.style.top = `${y - wr.top + 14}px`;
  tip.style.display = "block";
}
// Only chosen: she goes once Go here is pressed.
function chooseSquare(map, x, y) {
  goSquare = { map, x, y, text: `Square ${x}, ${y} · ${((live.map || {}).path === map && clean(live.map.name)) || map}` };
  $("#go-place").value = goSquare.text;
  showOnMap();
}
$$("[data-zoom]").forEach(b => (b.onclick = () => drawn && drawn.resize(+b.dataset.zoom)));
$("#show-names").onchange = showOnMap;

// ---------- underfoot ----------
function renderGround() {
  const items = live.ground || [];
  $("#ground").innerHTML = items.length ? items.map(i => `<span class="slot" title="${esc(i.name)}">${i.face ? `<img src="${faceUrl(i.face)}" alt="">` : `<span class="fallback">${esc(i.name)}</span>`}${i.quantity > 1 ? `<span class="qty">${i.quantity}</span>` : ""}</span>`).join("") : '<span class="muted">Nothing</span>';
}

// ---------- inventory ----------
CATEGORIES.forEach(([id, label]) => $("#inv-category").insertAdjacentHTML("beforeend", `<option value="${id}">${label}</option>`));
let lastInvSig = "";
function visibleItems() {
  const query = $("#inv-search").value.trim().toLowerCase();
  const [, , test] = CATEGORIES.find(c => c[0] === $("#inv-category").value) || CATEGORIES[0];
  return (live.inventory || []).filter(i => !HIDDEN_TYPES.has(i.type) && test(i) && (!query || i.name.toLowerCase().includes(query)));
}
function slotClass(i) {
  return ["slot", i.equipped && "equipped", !i.equipped && i.applied && "applied", i.magical && "magical", i.cursed && "cursed", i.unpaid && "unpaid", i.tag === selectedTag && "selected"].filter(Boolean).join(" ");
}
// Corner markers like the graphical client: lock top-left, magic/curse
// top-right, shop/trap/identification bottom-left.
function markers(i) {
  const tl = i.locked ? '<span class="mk tl" title="Locked">🔒</span>' : "";
  const tr = [i.magical && '<b class="mk-magic" title="Magical">✦</b>', i.cursed && `<b class="mk-curse" title="${i.damned ? "Damned" : "Cursed"}">${i.damned ? "☠☠" : "☠"}</b>`].filter(Boolean).join("");
  const bl = [i.unpaid && '<b class="mk-unpaid" title="Unpaid">$</b>', i.trapped && '<b class="mk-trap" title="Trapped">⚠</b>', i.identified === false && '<b class="mk-unid" title="Unidentified">?</b>'].filter(Boolean).join("");
  return tl + (tr ? `<span class="mk tr">${tr}</span>` : "") + (bl ? `<span class="mk bl">${bl}</span>` : "");
}
function statusText(i) {
  const s = [i.equipped && "equipped", !i.equipped && i.applied && "applied", i.magical && "magical", i.damned ? "damned" : i.cursed && "cursed", i.unpaid && "unpaid", i.trapped && "trapped", i.locked && "locked", i.identified === false && "unidentified"].filter(Boolean);
  return s.length ? ` (${s.join(", ")})` : "";
}
function renderInventory() {
  const items = visibleItems();
  const sig = JSON.stringify([items.map(i => [i.tag, i.quantity, i.equipped, i.applied, i.locked, i.face, i.magical, i.cursed, i.damned, i.unpaid, i.trapped, i.identified]), selectedTag, $("#inv-category").value]);
  if (sig !== lastInvSig) {
    lastInvSig = sig;
    const grid = $("#inventory");
    const equipped = items.filter(i => i.equipped || i.applied), rest = items.filter(i => !(i.equipped || i.applied));
    const slot = i => `<button class="${slotClass(i)}" data-tag="${i.tag}" title="${esc(i.name)}${statusText(i)}">${i.face ? `<img src="${faceUrl(i.face)}" alt="" loading="lazy">` : `<span class="fallback">${esc(i.name)}</span>`}${i.quantity > 1 ? `<span class="qty">${i.quantity}</span>` : ""}${markers(i)}</button>`;
    grid.innerHTML = (equipped.length && rest.length ? `<div class="inv-group">Worn & wielded</div>${equipped.map(slot).join("")}<div class="inv-group">Carried</div>` : equipped.map(slot).join("")) + rest.map(slot).join("") || '<span class="muted">No items</span>';
    $$("[data-tag]").forEach(b => (b.onclick = () => { selectedTag = +b.dataset.tag; renderInventory(); }));
  }
  renderItemDetail();
}
function renderItemDetail() {
  const i = (live.inventory || []).find(x => x.tag === selectedTag);
  const box = $("#item-detail");
  if (!i) { box.className = "item-detail muted"; box.textContent = "Select an item to see its details."; return; }
  box.className = "item-detail";
  const flags = [i.equipped && '<span class="flag good">equipped</span>', !i.equipped && i.applied && '<span class="flag good">applied</span>', i.locked && '<span class="flag warn">locked</span>', i.magical && '<span class="flag magic">magical</span>', i.cursed && `<span class="flag bad">${i.damned ? "damned" : "cursed"}</span>`, i.trapped && '<span class="flag bad">trapped</span>', i.unpaid && '<span class="flag warn">unpaid</span>', !i.identified && '<span class="flag">unidentified</span>'].filter(Boolean).join("");
  const meta = [i.quantity > 1 && `×${i.quantity}`, i.weight != null && `${(+i.weight * Math.max(1, i.quantity)).toFixed(1)} kg`, i.condition != null && i.condition !== 255 && `condition ${i.condition}%`, i.required_level && `needs level ${i.required_level}`].filter(Boolean).join(" · ");
  box.innerHTML = `<div class="item-head">${i.face ? `<img src="${faceUrl(i.face)}" alt="">` : "<span></span>"}<div><strong>${esc(i.name)}</strong><div class="item-meta">${meta}</div><div>${flags}</div></div></div>`;
}
$("#inv-search").oninput = () => { lastInvSig = ""; renderInventory(); };
$("#inv-category").onchange = () => { lastInvSig = ""; renderInventory(); };

// ---------- activity ----------
// The long record is read from the bot on demand, a page at a time.
let record = [], recordRequest = 0, recordTimer = 0;
async function loadRecord(older) {
  const request = ++recordRequest;
  const before = older && record.length ? `&before=${record[0].id}` : "";
  let answer = null;
  try {
    const r = await fetch(`/api/decisions?limit=500${before}&text=${encodeURIComponent($("#activity-search").value.trim())}`, { cache: "no-store" });
    if (r.ok) answer = await r.json();
  } catch { /* shown below */ }
  if (request !== recordRequest || $("#activity-mode").value !== "record") return;
  if (!answer || answer.busy) {
    // Rows of another search must not be paged with this one.
    if (!before) { record = []; $("#activity-older").hidden = true; renderActivity(); }
    return toast("Her record cannot be read right now; try again.", true);
  }
  record = before ? [...answer.decisions, ...record] : answer.decisions;
  $("#activity-older").hidden = answer.decisions.length < 500;
  renderActivity();
}
function changeActivity() {
  clearTimeout(recordTimer);
  recordRequest++;
  // Until the new rows are here there is no page before them.
  $("#activity-older").hidden = true;
  if ($("#activity-mode").value === "record") recordTimer = setTimeout(loadRecord, 300);
  renderActivity();
}
function renderActivity() {
  const mode = $("#activity-mode").value;
  const list = [...((mode === "record" ? record : mode === "actions" ? slow.actions : slow.decisions) || [])].reverse();
  const q = $("#activity-search").value.trim().toLowerCase();
  $("#activity").innerHTML = list.filter(a => !q || `${a.action} ${a.detail} ${a.map}`.toLowerCase().includes(q)).slice(0, mode === "record" ? list.length : 250).map(a =>
    `<div class="act"><time title="${esc(new Date(a.time * 1000).toLocaleString())}">${new Date(a.time * 1000).toLocaleString([], { ...(mode === "record" ? { month: "short", day: "numeric" } : {}), hour: "2-digit", minute: "2-digit", second: "2-digit" })}</time><b title="${esc(a.task)}">${esc(a.action)}${a.count > 1 ? ` ×${a.count}` : ""}</b><span>${esc(a.detail)}${a.map ? ` <span class="muted">· ${esc(a.map.split("/").pop())} ${a.x},${a.y}</span>` : ""}</span></div>`).join("") || '<span class="muted">No activity yet</span>';
}
$("#activity-mode").onchange = changeActivity;
$("#activity-search").oninput = changeActivity;
$("#activity-older").onclick = () => loadRecord(true);

// ---------- chat and dialogue ----------
function renderChat() {
  const msgs = live.messages || [], box = $("#messages");
  const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  // The server keeps only the newest messages, so compare identities, not counts.
  const newest = msgs.length ? msgs[msgs.length - 1] : null;
  const sig = newest ? `${newest.time}|${newest.text}|${msgs.length}` : "";
  if (sig !== lastMessageSig || !box.childElementCount) {
    box.innerHTML = msgs.map(m => `<div class="msg"><time>${new Date(m.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</time><span data-color="${/^[0-9a-f]{6}$/i.test(m.color || "") ? m.color : "e8e4d6"}">${esc(clean(m.text))}</span></div>`).join("");
    applyStyles(box);
    // The first load is history, not unread chat.
    if (lastMessageTime !== null && !tabVisible("chat"))
      unreadChat += msgs.filter(m => m.time > lastMessageTime).length;
    lastMessageTime = newest ? newest.time : lastMessageTime ?? 0;
    lastMessageSig = sig;
    if (atBottom) box.scrollTop = box.scrollHeight;
  }
  $("#chat-badge").textContent = unreadChat ? Math.min(unreadChat, 99) : "";
  const d = live.interface;
  $("#dialogue").innerHTML = d ? `<b>${esc(d.title)}</b><p>${esc(d.text)}</p>${d.links.map(l => `<span class="flag">${esc(l)}</span>`).join("")}` : "";
}

// ---------- quests and places ----------
let lastSlowSig = "";
function renderSlowLists() {
  const sig = JSON.stringify([slow.quests, slow.quest_journal, (slow.navigation_spots || []).length]);
  if (sig === lastSlowSig) return;
  lastSlowSig = sig;
  $("#quest-journal").innerHTML = (slow.quest_journal || []).map(q => `<div class="quest ${esc(q.status)}"><strong>${esc(q.name)}</strong><span class="flag">${esc(q.status)}</span></div>`).join("") || '<span class="muted">Her quest list has not arrived yet.</span>';
  $("#quests").innerHTML = (slow.quests || []).map(q => `<div class="quest"><strong>${esc(q.name)}</strong><small>Level ${esc(q.suggested_level)} · ${esc(q.availability)}</small>${(q.requirements || []).map(r => `<small>${esc(r)}</small>`).join("")}</div>`).join("");
  $("#go-places").innerHTML = (slow.navigation_spots || []).map(s => `<option value="${esc(s.name)}">${esc(s.category)}</option>`).join("");
}
// The last reading trip's summary (the engine's last task), as text.
let lastReadingSig = "";
function renderReadingLast() {
  const last = live.last_task;
  const summary = last && String(last.name || "").startsWith("reading-trip:") && last.summary;
  const sig = summary ? `${last.ended_at}` : "";
  if (!summary || sig === lastReadingSig) return;
  lastReadingSig = sig;
  const row = document.createElement("div");
  row.className = "quest";
  const name = document.createElement("strong");
  name.textContent = `${summary.place} · ${last.status}`;
  const note = document.createElement("small");
  note.textContent = summary.text || "";
  row.append(name, note);
  if (last.error) { const why = document.createElement("small"); why.textContent = last.error; row.append(why); }
  $("#reading-last").replaceChildren(row);
}

// ---------- unlocks (read-only; docs/ROUTING.md 4.3) ----------
// Built with DOM nodes and classes only: no markup strings, no inline styles.
const UNLOCK_WHERE = { inventory: "carried", container: "in an open container" };
function unlockRow(title, flag, note) {
  const row = document.createElement("div");
  row.className = "quest";
  const name = document.createElement("strong");
  name.textContent = title;
  const tag = document.createElement("span");
  tag.className = "flag";
  tag.textContent = flag;
  row.append(name, tag);
  if (note) {
    const small = document.createElement("small");
    small.textContent = note;
    row.append(small);
  }
  return row;
}
let lastUnlockSig = "";
function renderUnlocks() {
  const u = slow.unlocks;
  const sig = JSON.stringify(u ?? null);
  if (sig === lastUnlockSig) return;
  lastUnlockSig = sig;
  const rows = [];
  if (!u) {
    const none = document.createElement("span");
    none.className = "muted";
    none.textContent = "Not available.";
    rows.push(none);
  } else {
    for (const key of u.keys || []) {
      const items = (key.items || []).map(i => `${i.name} (${UNLOCK_WHERE[i.where] || i.where}${i.container ? `: ${i.container}` : ""})`).join(", ");
      rows.push(unlockRow(key.lock, `${key.tiles} gated tile${key.tiles === 1 ? "" : "s"}`, items));
    }
    if (!(u.keys || []).length) rows.push(unlockRow("No keys", u.inventory_known ? "none carried" : "inventory loading", ""));
    for (const a of u.ambiguous || []) rows.push(unlockRow(a.name, "ambiguous: opens nothing", `could be any of ${a.locks.join(", ")}`));
    const notes = [`${(u.keys || []).length} of ${u.locks_known} lock ids open`, u.quests_loaded ? `${u.quest_parts_done} journal parts done` : "journal not loaded"];
    if (u.override) notes.push("override: every gate open");
    const summary = document.createElement("small");
    summary.className = "muted";
    summary.textContent = `${notes.join(" · ")} · state ${u.fingerprint}`;
    rows.push(summary);
  }
  $("#unlocks").replaceChildren(...rows);
}

// ---------- owner blocks (docs/ROUTING.md 4.7) ----------
// Built with DOM nodes and classes only, like the unlocks: no markup strings.
function blockText(tag, text, cls) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  el.textContent = text;
  return el;
}
function blockSpan(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s >= 86400) return `${Math.floor(s / 86400)} d ${Math.floor((s % 86400) / 3600)} h`;
  if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
  return `${Math.floor(s / 60)} min`;
}
const blockWhen = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
let lastBlockSig = "";
function renderBlocks() {
  const b = slow.route_blocks;
  const sig = JSON.stringify(b ?? null);
  if (sig === lastBlockSig) return;
  lastBlockSig = sig;
  const rows = [];
  if (!b) {
    rows.push(blockText("span", "Not available.", "muted"));
  } else {
    if (!b.character_loaded) rows.push(blockText("span", "Blocks are kept per character: waiting for her to log in.", "muted"));
    for (const block of b.blocks || []) {
      const row = document.createElement("div");
      row.className = "quest";
      row.append(blockText("strong", block.subject));
      row.append(blockText("small", `until ${blockWhen(block.until)} (${blockSpan(block.remaining_seconds)} left)${block.note ? ` · ${block.note}` : ""}`));
      rows.push(row);
    }
    if (b.character_loaded && !(b.blocks || []).length) rows.push(blockText("span", "No blocks: every route is open to her.", "muted"));
  }
  $("#route-blocks").replaceChildren(...rows);
  const care = [];
  for (const c of (b && b.care) || []) {
    const row = document.createElement("div");
    row.className = "quest";
    row.append(blockText("strong", `${c.trip || "trip"} to ${c.destination}`));
    const state = c.cleared ? (c.starving ? "crossing starving" : c.food ? "crossing hungry" : "crossing") : c.staging ? "walking to her savebed" : "waiting";
    row.append(blockText("span", state, c.cleared ? (c.food ? "flag bad" : "flag warn") : c.alerted ? "flag bad" : "flag"));
    row.append(blockText("small", `${c.subjects.join(", ")} · ${c.mode} · waited ${blockSpan(c.waiting_seconds)}${c.missing.length && !c.cleared ? ` · needs ${c.missing.join(", ")}` : ""}`));
    care.push(row);
  }
  for (const d of (b && b.decisions) || []) {
    const row = document.createElement("div");
    row.className = "quest";
    row.append(blockText("strong", d.action));
    row.append(blockText("span", blockWhen(d.time), "flag"));
    row.append(blockText("small", `${d.detail || ""}${d.map ? ` · ${d.map}` : ""}`));
    care.push(row);
  }
  if (!care.length) care.push(blockText("span", "No care crossings recorded.", "muted"));
  $("#route-care").replaceChildren(...care);
}

// ---------- tabs ----------
// One panel of the right drawer shows at a time. Showing one refreshes it
// at once instead of waiting for its next poll.
// On phones the tabs are one scrolling row: bring the chosen one into it.
// Only the row scrolls (scrollIntoView would also move the page while a
// drawer slides in).
function scrollTabIntoRow(name) {
  const row = $(".tabs"), tab = $(`.tabs button[data-tab="${name}"]`);
  if (tab && row.scrollWidth > row.clientWidth) row.scrollLeft = tab.offsetLeft - (row.clientWidth - tab.offsetWidth) / 2;
}
function showTab(name) {
  selectTab(name);
  scrollTabIntoRow(name);
  if (document.body.classList.contains("right-open")) panelShown(name);
  else layoutChanged();
}
function panelShown(name) {
  if (name === "chat") { unreadChat = 0; renderChat(); const m = $("#messages"); m.scrollTop = m.scrollHeight; }
  if (name === "activity") renderActivity();
  if (name === "knowledge") pollKnowledge();
  if (name === "equipment") renderEquipment();
  if (name === "farming") { pollTerrain(); pollOwnerWatch(); }
  if (name === "feedback") pollFeedback();
  if (name === "internals") renderInternals();
  if (name === "sera") pollSera();
  layoutChanged();
}
function activeTab() { const b = $(".tabs button.active"); return b ? b.dataset.tab : "inventory"; }
// Shown to the owner: the Live view shows, its tab is the active one and
// its drawer is open.
function tabVisible(name) { return !mindShown() && document.body.classList.contains("right-open") && activeTab() === name; }
$$(".tabs button").forEach(b => (b.onclick = () => { showTab(b.dataset.tab); saveLayout(); }));

// ---------- layout: the map and its drawers ----------
// Wide screens dock the drawers beside the map and remember which were
// open; narrower ones overlay one drawer at a time and start with the map
// alone. The last panel shown is remembered on every screen.
const LAYOUT_KEY = "observer.layout";
const TAB_NAMES = $$(".tabs button").map(b => b.dataset.tab);
const docked = window.matchMedia("(min-width: 1200px)");
function savedLayout() {
  try { const saved = JSON.parse(localStorage.getItem(LAYOUT_KEY)); return saved && typeof saved === "object" ? saved : {}; } catch { return {}; }
}
function saveLayout() {
  const body = document.body.classList;
  const next = { ...savedLayout(), tab: activeTab(), more: moreTab };
  if (docked.matches) Object.assign(next, { left: body.contains("left-open"), right: body.contains("right-open") });
  try { localStorage.setItem(LAYOUT_KEY, JSON.stringify(next)); } catch { /* private mode: not kept */ }
}
function dockFor(tab) { return $(`.dock [data-dock="${tab}"]`) ? tab : "more"; }
// More shows the last panel the dock has no button of (Activity at first).
let moreTab = "activity";
function selectTab(name) {
  $$(".tabs button").forEach(x => x.classList.toggle("active", x.dataset.tab === name));
  $$(".tab").forEach(x => x.classList.toggle("active", x.id === `tab-${name}`));
  if (dockFor(name) === "more") moreTab = name;
}
// The dock button a drawer's showing belongs to.
function dockButton(side) { return $(`.dock [data-dock="${side === "left" ? "left" : dockFor(activeTab())}"]`); }
// A drawer about to hide hands keyboard focus back to its dock button, so
// focus never stays inside something hidden.
function releaseFocus(side) {
  const drawer = $(`#drawer-${side}`);
  if (drawer.contains(document.activeElement)) dockButton(side).focus({ preventScroll: true });
}
function setDrawer(side, open) {
  const body = document.body.classList;
  if (open && !docked.matches) {
    const other = side === "left" ? "right" : "left";
    if (body.contains(`${other}-open`)) { releaseFocus(other); body.toggle(`${other}-open`, false); }
  }
  if (!open) releaseFocus(side);
  body.toggle(`${side}-open`, open);
  if (open && side === "right") panelShown(activeTab());
  else layoutChanged();
  // Over the map, focus moves into the opened drawer: after the class has
  // made it visible (a hidden element takes no focus).
  if (open && !docked.matches) requestAnimationFrame(() => $(`#drawer-${side}`).focus({ preventScroll: true }));
  saveLayout();
}
// The dock: Character opens the left drawer, the others a panel of the
// right one; pressing the button of what already shows closes it.
$(".dock").addEventListener("click", e => {
  const b = e.target.closest("[data-dock]");
  if (!b) return;
  const which = b.dataset.dock, body = document.body.classList, open = body.contains("right-open");
  if (which === "left") { setDrawer("left", !body.contains("left-open")); return; }
  const tab = which === "more" ? moreTab : which;
  if (open && dockFor(activeTab()) === which) { setDrawer("right", false); return; }
  if (open) { showTab(tab); saveLayout(); return; }
  selectTab(tab);
  setDrawer("right", true);
  scrollTabIntoRow(tab);
});
$$("[data-close]").forEach(b => (b.onclick = () => setDrawer(b.dataset.close, false)));
$("#scrim").addEventListener("click", () => { setDrawer("left", false); setDrawer("right", false); });
document.addEventListener("keydown", e => {
  if (e.key !== "Escape" || docked.matches) return;
  const body = document.body.classList;
  if (body.contains("left-open") || body.contains("right-open")) { setDrawer("left", false); setDrawer("right", false); }
});
// The dock mirrors the chat and proposal badges of the tabs.
function mirrorBadges() {
  $$("[data-badge-of]").forEach(b => { b.textContent = $(`#${b.dataset.badgeOf}`).textContent; });
}
const badgeWatch = new MutationObserver(mirrorBadges);
["#chat-badge", "#sera-badge"].forEach(s => badgeWatch.observe($(s), { childList: true, characterData: true, subtree: true }));
// The dock's pressed buttons and the drawers' hidden state follow what shows.
function layoutChanged() {
  const body = document.body.classList, tab = activeTab(), left = body.contains("left-open"), right = body.contains("right-open");
  $$("[data-dock]").forEach(b => {
    const which = b.dataset.dock;
    const on = which === "left" ? left : right && dockFor(tab) === which;
    b.setAttribute("aria-pressed", on ? "true" : "false");
  });
  $("#drawer-left").setAttribute("aria-hidden", left ? "false" : "true");
  $("#drawer-right").setAttribute("aria-hidden", right ? "false" : "true");
}
// Unless the owner chose otherwise, the right drawer starts open beside the
// map, and the left one too only where both leave the map most of the room.
const roomy = window.matchMedia("(min-width: 1600px)");
function restoreDrawers() {
  const saved = savedLayout(), body = document.body.classList;
  const left = docked.matches && (saved.left ?? roomy.matches), right = docked.matches && saved.right !== false;
  if (!left) releaseFocus("left");
  if (!right) releaseFocus("right");
  body.toggle("left-open", left);
  body.toggle("right-open", right);
  layoutChanged();
}
// Into the overlay: the map alone. Back to wide: the remembered drawers,
// whose panel refreshes (and an open Chat panel is read).
function crossedWidth() {
  restoreDrawers();
  if (!mindShown() && document.body.classList.contains("right-open")) panelShown(activeTab());
}
if (docked.addEventListener) docked.addEventListener("change", crossedWidth);
else docked.addListener(crossedWidth); // Safari before 14
(function initLayout() {
  const saved = savedLayout();
  if (TAB_NAMES.includes(saved.more) && dockFor(saved.more) === "more") moreTab = saved.more;
  // Classes only: the panels poll on their own once the script has loaded.
  if (TAB_NAMES.includes(saved.tab)) selectTab(saved.tab);
  restoreDrawers();
  mirrorBadges();
})();
// On phones the drawers and the toast end at the dock bar, whose height
// this measures (on the root, so the toast outside the layout sees it).
new ResizeObserver(() => document.documentElement.style.setProperty("--dock-h", `${$(".dock").offsetHeight}px`)).observe($(".dock"));

// ---------- knowledge (read-only) ----------
// Her observation ledger: what she read or was told and where it came from.
const KIND_LABELS = { door: "Door", gate: "Gate", lever: "Lever", sign: "Sign", magic_mouth: "Magic mouth", npc: "Dialogue", book: "Book", scroll: "Scroll", examine: "Examined", journal: "Journal", system: "Server" };
let knowledgeBusy = false;
async function pollKnowledge() {
  if (knowledgeBusy) return;
  knowledgeBusy = true;
  try {
    const kind = $("#knowledge-kind").value, factKind = $("#fact-kind").value;
    const r = await fetch(`/api/knowledge?limit=200&fact_limit=200${kind ? `&kind=${encodeURIComponent(kind)}` : ""}${factKind ? `&fact_kind=${encodeURIComponent(factKind)}` : ""}`, { cache: "no-store" });
    if (r.ok) { const k = await r.json(); renderFacts(k); renderKnowledge(k); }
  } finally { knowledgeBusy = false; }
}
// Where a reading belongs, else where she read it.
function readingPlace(o) {
  const at = o.read_on || o;
  return `${o.map && o.read_on ? `${esc(o.map)} · ` : ""}${o.read_on ? "read at " : ""}${esc(at.map)}${at.x == null ? "" : ` (${esc(at.x)}, ${esc(at.y)})`}`;
}
function renderKnowledge(k) {
  const counts = k.counts || {}, select = $("#knowledge-kind"), chosen = select.value;
  const kinds = Object.keys(counts).sort();
  const options = '<option value="">All sources</option>' + kinds.map(x => `<option value="${esc(x)}">${esc(KIND_LABELS[x] || x)} (${counts[x]})</option>`).join("");
  if (select.dataset.sig !== options) { select.innerHTML = options; select.value = chosen; select.dataset.sig = options; }
  const total = kinds.reduce((sum, x) => sum + counts[x], 0);
  $("#knowledge-summary").textContent = `${total.toLocaleString()} reading${total === 1 ? "" : "s"} kept` +
    (k.authored_index ? "" : " · authored-text index unavailable: only fact lines are kept") +
    (k.busy ? " · the database is busy; try again shortly" : "");
  const when = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  $("#knowledge").innerHTML = (k.observations || []).map(o => `<div class="reading">
    <div class="reading-head"><b>${esc(KIND_LABELS[o.source_kind] || o.source_kind)}</b><span>${esc(o.source_name || o.source_key)}</span><span class="flag">${esc(o.attribution)}</span>${o.seen > 1 ? `<span class="flag">×${esc(o.seen)}</span>` : ""}<time>${esc(when(o.last_at))}</time></div>
    <p>${esc(clean(o.text))}</p>
    <small>${readingPlace(o)} · ${esc(o.source_key)}</small>
  </div>`).join("") || '<span class="muted">Nothing read yet.</span>';
}
$("#knowledge-kind").onchange = pollKnowledge;

// Facts her parsers read from those readings (facts.py), built as DOM nodes
// with textContent only.
const FACT_LABELS = { "tile-property": "Tile property", "key-name": "Key name", "key-holder": "Key holder", "lock-colour": "Lock colour", "npc-key": "NPC mentions a key", password: "Password", direction: "Direction", "trap-warning": "Trap warning", weakness: "Weakness", immunity: "Immunity", "quest-gate": "Quest gate", "quest-part": "Quest part", unopenable: "Unopenable", "generic-lock": "Generic lock text" };
const node = (tag, className, text) => { const e = document.createElement(tag); if (className) e.className = className; if (text != null) e.textContent = String(text); return e; };
function renderFacts(k) {
  const facts = k.fact_counts || {}, guesses = k.hypothesis_counts || {}, select = $("#fact-kind"), chosen = select.value;
  const counts = { ...facts };
  for (const x in guesses) counts[x] = (counts[x] || 0) + guesses[x];
  const kinds = Object.keys(counts).sort();
  const sig = kinds.map(x => `${x}:${counts[x]}`).join(",");
  if (select.dataset.sig !== sig) {
    select.replaceChildren(node("option", "", "All kinds"), ...kinds.map(x => { const o = node("option", "", `${FACT_LABELS[x] || x} (${counts[x]})`); o.value = x; return o; }));
    select.firstChild.value = "";
    select.value = kinds.includes(chosen) ? chosen : "";
    select.dataset.sig = sig;
  }
  const total = Object.values(facts).reduce((sum, n) => sum + n, 0), guessed = Object.values(guesses).reduce((sum, n) => sum + n, 0);
  $("#facts-summary").textContent = `${total.toLocaleString()} fact${total === 1 ? "" : "s"} kept` +
    (guessed ? ` · ${guessed.toLocaleString()} hypothes${guessed === 1 ? "is" : "es"}` : "") + " · no-magic tile facts " +
    (k.persist_tile_facts ? "put a potion before a spell there (persist_tile_facts on)" : "are recorded only (persist_tile_facts off)");
  const when = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  renderInterpreter();
  renderChoices();
  const rows = (k.facts || []).map(f => {
    const row = node("div", "reading fact");
    const head = node("div", "reading-head");
    head.append(node("b", "", FACT_LABELS[f.kind] || f.kind), node("span", "fact-value", f.value === "" ? "(not given)" : f.value),
      node("span", `flag ${f.status === "confirmed" ? "good" : ""}`.trim(), f.status), node("span", "flag", `${Math.round((f.confidence || 0) * 100)}%`));
    if (String(f.parser || "").startsWith("llm/")) head.append(node("span", "flag", "hypothesis"));
    const time = node("time", "", when(f.updated_at)); head.append(time);
    row.append(head);
    if (f.detail) row.append(node("p", "", clean(f.detail)));
    row.append(node("small", "", [f.subject, f.source_name, f.parser].filter(Boolean).join(" · ")));
    return row;
  });
  $("#facts").replaceChildren(...(rows.length ? rows : [node("span", "muted", "No facts yet.")]));
}
$("#fact-kind").onchange = pollKnowledge;
// The optional offline interpreter (interpreter.py): which one is active,
// its queue, the facts it produced, the answers validation turned down
// (and why) apart from real errors (no answer at all). textContent only.
function renderInterpreter() {
  const i = slow.interpreter, line = $("#interpreter-summary");
  if (!i) { line.textContent = ""; line.title = ""; return; }
  if (!i.active) { line.textContent = "Interpreter: off (no endpoint configured; no text leaves her)"; line.title = ""; return; }
  const reasons = Object.entries(i.discard_reasons || {});
  const rejected = i.rejected || 0, errors = i.errors || 0;
  line.textContent = `Interpreter: ${i.model} · ${i.queue}/${i.queue_limit} queued · ${i.facts} hypothes${i.facts === 1 ? "is" : "es"} · ${i.answered} read` +
    (rejected ? ` · ${rejected} turned down by validation` + (i.last_reject ? ` (last: ${i.last_reject})` : "") : "") +
    (errors ? ` · ${errors} error${errors === 1 ? "" : "s"}, last: ${i.last_error}` : "");
  line.title = reasons.length ? "Claims discarded by validation: " + reasons.map(([why, n]) => `${why} ${n}`).join(", ") : "";
}
// Her model-made choices within safe bounds (choices.py): a one-line
// readout under the interpreter's, for now the only one (the full
// slow.choices is in /api/state). textContent only.
function renderChoices() {
  const c = slow.choices;
  if (!c) { $("#choices-summary").textContent = ""; return; }
  if (!c.active) { $("#choices-summary").textContent = "Model choices: off (her rules decide)" + (c.overrides ? ` · ${c.overrides} owner override(s)` : ""); return; }
  const total = k => Object.values(c.counts || {}).reduce((n, v) => n + (v[k] || 0), 0);
  const last = (c.recent || [])[0];
  $("#choices-summary").textContent = `Model choices: ${c.model} · ${total("model")} by the model, ${total("rules")} by her rules, ${total("owner")} by the owner` +
    (last ? ` · last: ${last.kind} ${last.pick}${last.cause ? ` (${last.cause})` : ""}` : "") +
    (c.last_error ? ` · last error: ${c.last_error}` : "");
}
// ---------- learned route subjects (read-only; docs/ROUTING.md 4.4, 4.8) ----------
// Built with node() and textContent only. route_costs.py reads the same rows.
const SIGNAL_LABELS = { death: ["death", "deaths"], recall: ["recall", "recalls"], damage: ["damage", "damage"], blocked: ["held exit", "held exits"], crossing_failed: ["failed crossing", "failed crossings"] };
const signalCount = (k, n) => `${n} ${(SIGNAL_LABELS[k] || [k, k])[n === 1 ? 0 : 1]}`;
const learnedCost = s => (s < 60 ? `${Math.round(s)} s` : blockSpan(s));
let lastLearnedSig = "";
function renderLearned() {
  const l = slow.route_learned;
  const sig = JSON.stringify(l ?? null);
  if (sig === lastLearnedSig) return;
  lastLearnedSig = sig;
  const rows = [];
  if (!l) rows.push(node("span", "muted", "Not available."));
  else if (!l.character_loaded) rows.push(node("span", "muted", "Route events are kept per character: waiting for her to log in."));
  else {
    if (l.error) rows.push(node("span", "muted", l.error));
    for (const s of l.subjects || []) {
      const row = node("div", "quest");
      row.append(node("strong", "", s.subject), node("span", s.signals.death ? "flag bad" : "flag warn", `${learnedCost(s.cost_seconds)} provisional`));
      const signals = Object.entries(s.signals).map(([k, n]) => signalCount(k, n)).join(", ");
      row.append(node("small", "", `${signals} · last: ${(SIGNAL_LABELS[s.last_signal] || [s.last_signal])[0]} ${blockWhen(s.last_at)} · half by ${blockWhen(s.half_at)}${s.traversals ? ` · crossed ${s.traversals}×` : ""}`));
      rows.push(row);
    }
    if (!(l.subjects || []).length && !l.error) rows.push(node("span", "muted", "Nothing learned: no route has cost her anything yet."));
    const totals = Object.entries(l.events || {}).filter(([, n]) => n).map(([k, n]) => signalCount(k, n)).join(", ");
    rows.push(node("small", "muted", `${l.learned || 0} subjects with a cost · ${l.traversed || 0} crossed · events (7 d): ${totals || "none"}${l.pending ? ` · ${l.pending} not written yet` : ""}${l.migrated ? "" : " · history not migrated yet"}`));
  }
  $("#route-learned").replaceChildren(...rows);
}
// ---------- shadow routes (read-only; docs/ROUTING.md 4.8, P6) ----------
// Built with node() and textContent only.
let lastShadowSig = "";
const shadowCost = c => (c && c.total != null ? `${learnedCost(c.time)} travel, ${learnedCost(c.prior)} prior, ${learnedCost(c.learned)} learned` : "no route");
function renderShadow() {
  const d = slow.route_shadow, sig = JSON.stringify(d ?? null);
  if (sig === lastShadowSig) return;
  lastShadowSig = sig;
  if (!d) return $("#route-shadow").replaceChildren(node("span", "muted", "Not available."));
  const rows = [node("small", "muted", d.enabled ? "learned_route_costs on: her live plans use learned costs; the counts below are live plans." : "learned_route_costs off: her plans are as before; the learned ones only run in the shadow.")];
  for (const [kind, trips] of Object.entries(d.counts || {})) {
    for (const [trip, results] of Object.entries(trips)) {
      const row = node("div", "quest");
      const total = Object.values(results).reduce((a, b) => a + b, 0);
      row.append(node("strong", "", `${kind} · ${trip}`), node("span", "flag", `${total}`), node("small", "", Object.entries(results).map(([r, n]) => `${r} ${n}`).join(", ")));
      rows.push(row);
    }
  }
  if (!Object.keys(d.counts || {}).length) rows.push(node("span", "muted", "No comparison yet."));
  const farm = d.farm;
  if (farm) {
    const row = node("div", "quest");
    const spot = s => (s && s.name ? `${s.name} (D ${s.danger ?? "?"} s${s.score != null ? `, score ${s.score}` : ""})` : "none");
    row.append(node("strong", "", "Farm score"), node("span", `flag ${farm.result === "agreed" ? "good" : "warn"}`, farm.result), node("small", "", `live ${spot(farm.live)} · shadow ${spot(farm.shadow)}${farm.care ? " · with farm-route care" : ""}${(farm.chokepoints || []).length ? ` · chokepoints: ${farm.chokepoints.join(", ")}` : ""}`));
    rows.push(row);
  }
  for (const e of d.recent || []) {
    const row = node("div", "quest");
    const title = e.kind === "farm" ? `farm: ${(e.live || {}).name || "none"} → ${(e.shadow || {}).name || "none"}` : `${e.trip}: ${e.source} → ${e.destination}`;
    row.append(node("strong", "", title), node("span", `flag ${e.result === "diverged" ? "warn" : "bad"}`, e.result));
    const notes = [blockWhen(e.at)];
    if (e.kind === "trip") {
      notes.push(`live: ${(e.live || {}).edges || 0} edges, ${(e.live || {}).error || shadowCost(e.live)}`);
      notes.push(`shadow: ${(e.shadow || {}).edges || 0} edges, ${shadowCost(e.shadow)}`);
      if (e.why) notes.push(e.why);
      if (e.reason) notes.push(e.reason);
      if (e.care) notes.push(`care: ${e.care}`);
      const worst = ((e.shadow || {}).worst || []).map(([s, v]) => `${s} ${learnedCost(v)}`).join(", ");
      if (worst) notes.push(`worst: ${worst}`);
    } else if (e.paused && Object.keys(e.paused).length) {
      notes.push(`paused: ${Object.entries(e.paused).slice(0, 3).map(([k, v]) => `${k} ${v}`).join("; ")}`);
    }
    row.append(node("small", "", notes.join(" · ")));
    rows.push(row);
  }
  rows.push(node("small", "muted", `${(d.in_flight || []).length} in flight · ${d.skipped || 0} skipped by the throttle · ${d.dropped || 0} dropped · model v${d.model_version || 0}`));
  $("#route-shadow").replaceChildren(...rows);
}
// ---------- internals (read-only; internals.py, docs/ROUTING.md 4.8) ----------
// Four sections from state she already keeps. Built with node() and
// textContent only.
const ratioPct = v => (v == null ? "?" : `${Math.round(v * 100)}%`);
const agoText = t => (t ? new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }) : "");
function internalsRow(title, flag, flagClass, note) {
  const row = node("div", "quest");
  row.append(node("strong", "", title), node("span", `flag${flagClass ? ` ${flagClass}` : ""}`, flag ?? ""));
  if (note) row.append(node("small", "internals-route", note));
  return row;
}
function decisionRows(list, empty) {
  if (!(list || []).length) return [node("span", "muted", empty)];
  return list.map(d => internalsRow(d.action, `${agoText(d.time)}${d.count > 1 ? ` ×${d.count}` : ""}`, "", `${d.detail || ""}${d.map ? ` · ${d.map.split("/").pop()}` : ""}`));
}
function internalsPlan(p) {
  const rows = [];
  if (p.error) return [node("span", "muted", p.error)];
  rows.push(internalsRow(p.chain.length ? p.chain[0] : "Idle", p.phase || "", "", p.chain.length > 1 ? `chain: ${p.chain.join(" › ")}` : ""));
  const n = p.navigation;
  if (n) {
    const where = `${n.destination}${n.destination_xy ? ` ${n.destination_xy.join(",")}` : ""}`;
    const notes = [`${n.edges} edges left`, n.trip ? `${n.trip} trip` : "", n.essential ? `essential: ${n.essential}` : "", n.strict ? "strict" : "", n.planning ? `planning (${n.planning})` : ""].filter(Boolean);
    if (n.maps.length) notes.push(`via ${n.maps.map(m => m.split("/").pop()).join(" › ")}${n.edges > n.maps.length ? " …" : ""}`);
    rows.push(internalsRow(`Trip to ${where}`, n.trip || "trip", "", notes.join(" · ")));
    const l = n.learned_plan;
    if (l) {
      const c = l.cost ? `${learnedCost(l.cost.time)} travel, ${learnedCost(l.cost.prior)} prior, ${learnedCost(l.cost.learned)} learned${l.cost.worst.length ? `; worst ${l.cost.worst.map(([s, v]) => `${s} ${learnedCost(v)}`).join(", ")}` : ""}` : "no cost";
      const extra = [l.budget != null ? `budget ${learnedCost(l.budget)}` : "", l.care ? `care: ${l.care}` : "", l.crossed.length ? `crosses ${l.crossed.join(", ")}` : "", l.candidate_edges ? `cheaper route not taken: ${l.candidate_edges} edges` : "", l.strict_relaxed ? "strict plan relaxed" : "", l.reason].filter(Boolean);
      rows.push(internalsRow("Learned plan", l.outcome, l.outcome === "planned" ? "good" : "warn", [c, ...extra].join(" · ")));
    }
    for (const e of n.excluded_edges) rows.push(internalsRow(`Excluded edge ${e.edge}`, e.remaining_seconds === null ? "whole trip" : blockSpan(e.remaining_seconds), "warn", "this trip's routes avoid it"));
    if (n.background_plans.length) rows.push(node("small", "muted", `Background plans: ${n.background_plans.join(", ")}`));
  }
  if (p.farm) rows.push(internalsRow(`Farm: ${p.farm.spot || "unknown spot"}`, p.farm.objective || "", "", `${p.farm.analyzer_driven ? "chosen by the analyzer" : "chosen by hand"} · leg ${p.farm.leg + 1} of ${p.farm.leg_count}${p.farm.legs.length ? `: ${p.farm.legs.map(m => m.split("/").pop()).join(", ")}` : ""}`));
  const sc = p.shadow_cost || {};
  if (Object.keys(sc).length) rows.push(internalsRow("Last shadow cost", "", "", Object.entries(sc).map(([k, v]) => `${k} ${learnedCost(v)}`).join(", ")));
  if (p.shadow_farm) {
    const f = p.shadow_farm;
    const paused = Object.entries(f.paused || {}).map(([k, v]) => `${k}: ${v}`).join("; ");
    rows.push(internalsRow("Shadow farm score", f.result || "", f.result === "agreed" ? "good" : "warn", `live ${f.live || "none"} · shadow ${f.shadow || "none"}${paused ? ` · paused ${paused}` : ""}`));
  }
  rows.push(node("h3", "", "Why: route and farm reasons"), ...decisionRows(p.reasons, "No route or farm reasons in the ledger yet."));
  rows.push(node("h3", "", "Blocked, forbidden and refused"));
  for (const b of p.blocked) rows.push(internalsRow(b.subject, b.kind, "warn", `${blockSpan(b.remaining_seconds)} left${b.note ? ` · ${b.note}` : ""}`));
  if (!p.blocked.length) rows.push(node("span", "muted", "No quarantine or out-of-league mark (owner blocks: Routes tab)."));
  rows.push(...decisionRows(p.refusals, "No refusal in the ledger."));
  return rows;
}
function castLine(c) {
  if (!c) return "none";
  const parts = [`${c.casts} cast${c.casts === 1 ? "" : "s"}`];
  if (c.last_cast_ago != null) parts.push(`last ${Math.round(c.last_cast_ago)} s ago`);
  if (c.waiting_answer) parts.push("waiting for its answer");
  if (c.covered) parts.push(`last covered ${c.covered}`);
  if (c.futile_casts) parts.push(`${c.futile_casts} futile in a row`);
  if (c.futile_targets) parts.push(`${c.futile_targets} futile target${c.futile_targets === 1 ? "" : "s"}`);
  if (c.futile_lines) parts.push(`${c.futile_lines} futile line${c.futile_lines === 1 ? "" : "s"}`);
  if (c.split_reason) parts.push(`split: ${c.split_reason}`);
  if (c.caster_dry) parts.push("out of mana: weapon");
  if (c.storm) parts.push("storm pull under way");
  return parts.join(" · ");
}
function internalsCombat(k) {
  if (k.error) return [node("span", "muted", k.error)];
  const rows = [];
  const hp = k.maxhp ? k.hp / k.maxhp : null;
  if (k.lines) rows.push(internalsRow("Heal and flee lines", k.lines.source, "", `heals below ${ratioPct(k.lines.heal_below)} · flees below ${ratioPct(k.lines.flee_below)} · potions first below ${ratioPct(k.lines.potion_first)} · HP now ${ratioPct(hp)}`));
  const spare = k.sp - k.heal_reserve_sp;
  rows.push(internalsRow("SP budget", `${k.sp}/${k.maxsp}`, spare < 0 ? "bad" : "", `keeps ${k.heal_reserve_sp} SP for three heals · ${Math.max(0, spare)} spare${k.spell_budget_sp != null ? ` · spell ledger ${k.spell_budget_sp} SP` : ""}`));
  if (k.farm_cone) rows.push(internalsRow("Farm cone", "", "", castLine(k.farm_cone)));
  if (k.walk_cone) rows.push(internalsRow("Walk cone", k.walk_cone.holding ? "holding" : "", "", `${k.walk_cone.split ? `split ${k.walk_cone.split.targets}: ${k.walk_cone.split.reason} · ` : ""}${castLine(k.walk_cone.helper)}`));
  rows.push(node("h3", "", "Threats in view"));
  const flagClass = { dangerous: "bad", "out of league": "bad", outclassed: "good", "in reach": "warn" };
  for (const t of k.threats) rows.push(internalsRow(`${t.name}${t.target ? " (target)" : ""}`, t.rating, flagClass[t.rating] || "", `${t.distance} tile${t.distance === 1 ? "" : "s"} · level ${t.level ?? "unknown"}`));
  if (!k.threats.length) rows.push(node("span", "muted", "No hostile in view."));
  if (k.players_in_view) rows.push(node("small", "muted", `${k.players_in_view} hostile player${k.players_in_view === 1 ? "" : "s"} in view (never rated or named)`));
  if (k.casts.length) rows.push(node("small", "muted", `Last casts: ${k.casts.map(c => `${c.spell} ${agoText(c.time)}`).join(", ")}`));
  rows.push(node("h3", "", "Casts, splits and flights"), ...decisionRows(k.decisions, "No cast, split or flight in the ledger yet."));
  return rows;
}
function internalsLearning(l, i, r) {
  const rows = [];
  if (l.error) rows.push(node("span", "muted", l.error));
  if (r && r.character_loaded) {
    const top = (r.subjects || []).slice(0, 5);
    rows.push(internalsRow("Learned route costs", `${r.learned || 0} subjects`, "", top.length ? top.map(s => `${s.subject} ${learnedCost(s.cost_seconds)}`).join(", ") : "nothing learned yet (all of them: Routes tab)"));
  }
  for (const v of l.voyage_refusals || []) rows.push(internalsRow(v.subject, "voyage refused", "warn", `${blockSpan(v.remaining_seconds)} left, unless her unlocks changed · ${v.reason}`));
  for (const s of l.xp_strikes || []) rows.push(internalsRow(s.spot, `${s.strikes} XP strike${s.strikes === 1 ? "" : "s"}`, "warn", s.ratio != null ? `last ${ratioPct(s.ratio)} of the predicted XP` : ""));
  if (!(l.voyage_refusals || []).length && !(l.xp_strikes || []).length) rows.push(node("span", "muted", "No voyage refusal or XP strike."));
  rows.push(node("h3", "", "Interpreter"));
  if (!i || !i.active) rows.push(node("span", "muted", "Interpreter off: nothing is read by a model."));
  else {
    rows.push(internalsRow(i.model, `${i.queue}/${i.queue_limit} queued`, "", `${i.sent} sent · ${i.answered} answered · ${i.facts} kept · ${i.discarded} discarded${i.no_answer ? ` · ${i.no_answer} no answer` : ""} · ${i.dropped} dropped${i.backoff_until ? ` · backing off until ${agoText(i.backoff_until)}` : ""}`));
    const why = { kept: "kept", rejected: "no fact validated", skipped: "refused too often: skipped", "no-answer": "no answer: reasoning took the token budget", none: "no fact in the answer" };
    for (const e of i.recent || []) rows.push(internalsRow(`${e.source}${e.name ? `: ${e.name}` : ""}`, e.outcome, e.outcome === "kept" ? "good" : e.outcome === "none" ? "" : "warn", `${agoText(e.at)} · ${why[e.outcome] || e.outcome}${e.kept.length ? ` · ${e.kept.join("; ")}` : ""}${e.new !== e.kept.length && e.kept.length ? ` (${e.new} new)` : ""}${e.discarded && e.outcome !== "skipped" ? ` · ${e.discarded} discarded (not named in the text, unknown to her or not a hypothesis kind)` : ""}`));
    if (!(i.recent || []).length) rows.push(node("span", "muted", "No reading answered since start."));
  }
  return rows;
}
// Her text embeddings (embeddings.py), read-only: on or off, the worker's
// queues, vectors per kind, skipped near-duplicate reports, errors, and her
// past situations most like the one now (information only: nothing decides
// a fight from them). Built with node() and textContent only.
function internalsEmbeddings(e, situations) {
  const rows = [node("h3", "", "Embeddings")];
  if (!e || !e.active) { rows.push(node("span", "muted", "Embeddings off: no text is embedded (the owner sets --embed-url); every feature works as without them.")); return rows; }
  const counts = Object.entries(e.counts || {}).map(([k, n]) => `${k} ${n.current}${n.stale ? ` (+${n.stale} of another model)` : ""}`).join(", ");
  rows.push(internalsRow(e.model, `${e.queue}/${e.queue_limit} queued`, e.backoff_until ? "warn" : "good", `${e.sent} requests · ${e.embedded} texts embedded · ${e.reused} reused · ${e.searches} searches · ${e.checks} reports to judge · ${e.offers} dialogs waiting${e.withheld ? ` · ${e.withheld} withheld by the screen` : ""}${e.dropped ? ` · ${e.dropped} dropped` : ""}${e.backoff_until ? ` · backing off until ${agoText(e.backoff_until)}` : ""}`));
  rows.push(node("small", "muted", `Vectors: ${counts || "none yet"}${e.last_sweep_at ? ` · last sweep ${agoText(e.last_sweep_at)}` : ""}`));
  if (e.errors) rows.push(node("small", "muted", `${e.errors} error${e.errors === 1 ? "" : "s"}, last: ${e.last_error}${e.last_error_at ? ` (${agoText(e.last_error_at)})` : ""}`));
  for (const s of e.skips || []) rows.push(internalsRow(`Report #${s.item}`, "held", "warn", `near-duplicate of open issue #${s.matched} · similarity ${s.similarity} · ${agoText(s.at)}`));
  rows.push(node("h3", "", "Similar past situations"));
  const hits = (situations && situations.hits) || [];
  for (const h of hits) rows.push(internalsRow((h.meta && h.meta.what) || h.kind, `${Math.round(h.similarity * 100)}%`, "", `${agoText(h.at)} · ${h.text}`));
  if (!hits.length) rows.push(node("span", "muted", situations && situations.pending ? "Looking up…" : "None found yet."));
  if (situations && situations.text) rows.push(node("small", "muted", `Now: ${situations.text} (information only: nothing decides a fight from these)`));
  return rows;
}
function internalsHealth(h) {
  if (h.error) return [node("span", "muted", h.error)];
  const rows = [];
  const l = h.loop;
  rows.push(l ? internalsRow("Event loop", `${l.stalls} stall${l.stalls === 1 ? "" : "s"}`, l.stalls ? "warn" : "good", `last lag ${Math.round(l.last * 1000)} ms · worst ${l.worst.toFixed(1)} s · checked every ${l.interval} s, a stall is over ${l.threshold} s`) : node("span", "muted", "Loop watchdog not running."));
  const p = h.planner;
  rows.push(internalsRow(`Planner worker ${p.generation || "—"}`, p.running_seconds != null ? "running" : p.alive ? "idle" : "not started", p.running_seconds != null && p.running_seconds > 30 ? "warn" : "", `${p.running_seconds != null ? `job running ${p.running_seconds} s · ` : ""}${p.queued} queued · ${p.outstanding} outstanding`));
  for (const b of h.background_plans) rows.push(internalsRow(`${b.plan}`, b.done ? "done" : "planning", "", `${b.task}${b.running_seconds != null ? ` · ${b.running_seconds} s` : ""}`));
  if (h.shadow_jobs.length) rows.push(node("small", "muted", `Shadow jobs: ${h.shadow_jobs.join(", ")}`));
  rows.push(node("h3", "", "Stalls per hour (ledger)"));
  const most = Math.max(1, ...h.stalls.map(s => s.total));
  for (const s of h.stalls) {
    const row = node("div", "stall-hour"), bar = node("span", "stall-bar");
    bar.style.width = `${Math.round(s.total / most * 100)}%`;
    row.append(node("time", "", new Date(s.hour * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })), bar, node("small", "", `${s.total}: ${Object.entries(s.sources).map(([k, n]) => `${n} ${k}`).join(", ")}`));
    rows.push(row);
  }
  if (!h.stalls.length) rows.push(node("span", "muted", "No stall in the ledger's last 24 hours."));
  return rows;
}
let lastInternalsSig = "";
function renderInternals() {
  const d = slow.internals;
  const sig = JSON.stringify([d ?? null, slow.interpreter ?? null, slow.embeddings ?? null, (slow.route_learned || {}).learned]);
  if (sig === lastInternalsSig) return;
  lastInternalsSig = sig;
  if (!d || d.error) {
    for (const id of ["plan", "combat", "learning", "health"]) $(`#internals-${id}`).replaceChildren(node("span", "muted", d ? d.error : "Not available."));
    return;
  }
  $("#internals-plan").replaceChildren(...internalsPlan(d.plan));
  $("#internals-combat").replaceChildren(...internalsCombat(d.combat));
  $("#internals-learning").replaceChildren(...internalsLearning(d.learning, slow.interpreter, slow.route_learned), ...internalsEmbeddings(slow.embeddings, d.learning.similar_situations));
  $("#internals-health").replaceChildren(...internalsHealth(d.health));
}
// ---------- voyages (read-only; docs/ROUTING.md P4) ----------
// NPC voyages and quest-gated exits, built with node() and text only.
let lastVoyageSig = "";
function renderVoyages() {
  const d = slow.dialogue_edges, sig = JSON.stringify(d ?? null);
  if (sig === lastVoyageSig) return;
  lastVoyageSig = sig;
  if (!d) return $("#voyages").replaceChildren(node("span", "muted", "Not available."));
  const rows = [node("small", "muted", d.enabled ? "dialogue_edges on: her routes may use the voyages offered below." : "dialogue_edges off: her routes use no voyage and every quest-gated exit stays as before.")];
  for (const v of d.voyages || []) {
    const row = node("div", "quest");
    row.append(node("strong", "", `${v.npc}: ${v.source} → ${v.destination}`), node("span", `flag ${v.status === "offered" ? "good" : ""}`.trim(), v.status));
    const notes = [...(v.requires || []), ...(v.side_effects || []).map(x => `side effect: ${x}`), v.interface];
    row.append(node("small", "", notes.join(" · ")));
    rows.push(row);
  }
  for (const g of d.gated_exits || []) {
    const row = node("div", "quest");
    row.append(node("strong", "", `exit ${g.exit}`), node("span", "flag", g.open == null ? "flag off" : g.open ? "open" : "closed"), node("small", "", (g.requires || []).join(" · ")));
    rows.push(row);
  }
  if (d.error) rows.push(node("small", "muted", d.error));
  $("#voyages").replaceChildren(...rows);
}
// ---------- equipment (read-only) ----------
// Effective item stats per gear family, built from DOM nodes and text only.
// node() is shared with the Knowledge tab above.
const signed = v => (v > 0 ? `+${v}` : `${v}`);
function gearPiece(title, r) {
  const piece = node("div", "gear-piece");
  const head = node("div", "gear-piece-head");
  head.append(node("span", "muted", title), node("strong", null, r.name));
  if (r.source === "archetype") head.append(node("span", "flag", "not examined"));
  else if (r.source === "unknown") head.append(node("span", "flag warn", "unknown"));
  head.append(node("span", "gear-scores", `current ${r.old_score} · effective ${r.new_score ?? "—"}`));
  piece.append(head);
  if ((r.stats || []).length) {
    const stats = node("ul", "gear-stats");
    for (const [label, value] of r.stats) stats.append(node("li", null, `${label} ${value}`));
    piece.append(stats);
  } else if (r.source !== "unknown") piece.append(node("span", "muted", "Adds no stats when worn."));
  if ((r.notes || []).length) {
    const notes = node("ul", "gear-notes");
    for (const note of r.notes) notes.append(node("li", null, note));
    piece.append(notes);
  }
  return piece;
}
let lastEquipSig = "";
function renderEquipment() {
  const e = slow.equipment, sig = JSON.stringify(e || null);
  if (sig === lastEquipSig) return;
  lastEquipSig = sig;
  const box = $("#equipment"), shadow = $("#equipment-shadow");
  const families = (e && e.families) || [];
  $("#equipment-summary").textContent = e ? `${e.examined} examined this session` : "";
  box.replaceChildren(...families.map(f => {
    const card = node("div", f.diverges ? "gear-family diverges" : "gear-family");
    const head = node("div", "gear-head");
    head.append(node("b", null, f.label));
    if (f.diverges) head.append(node("span", "flag warn", "scores disagree"));
    card.append(head);
    for (const w of f.worn) card.append(gearPiece("Worn", w));
    if (!f.worn.length) card.append(node("span", "muted", "Nothing worn."));
    if (f.candidate) {
      card.append(gearPiece("Best carried", f.candidate));
      if (f.deltas.length) {
        const deltas = node("ul", "gear-deltas");
        for (const [label, value] of f.deltas) deltas.append(node("li", value > 0 ? "delta up" : "delta down", `${label} ${signed(value)}`));
        card.append(deltas);
      }
    }
    if (f.diverges) {
      const choice = c => (c ? `put on ${c.name}` : "keep what she wears");
      card.append(node("div", "gear-shadow", `Current scoring would ${choice(f.old_choice)}; effective stats would ${choice(f.new_choice)}.`));
    }
    return card;
  }));
  if (e && e.error) box.append(node("span", "warn-text", e.error));
  else if (!families.length) box.append(node("span", "muted", "No gear carried."));
  const log = [...((e && e.shadow) || [])].reverse();
  shadow.replaceChildren(...log.map(x => {
    const row = node("div", "act");
    row.append(node("time", null, new Date(x.time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })), node("b", null, "gear-shadow"), node("span", null, x.detail));
    return row;
  }));
  if (!log.length) shadow.append(node("span", "muted", "No comparison logged yet."));
}

// ---------- terrain (read-only; docs/LEARNING_AND_FEEDBACK.md 4.7) ----------
// Her fights by terrain, built from DOM nodes and text only with node().
const FEATURE_LABELS = { corridor: "Corridor", doorway: "Doorway", room: "Room", open: "Open ground", unknown: "Unknown" };
const OUTCOME_FLAGS = { won: "flag good", retreated: "flag warn", recalled: "flag warn", died: "flag bad" };
let terrainBusy = false, lastTerrainSig = "";
async function pollTerrain() {
  if (terrainBusy) return;
  terrainBusy = true;
  try {
    const r = await fetch("/api/terrain?limit=20", { cache: "no-store" });
    if (r.ok) renderTerrain(await r.json());
  } finally { terrainBusy = false; }
}
function renderTerrain(t) {
  const sig = JSON.stringify(t);
  if (sig === lastTerrainSig) return;
  lastTerrainSig = sig;
  $("#terrain-summary").textContent = `${(t.total || 0).toLocaleString()} fight${t.total === 1 ? "" : "s"} kept` +
    (t.terrain_known ? "" : " · world graph unavailable: features unknown") +
    (t.busy ? " · the database is busy; try again shortly" : "");
  const rates = (t.rates || []).map(r => {
    const row = node("div", "quest");
    row.append(node("strong", "", `${FEATURE_LABELS[r.feature] || r.feature} · ${r.attackers === 3 ? "3+" : r.attackers} at once${r.ranged ? " · ranged in view" : ""}`),
      node("span", r.death_rate > 0 ? "flag bad" : "flag", `${Math.round((r.death_rate || 0) * 100)}% deaths`),
      node("small", "", `${r.fights} fight${r.fights === 1 ? "" : "s"} · ${r.damage_per_second == null ? "no time" : `${r.damage_per_second} damage/s`}`));
    return row;
  });
  $("#terrain-rates").replaceChildren(...(rates.length ? rates : [node("span", "muted", "No fights recorded yet.")]));
  const when = s => new Date(s * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const fights = (t.fights || []).map(f => {
    const row = node("div", "reading");
    const head = node("div", "reading-head");
    head.append(node("b", "", FEATURE_LABELS[f.feature] || f.feature), node("span", "", `reach ${f.reach ?? "?"}`),
      node("span", OUTCOME_FLAGS[f.outcome] || "flag", f.outcome), node("time", "", when(f.ended)));
    row.append(head);
    const parts = [`${f.peak_attackers} at once`, `${f.damage_taken} damage in ${Math.round(f.seconds)} s`];
    if (f.ranged_attackers) parts.push(`${f.ranged_attackers} ranged in view, ${f.ranged_covered} covered`);
    if (f.kills) parts.push(`${f.kills} killed`);
    if (f.players_in_view) parts.push(`${f.players_in_view} player${f.players_in_view === 1 ? "" : "s"} in view`);
    row.append(node("p", "", parts.join(" · ")), node("small", "", `${f.map} (${f.x}, ${f.y})`));
    return row;
  });
  $("#terrain-fights").replaceChildren(...fights);
}

// ---------- watching the owner (read-only; docs/LEARNING_AND_FEEDBACK.md 4.14) ----------
// The operator character's fights she watched, built with node() only.
let ownerWatchBusy = false, lastOwnerWatchSig = "";
async function pollOwnerWatch() {
  if (ownerWatchBusy) return;
  ownerWatchBusy = true;
  try {
    const r = await fetch("/api/owner-watch?limit=20", { cache: "no-store" });
    if (r.ok) renderOwnerWatch(await r.json());
  } catch { /* offline: the next poll retries */ } finally { ownerWatchBusy = false; }
}
function renderOwnerWatch(w) {
  const sig = JSON.stringify(w);
  if (sig === lastOwnerWatchSig) return;
  lastOwnerWatchSig = sig;
  const state = !w.operator_configured ? "no operator character configured" :
    !w.enabled ? "off (watch_owner flag)" : w.engaged ? "watching a fight" : w.in_view ? "in view" : "not in view";
  $("#owner-watch-summary").textContent = `${state} · ${(w.total || 0).toLocaleString()} kept` +
    (w.shared_dropped ? ` · ${w.shared_dropped} shared dropped` : "") +
    (w.busy ? " · the database is busy; try again shortly" : "");
  const when = s => new Date(s * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const rows = (w.observations || []).map(o => {
    const row = node("div", "reading");
    const head = node("div", "reading-head");
    head.append(node("b", "", FEATURE_LABELS[o.feature] || o.feature), node("span", "", `reach ${o.reach ?? "?"}`),
      node("span", o.kills ? "flag good" : "flag", `${o.kills} killed`), node("time", "", when(o.ended)));
    row.append(head);
    const kinds = (o.kinds || []).map(k => `${k[0]}${k[1] ? ` (${k[1]})` : ""}`).join(", ");
    const parts = [`${o.peak_adjacent} next to it at once`, `${o.damage_dealt} dealt in ${o.hits_dealt} hits`,
      `${o.damage_taken} taken in ${o.hits_taken}`, `${Math.round(o.seconds)} s`];
    if (o.ranged_hits) parts.push(`${o.ranged_hits} ranged hit${o.ranged_hits === 1 ? "" : "s"}, stepped after ${o.stepped_after_ranged}`);
    if (o.hp_before != null) parts.push(`HP ${o.hp_before}% before, ${o.hp_low}% lowest, ${o.hp_after}% after`);
    if (o.owner_died) parts.push("it died");
    if (o.gap_seconds != null) parts.push(`${Math.round(o.gap_seconds)} s since the last fight`);
    row.append(node("p", "", parts.join(" · ")));
    if (kinds) row.append(node("p", "", kinds));
    row.append(node("small", "", `${o.map} (${o.x}, ${o.y})`));
    return row;
  });
  $("#owner-watch").replaceChildren(...(rows.length ? rows : [node("span", "muted", "No fights watched yet.")]));
}

// ---------- feedback drafts (read-only) ----------
// Her feedback queue (feedback.py), built from DOM nodes and text only: a
// body is shown as the plain Markdown text that would be filed, never
// rendered. Read-only by design: the running bot queues every screened item,
// only the separate filer files and updates issues, and the owner rejects or
// edits with `atrinik-playtester feedback` on CT130.
const FEEDBACK_KIND_LABELS = { bug: "Bug", hint: "Hint", balance: "Balance", qol: "Quality of life", clarity: "Clarity" };
// Every status, in the order the summary counts them.
const FEEDBACK_STATUSES = ["draft", "approved", "checking", "filing", "needs-review", "failed", "filed", "filed-unlabelled", "fixed", "closed", "rejected", "duplicate", "snoozed", "withdrawn"];
const FEEDBACK_STATUS_LABELS = { approved: "queued", "needs-review": "needs review (queued again)", "filed-unlabelled": "filed without labels", fixed: "fixed (closed as completed)", closed: "closed", withdrawn: "withdrawn (no longer true)" };
const FEEDBACK_WARN = new Set(["failed", "filed-unlabelled", "needs-review"]);
const feedbackOpen = new Set();
let feedbackBusy = false, lastFeedbackSig = "";
function fillSelect(select, first, values, label) {
  const chosen = select.value, sig = values.join(",");
  if (select.dataset.sig === sig) return;
  select.replaceChildren(node("option", "", first), ...values.map(x => { const o = node("option", "", label(x)); o.value = x; return o; }));
  select.firstChild.value = "";
  select.value = values.includes(chosen) ? chosen : "";
  select.dataset.sig = sig;
}
async function pollFeedback() {
  if (feedbackBusy) return;
  feedbackBusy = true;
  try {
    const kind = $("#feedback-kind").value, repo = $("#feedback-repo").value;
    const r = await fetch(`/api/feedback?limit=200${kind ? `&kind=${encodeURIComponent(kind)}` : ""}${repo ? `&repo=${encodeURIComponent(repo)}` : ""}`, { cache: "no-store" });
    if (r.ok) renderFeedback(await r.json());
  } finally { feedbackBusy = false; }
}
function renderFeedback(f) {
  const sig = JSON.stringify(f);
  if (sig === lastFeedbackSig) return;
  lastFeedbackSig = sig;
  fillSelect($("#feedback-kind"), "All kinds", f.kinds || [], x => FEEDBACK_KIND_LABELS[x] || x);
  fillSelect($("#feedback-repo"), "All repositories", f.repos || [], x => x);
  const counts = f.counts || {}, total = s => Object.values(counts[s] || {}).reduce((a, b) => a + b, 0);
  const shown = [...FEEDBACK_STATUSES, ...Object.keys(counts).filter(s => !FEEDBACK_STATUSES.includes(s))].filter(s => total(s)).map(s => `${total(s)} ${FEEDBACK_STATUS_LABELS[s] || s}`);
  $("#feedback-summary").textContent = `${shown.join(" · ") || "No items"} · read-only: she files every screened item and keeps its issue up to date; reject or edit with "atrinik-playtester feedback" on CT130; the body below is the Markdown copy to file by hand` +
    (f.busy ? " · the database is busy; try again shortly" : "");
  const day = t => new Date(t * 1000).toLocaleDateString([], { year: "numeric", month: "short", day: "numeric" });
  const rows = (f.items || []).map(x => {
    const item = node("div", "feedback-item");
    const head = node("div", "reading-head");
    head.append(node("b", "", FEEDBACK_KIND_LABELS[x.kind] || x.kind), node("strong", "", x.title),
      node("span", x.withheld || FEEDBACK_WARN.has(x.status) ? "flag warn" : "flag", x.withheld ? "withheld" : (FEEDBACK_STATUS_LABELS[x.status] || x.status)), node("span", "flag", `×${x.occurrences}`));
    item.append(head);
    item.append(node("small", "", [x.repo, x.short_fingerprint, `${x.days} day${x.days === 1 ? "" : "s"}`, `first ${day(x.first_seen)}`, `last ${day(x.last_seen)}`, (x.labels || []).join(", ")].filter(Boolean).join(" · ")));
    if (x.issue_url) item.append(node("small", "", `Issue: ${x.issue_url}`));
    if (x.previous_issue_url) item.append(node("small", "", `Came back after: ${x.previous_issue_url}`));
    if (x.synced_at) item.append(node("small", "", `Issue last updated ${day(x.synced_at)}${x.synced_version ? ` (version ${x.synced_version})` : ""}`));
    if (x.status === "fixed" && x.fixed_version) item.append(node("small", "", `Filed again only if it comes back after ${x.fixed_version}`));
    if ((x.remote_candidates || []).length) item.append(node("small", "", `Possibly related: ${x.remote_candidates.join(", ")}`));
    if (x.error && !x.withheld) item.append(node("small", "", `Filer: ${x.error}`));
    const details = node("details");
    details.open = feedbackOpen.has(x.id);
    details.addEventListener("toggle", () => { if (details.open) feedbackOpen.add(x.id); else feedbackOpen.delete(x.id); });
    const body = x.withheld ? "Withheld: its text names a private term (a player, her account or the server). It is shown again only once she renders it again without one." : x.body_md;
    details.append(node("summary", "", "Body as it would be filed"), node("pre", "feedback-body", body));
    item.append(details);
    return item;
  });
  $("#feedback").replaceChildren(...(rows.length ? rows : [node("span", "muted", "No drafts.")]));
}
$("#feedback-kind").onchange = pollFeedback;
$("#feedback-repo").onchange = pollFeedback;

// ---------- Mind (the read-only overview; docs/DASHBOARD.md) ----------
// Her status, decisions, knowledge, lessons, model health, feedback and
// guidance on one page. Built with node() and textContent only, never
// markup: every text here comes from her memory or the server. Nothing
// here posts anything.
const VIEW_KEY = "observer.view";
const mind = { knowledge: null, feedback: null, sera: null, busy: false, at: 0, graph: null, selected: "", kept: {}, since: 0, loreSig: "", slowSig: "", group: "place" };
try { if (localStorage.getItem("observer.graph-group") === "topic") mind.group = "topic"; } catch { /* private mode */ }
// The most rows of each list /api/knowledge sends (web_server.WORLD_LIMIT):
// pollMind asks for that many, which is all she has.
const ROW_LIMIT = 10000;
function mindShown() { return document.body.classList.contains("view-mind"); }
function setView(view, save = true, init = false) {
  const showMind = view !== "live";
  document.body.classList.toggle("view-mind", showMind);
  document.body.classList.toggle("view-live", !showMind);
  $$("[data-view]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.view === (showMind ? "mind" : "live"))));
  if (save) { try { localStorage.setItem(VIEW_KEY, showMind ? "mind" : "live"); } catch { /* private mode: not kept */ } }
  if (showMind) { mind.slowSig = ""; mind.nowSig = ""; renderMindNow(); renderMindSlow(); renderMindGuidance(); pollMind(true); showOnMap(); return; }
  // Back to the map: it refits, and an open panel refreshes (and an open
  // Chat panel is read), as when a drawer opens. At load, classes only:
  // the panels poll on their own once the script has loaded.
  showOnMap();
  if (init) return;
  if (document.body.classList.contains("right-open")) panelShown(activeTab());
  else layoutChanged();
}
$$("[data-view]").forEach(b => (b.onclick = () => setView(b.dataset.view)));
$("#m-map-open").onclick = () => setView("live");

const when = t => new Date(t * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const clock = t => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
// A map path as a place name: its last part, words spaced.
// A map path as a place name: the map's own name once she has stood on
// it, else its file name, words spaced.
const mapNames = new Map();
const placeName = path => { if (mapNames.has(path)) return mapNames.get(path); const last = String(path || "").split("/").filter(Boolean).pop() || ""; return last.replace(/_/g, " ") || "Unknown place"; };
function ago(t) {
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 90 ? `${Math.round(s)} s ago` : s < 5400 ? `${Math.round(s / 60)} min ago` : s < 172800 ? `${Math.round(s / 3600)} h ago` : `${Math.round(s / 86400)} days ago`;
}
function span(s) { s = Math.max(0, s); return s < 5400 ? `${Math.round(s / 60)} min` : `${Math.round(s / 3600)} h`; }
const empty = text => node("span", "muted", text);
function fill(el, rows, none) { el.replaceChildren(...(rows.length ? rows : [empty(none)])); }
// A labelled row: <dt>label</dt><dd>value</dd>.
function fact(dl, label, value, cls) { if (value == null || value === "") return; dl.append(node("dt", "", label), node("dd", cls || "", value)); }

// ----- Now -----
// bar() as nodes: a label and a bar whose width is set through CSSOM.
function vitalNode(label, value, max, cls) {
  const pct = Math.max(0, Math.min(100, ((+value || 0) / Math.max(1, +max || 1)) * 100));
  const row = node("div", "vital"), track = node("div", `bar ${cls}${cls === "hp" && pct < 30 ? " low" : ""}`), fillBar = node("i");
  fillBar.style.width = `${pct}%`;
  track.append(fillBar, node("span", "", `${value ?? "—"} / ${max ?? "—"}`));
  row.append(node("b", "", label), track);
  return row;
}
function carriedLoad() {
  const carried = (live.inventory || []).reduce((sum, i) => sum + (+i.weight || 0) * Math.max(1, +i.quantity || 1), 0);
  const limit = +(live.stats || {}).weight_limit || 0;
  return limit > 0 ? `${carried.toFixed(1)} of ${limit.toFixed(0)} kg (${Math.round((carried / limit) * 100)}%)` : `${carried.toFixed(1)} kg`;
}
function renderMindNow() {
  const s = live.stats || {}, m = live.map || {}, lp = live.level_progress || {};
  if (m.path && m.name) mapNames.set(m.path, clean(m.name));
  if (!mindShown()) return;
  // A new map of hers: the graph marks (and first opens) where she is.
  if (m.path && mind.knowledge && mind.model && mind.hereAt !== m.path) { mind.hereAt = m.path; renderMindKnowledge(); }
  // Rebuilt only when what it shows changes, not on every pulse.
  const t0 = live.task, a0 = live.current_action, tg0 = live.target;
  const sig = JSON.stringify([s.hp, s.maxhp, s.sp, s.maxsp, s.food, s.level, s.speed, s.weapon_speed, s.weight_limit, lp.progress_percent, lp.next_experience, lp.remaining_experience, live.character, live.phase, m.name, m.region, m.x, m.y,
    t0 && [t0.name, t0.status, t0.error, (t0.trace || []).map(x => x.name)], live.last_task && [live.last_task.name, live.last_task.status], a0 && [a0.action, a0.detail], tg0 && [tg0.id, tg0.name, tg0.hp, tg0.combat], (live.inventory || []).length, carriedLoad()]);
  if (sig === mind.nowSig) return;
  mind.nowSig = sig;
  $("#m-vitals").replaceChildren(vitalNode("HP", s.hp, s.maxhp, "hp"), vitalNode("SP", s.sp, s.maxsp, "sp"), vitalNode("Food", s.food, 999, "food"));
  const dl = $("#m-status");
  dl.replaceChildren();
  fact(dl, "Character", `${live.character || "No character"} · ${live.phase === "playing" ? "playing" : live.phase || "offline"}`);
  fact(dl, "Level", s.level == null ? "" : `${s.level}${lp.next_experience == null ? "" : ` · ${lp.progress_percent ?? 0}% to the next (${(+lp.remaining_experience || 0).toLocaleString()} XP to go)`}`);
  fact(dl, "Where", m.name ? `${clean(m.name)}${m.region ? ` · ${m.region}` : ""}${m.x == null ? "" : ` (${m.x}, ${m.y})`}` : "No map");
  const t = live.task, steps = t && t.trace || [], leaf = steps[steps.length - 1];
  fact(dl, "Task", t ? `${t.name} · ${t.status}${leaf && leaf !== steps[0] ? ` · ${leaf.name}` : ""}${t.error ? ` · ${t.error}` : ""}` : `Idle${live.last_task ? ` (last: ${live.last_task.name}, ${live.last_task.status})` : ""}`, t && t.error ? "warn-text" : "");
  const a = live.current_action;
  fact(dl, "Doing", a ? `${decisionWords(a.action)}${a.detail ? ` · ${a.detail}` : ""}` : "");
  const tg = live.target;
  fact(dl, "Target", tg && tg.id ? `${tg.name} · ${tg.hp ?? "?"}% HP${tg.combat ? " · fighting" : ""}` : "");
  fact(dl, "Speed", s.speed == null ? "" : `${(+s.speed).toFixed(2)} moves${s.weapon_speed ? ` · a weapon swing every ${(+s.weapon_speed).toFixed(1)} s` : ""}`);
  fact(dl, "Load", carriedLoad());
}

// ----- Decisions -----
// Her ledger's codes in plain words; an unknown code is shown spaced out.
const DECISION_WORDS = {
  "retreat-choice": "Chose where to retreat", "melee-kite": "Stepped back from a melee attacker",
  "melee-kite-gap": "Kept her distance from a melee attacker", "farm-pack-split": "Split a pack to fight fewer at once",
  "combat-lesson": "Learned a combat lesson", "combat-lesson-suggestion": "Suggested a change to her heal or flee line",
  "navigation-occupant-blocked": "A creature stood in her way", "navigation-door-step": "Stepped through a door",
  "navigation-target-commit": "Committed to a target on her way", "navigation-transit-hold-fire": "Held fire while passing through",
  "navigation-cornered-fight": "Fought because she was cornered", "navigation-pack-avoid": "Walked around a pack",
  "threat-origin-retired": "Stopped watching an old threat", "corpse-probe-queued": "Queued a corpse to loot",
  "route-shadow-diverge": "Her learned route costs would have chosen another way", "gear-shadow": "Compared her gear by its real stats",
  "patrol-hold": "Waited for a patrol to pass", "emergency-recall-held": "Held back an emergency recall",
  "pursued-stand": "Turned to fight a pursuer", "progress-checkpoint": "Saved her progress", "recall-wand-charges": "Counted her recall charges",
  "lock-trial-shadow": "Weighed trying a lock", "farm-underperforming": "Noticed a farm spot paying less than expected",
  "farm-spot-selected": "Chose a farm spot", "farm-spot-encounter": "Met something at her farm spot", "build-choice": "Chose a combat build",
  "route-variety": "Took a different route for variety", "task-start": "Started a task", death: "Died", command: "Ran a command",
};
// Steps she takes many times a minute: folded unless "Show routine" is on.
const ROUTINE = new Set(["navigation-occupant-blocked", "navigation-door-step", "melee-kite", "melee-kite-gap", "command", "corpse-probe-queued", "patrol-hold", "threat-origin-retired", "route-shadow-diverge", "gear-shadow", "lock-trial-shadow", "recall-wand-charges", "navigation-target-commit"]);
function decisionWords(code) {
  const text = DECISION_WORDS[code] || String(code || "").replace(/[-_]+/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}
const CHOICE_KINDS = { examine: "What to examine next", conclusion: "What to do with an item", gear: "What to wear", farm: "Where to farm", build: "Which combat build" };
const CHOICE_SOURCES = { model: "her model", rules: "her rules", owner: "your override" };
function renderMindChoices() {
  const c = slow.choices;
  if (!c) { $("#m-choices-summary").textContent = ""; fill($("#m-choices"), [], "No model choices yet."); return; }
  const total = k => Object.values(c.counts || {}).reduce((n, v) => n + (v[k] || 0), 0);
  $("#m-choices-summary").textContent = c.active
    ? `Choices within her safe bounds: ${total("model")} by her model (${c.model}), ${total("rules")} by her rules, ${total("owner")} by you.`
    : "Model choices are off: her rules decide.";
  const rows = (c.recent || []).slice(0, 6).map(r => {
    const row = node("div", "reading m-choice");
    const head = node("div", "reading-head");
    head.append(node("b", "", CHOICE_KINDS[r.kind] || r.kind), node("span", "", r.did || r.pick), node("span", `flag${r.source === "model" ? " good" : ""}`, CHOICE_SOURCES[r.source] || r.source), node("time", "", clock(r.at)));
    row.append(head);
    if (r.reason) row.append(node("p", "", `Why: ${clean(r.reason)}`));
    const options = (r.options || []).map(o => o.label + (o.bound ? ` (not allowed: ${o.bound})` : "")).join(" · ");
    const differs = r.rules_pick && r.model_pick && r.rules_pick !== r.model_pick;
    const ruled = differs ? (r.options || []).find(o => o.id === r.rules_pick) : null;
    if (differs) row.append(node("small", "", `Her rules would have picked ${ruled ? ruled.label : r.rules_pick}.`));
    // The options, folded: a long list of gear would bury the reasons.
    const more = node("details", "m-options");
    more.append(node("summary", "", `${(r.options || []).length} options${r.cause ? ` · ${r.cause}` : ""}`), node("small", "", options));
    row.append(more);
    return row;
  });
  fill($("#m-choices"), rows, "No model choices yet.");
}
function renderMindLedger() {
  const routine = $("#m-routine").checked;
  // Newest first; a run of the same step collapses into one row.
  const rows = [];
  let last = null;
  for (const d of [...(slow.decisions || [])].reverse()) {
    if (!routine && ROUTINE.has(d.action)) continue;
    if (last && last.action === d.action && last.detail === d.detail) { last.n += Math.max(1, +d.count || 1); continue; }
    if (rows.length >= 40) break;
    last = { ...d, n: Math.max(1, +d.count || 1) };
    rows.push(last);
  }
  fill($("#m-ledger"), rows.map(d => {
    const row = node("div", `act m-act${d.action === "death" ? " bad" : ""}`);
    row.append(node("time", "", clock(d.time)), node("b", "", `${decisionWords(d.action)}${d.n > 1 ? ` ×${d.n}` : ""}`));
    const why = node("span", "", d.detail || "");
    if (d.map) why.append(node("span", "muted", `${d.detail ? " · " : ""}${placeName(d.map)}`));
    row.append(why);
    row.title = d.task ? `${d.action} · ${d.task}` : d.action;
    return row;
  }), routine ? "No decisions yet." : "No decisions beyond routine steps yet; tick Show routine.");
}
$("#m-routine").onchange = renderMindLedger;

// ----- How she did (review.py) -----
// Two reports a day, made by code. Read-only: figures and findings.
const review = { row: null, writer: null, newer: [], at: 0, busy: false };
const xpHour = n => n == null ? "—" : `${Intl.NumberFormat([], { notation: "compact", maximumFractionDigits: 1 }).format(n)} XP/h`;
const mins = m => span((m || 0) * 60);
const percent = x => `${Math.round(x * 100)}%`;
const plural = (n, one, many = `${one}s`) => `${Number(n).toLocaleString()} ${n === 1 ? one : many}`;
const STALL_WORDS = { held: "Held by something she can't see", pacing: "Pacing back and forth", circling: "Walking in circles", idle: "Standing idle" };
const DOING_WORDS = { farm: "farming", "respawn-wait": "waiting for respawns", rest: "resting", waiting: "waiting", town: "town errands", quest: "quests", hunt: "hunting", explore: "exploring", reading: "reading", errand: "other errands", recovery: "recovering", travel: "travelling", "go-here": "going where you sent her", stopped: "stopped", other: "other" };
const TRIP_WORDS = { town: "town errands", quest: "quests", key: "key hunts", explore: "exploring" };
const tripWords = k => TRIP_WORDS[k] || String(k || "").replace(/-/g, " ");
// A finding as [title, what the figures say].
function findingWords(f) {
  const v = f.figures || {};
  switch (f.code) {
    case "stall": return [`${STALL_WORDS[v.rule] || v.rule} · ${placeName(v.map)}`, `${v.times > 1 ? `${v.times} times, the longest ${mins(v.longest_minutes)}` : "Once"}, while ${DOING_WORDS[v.doing] || v.doing}.`];
    case "errand-share": return ["Much of her farming time went to errands", `${percent(v.share)} of ${v.farming_hours} farming hours was spent off the farm.`];
    case "empty-trips": return [`Trips that did nothing: ${tripWords(v.kind)}`, `${v.empty} of ${v.trips} did nothing.${(v.examples || []).length ? ` ${v.examples.join("; ")}` : ""}`];
    case "poor-farm": return [`A poor farm: ${v.farm}`, `${xpHour(v.worth)} with its errands, against ${xpHour(v.better_worth)} at ${v.better}. She spent ${mins(v.spent_minutes)} on it.`];
    case "repeat-death": return [`${plural(v.deaths, "death")} ${v.map ? `at ${placeName(v.map)}` : `from the same cause: ${v.cause}`}`, `${Number(v.xp_lost || 0).toLocaleString()} XP lost.`];
    case "xp-drop": return ["Her XP an hour dropped", `${xpHour(v.per_hour)}, against at least ${xpHour(v.before)} in both reports before.`];
    case "offline": return ["Off, disconnected or held", "Nothing was recorded in this time."];
    case "model-errors": return [`Model requests failed: ${v.user}`, `${v.failed} of ${v.sent} to ${v.model || "its model"} failed or got no answer.`];
    default: return [f.code, ""];
  }
}
const NOT_CHECKED = "a model's reading, not checked";
function reviewFinding(f, reading) {
  const row = node("div", "reading"), head = node("div", "reading-head"), [title, text] = findingWords(f);
  head.append(node("b", "", title));
  if (f.minutes) head.append(node("span", `flag${{ high: " bad", medium: " warn" }[f.severity] || ""}`, `${(f.figures || {}).at_least ? "at least " : ""}${mins(f.minutes)} lost`));
  row.append(head);
  if (text) row.append(node("p", "", text));
  if (reading) row.append(node("p", "m-review-reading", reading));
  for (const id of (f.scenes || []).slice(0, 3)) row.append(reviewScene(id));
  return row;
}
// One stall, read only when opened.
function reviewScene(id) {
  const fold = node("details", "m-options"), body = node("div", "m-review-scene");
  fold.append(node("summary", "", "What it looked like"), body);
  fold.ontoggle = async () => {
    if (!fold.open || body.childNodes.length) return;
    body.append(empty("Loading…"));
    const got = await fetch(`/api/reviews?scene=${id}`, { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null);
    const s = got && got.scene;
    if (!s) { body.replaceChildren(); fold.open = false; fold.firstChild.textContent = got && !got.busy ? "This stall is no longer kept" : "Not available; open again to retry"; return; }
    const d = s.data || {}, dl = node("dl", "m-facts");
    fact(dl, "When", `${when(s.at)}, ${mins(s.seconds / 60)}${s.count > 1 ? ` in ${s.count} parts` : ""}${s.reason ? `, ended: ${s.reason}` : ""}`);
    fact(dl, "Where", `${placeName(s.map)} (${s.x}, ${s.y})`);
    fact(dl, "Moved", `${plural(d.steps || 0, "step")} on ${plural(d.squares || 0, "square")}`);
    if (d.unseen_blows) fact(dl, "Unseen blows", d.unseen_blows);
    fact(dl, "Actions", Object.entries(d.actions || {}).slice(0, 8).map(([k, n]) => `${decisionWords(k)} ×${n}`).join(", "));
    fact(dl, "In view", (d.creatures || []).map(c => c[0]).join(", "));
    fact(dl, "Task", (d.tasks || []).map(t => t[0]).join(" > "));
    body.replaceChildren(dl);
    const said = (d.messages || []).slice(-8);
    if (said.length) body.append(node("small", "", said.map(m => clean(m[1])).join("\n")));
  };
  return fold;
}
function reviewTable(heads, rows) {
  const table = node("table", "m-models"), head = node("tr");
  heads.forEach(h => head.append(node("th", "", h)));
  table.append(node("thead"), node("tbody"));
  table.firstChild.append(head);
  for (const cells of rows) { const row = node("tr"); cells.forEach((c, i) => row.append(node("td", i ? "num" : "", c))); table.lastChild.append(row); }
  return table;
}
function renderReview() {
  const r = review.row, box = $("#m-review");
  $("#m-review-newer").disabled = !review.newer.length;
  $("#m-review-older").disabled = !r || !!r.last;
  if (!r) { fill(box, [], "No report yet. The first comes at the next 00:00 or 12:00 UTC."); return; }
  const rows = [], before = (r.previous || [])[0], facts = node("dl", "m-facts");
  rows.push(node("span", "muted small", `${when(r.from)} to ${when(r.until)}`));
  const change = before && before.per_hour && r.xp.per_hour != null ? ` (${r.xp.per_hour >= before.per_hour ? "+" : ""}${percent(r.xp.per_hour / before.per_hour - 1)} on the report before)` : "";
  fact(facts, "Played", `${r.time.played_hours} h${r.time.stopped_minutes >= 1 ? `, stopped ${mins(r.time.stopped_minutes)}` : ""}${r.time.offline_minutes >= 1 ? `, off or held ${mins(r.time.offline_minutes)}` : ""}`);
  fact(facts, "XP", r.rates ? `${xpHour(r.xp.per_hour)}${change}` : `${Number(r.xp.gained).toLocaleString()} gained. Under 2 hours of play: no rates.`);
  fact(facts, "Deaths", `${r.totals.deaths}${r.xp.lost ? `, ${Number(r.xp.lost).toLocaleString()} XP lost` : ""}${r.totals.recalls ? ` · ${plural(r.totals.recalls, "emergency recall")}` : ""}`);
  fact(facts, "Stalled", `${r.stalls.at_least ? "at least " : ""}${mins(r.stalls.minutes)}`);
  const said = r.text || {}, readings = said.readings || {};
  if (said.summary) {
    const box = node("div", "reading"), head = node("div", "reading-head");
    head.append(node("b", "", "In short"), node("span", "flag muted", NOT_CHECKED));
    box.append(head, node("p", "m-review-reading", said.summary));
    rows.push(box);
  }
  rows.push(facts, node("h3", "", "What cost her most"));
  if (Object.keys(readings).length) rows.push(node("span", "muted small", `The slanted text is ${NOT_CHECKED}.`));
  if (r.findings.length) rows.push(...r.findings.map(f => reviewFinding(f, readings[f.id]))); else rows.push(empty("Nothing stood out."));
  if (r.more_findings) rows.push(empty(`${r.more_findings} smaller ones left out.`));
  if ((said.suggestions || []).length) {
    const head = node("div", "reading-head");
    head.append(node("h3", "", "What to look at"), node("span", "flag muted", "a model's ideas, not checked"));
    rows.push(head);
    const titles = new Map(r.findings.map(f => [f.id, findingWords(f)[0]]));
    for (const s of said.suggestions) {
      const row = node("div", "reading");
      row.append(node("p", "m-review-reading", s.text), node("small", "", `About: ${s.findings.map(id => titles.get(id)).filter(Boolean).join("; ")}. It worked if this gets better: ${(s.measures || []).join(", ")}.`));
      rows.push(row);
    }
  }
  if ((r.better || []).length) {
    rows.push(node("h3", "", "Since the report before"));
    for (const b of r.better) {
      const row = node("div", "reading-head small");
      row.append(node("span", `flag${{ gone: " good", "still there": " warn" }[b.now] || ""}`, b.now), node("span", "", findingWords(b)[0]));
      rows.push(row);
    }
  }
  const more = node("details", "m-options"), body = node("div", "list");
  more.append(node("summary", "", "All figures"), body);
  body.append(reviewTable(["Time", "Spent", "Share"], r.time.activities.map(a => [DOING_WORDS[a.activity] || a.activity, mins(a.minutes), percent(a.share)])));
  if (r.farms.length) body.append(reviewTable(["Farm", "On it", "Around it", "XP/h on it", "With errands"], r.farms.map(f => [f.farm, mins(f.on_minutes), mins(f.around_minutes), xpHour(f.xp_hour), xpHour(f.worth)])));
  if (r.trips.length) body.append(reviewTable(["Trips", "Count", "Time", "Did nothing"], r.trips.map(t => [tripWords(t.kind), t.count, mins(t.minutes), t.empty])));
  if (r.versions.length) body.append(reviewTable(["Version", "Played", "XP/h", "Change", "Stalled"], r.versions.map((v, i) => [v.version, `${v.hours} h`, xpHour(v.xp_hour), v.change == null ? (i ? "too little play" : "—") : `${v.change > 0 ? "+" : ""}${percent(v.change)}`, mins(v.stall_minutes)])));
  rows.push(more);
  const help = empty("An operator has helped her at some time, so not all of her progress is her own.");
  help.id = "m-review-help";
  rows.push(help);
  box.replaceChildren(...rows);
  markReviewHelp();
}
// Her wealth can be known only after the report is drawn.
function markReviewHelp() { const help = $("#m-review-help"); if (help) help.hidden = !((live || {}).economy || {}).operator_assisted_copper; }
async function getReviews(query) {
  const got = await fetch(`/api/reviews?${query}`, { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null);
  if (got) { review.writer = got.writer; for (const [path, name] of Object.entries(got.names || {})) if (!mapNames.has(path)) mapNames.set(path, clean(name)); }
  return got;
}
// The newest, looked for every five minutes; an older one being read stays.
async function pollReview() {
  markReviewHelp();
  if (review.busy || review.newer.length || Date.now() - review.at < 300000) return;
  review.busy = true;
  try {
    const got = await getReviews("limit=1");
    if (!got || got.busy) { if (!review.row) fill($("#m-review"), [], "Her reports are unavailable; trying again shortly."); return; }
    review.at = Date.now();
    const row = got.reviews[0] || null;
    // Its words come some minutes after it.
    if (!row || !review.row || row.id !== review.row.id || !row.text !== !review.row.text) { review.row = row; renderReview(); }
  } finally { review.busy = false; }
}
$("#m-review-older").onclick = async () => {
  if (review.busy || !review.row) return;
  review.busy = true;
  try {
    const got = await getReviews(`limit=1&before=${review.row.id}`);
    if (!got || got.busy) return;
    if (got.reviews.length) { review.newer.push(review.row); review.row = got.reviews[0]; } else review.row.last = true;
    renderReview();
  } finally { review.busy = false; }
};
$("#m-review-newer").onclick = () => { if (review.busy || !review.newer.length) return; review.row = review.newer.pop(); renderReview(); };

// ----- Combat -----
const TACTIC_WORDS = { split: "Split the pack", engage: "Engage", heal_first: "Heal first" };
function renderMindCombat() {
  const k = (slow.internals || {}).combat || {}, danger = k.danger || {}, outlook = danger.outlook, lines = k.lines || {};
  const rows = [];
  if (outlook) rows.push(node("div", `m-line ${outlook.survives ? "good" : "bad"}`, outlook.survives
    ? `She expects to survive what she sees: about ${outlook.projected} HP left at worst, her floor is ${outlook.floor_hp}.`
    : `Danger: what she sees could take her below her floor (${outlook.floor_hp} HP).`));
  if (lines.heal_below != null) rows.push(node("div", "m-line", `She heals below ${Math.round(lines.heal_below * 100)}% HP and flees below ${Math.round((lines.flee_below || 0) * 100)}%${lines.potion_first != null ? `, drinking a potion first below ${Math.round(lines.potion_first * 100)}%` : ""}.`));
  const threats = (k.threats || []).map(t => `${t.name} (${t.level == null ? "" : `level ${t.level}, `}${t.rating}${t.target ? ", her target" : ""}, ${t.distance} away)`);
  rows.push(node("div", "m-line muted", threats.length ? `In view: ${threats.join(" · ")}` : "No hostiles in view."));
  fill($("#m-danger"), rows, "");
  const l = k.lessons || {};
  $("#m-lessons-summary").textContent = l.active
    ? `Her model (${l.model}) read ${l.sent || 0} batches of fights: ${l.applied || 0} lessons applied, ${l.suggested || 0} suggested, ${l.rejected || 0} turned down${l.next_at ? ` · next reading ${l.next_at > Date.now() / 1000 ? `in ${span(l.next_at - Date.now() / 1000)}` : "due"}` : ""}.`
    : "Combat lessons are off.";
  const now = Date.now() / 1000;
  const tactics = [...(l.tactics || [])].sort((a, b) => b.at - a.at).map(t => {
    const row = node("div", "reading");
    const head = node("div", "reading-head");
    head.append(node("b", "", t.kind), node("span", `flag ${t.tactic === "engage" ? "" : "warn"}`.trim(), TACTIC_WORDS[t.tactic] || t.tactic), node("time", "", t.until > now ? `for ${span(t.until - now)} more` : "ended"));
    row.append(head);
    if (t.reason && t.reason !== t.tactic) row.append(node("p", "", clean(t.reason)));
    return row;
  });
  const suggestions = [...(l.line_suggestions || [])].slice(-3).reverse().map(s => {
    const row = node("div", "reading");
    row.append(node("div", "reading-head"));
    row.firstChild.append(node("b", "", `${s.line === "flee" ? "Flee" : "Heal"} line ${s.delta > 0 ? "+" : ""}${Math.round(s.delta * 100)}%`), node("span", "flag", "suggested"), node("time", "", clock(s.at)));
    if (s.reason) row.append(node("p", "", clean(s.reason)));
    return row;
  });
  fill($("#m-lessons"), [...tactics, ...suggestions], "No combat lessons yet.");
  const deaths = (slow.post_mortems || []).slice(0, 5).map(pm => {
    const row = node("div", "reading");
    const head = node("div", "reading-head");
    head.append(node("b", "", placeName(pm.map)), node("span", "flag bad", `${pm.damage_taken} damage`), node("time", "", when(pm.time)));
    row.append(head, node("p", "", clean(pm.detail || pm.cause || "")));
    const by = Object.entries(pm.attackers || {}).map(([name, n]) => `${name}${n > 1 ? ` ×${n}` : ""}`).join(", ");
    if (by) row.append(node("small", "", `Attackers: ${by} · at most ${pm.peak_attackers} at once`));
    return row;
  });
  fill($("#m-deaths"), deaths, "No deaths recorded.");
}

// ----- Model calls -----
function renderMindModels() {
  const k = mind.knowledge || {}, i = slow.interpreter, c = slow.choices, lead = k.lead_reader, lessons = ((slow.internals || {}).combat || {}).lessons, pages = (mind.journals || {}).writer, art = (mind.journals || {}).painter, mull = (mind.journals || {}).thinker, chat = mind.sera && mind.sera.status, emb = slow.embeddings, rev = review.writer;
  // [who, what it does, its counters]: sent, answered, no answer, errors.
  const users = [
    ["Interpreter", "reads books and signs for facts", i && { active: i.active, model: i.model, sent: i.sent, answered: i.answered, none: i.no_answer, errors: i.errors, errorAt: i.last_error_at, last: i.last_error, extra: i.rejected ? `${i.rejected} turned down` : "" }],
    ["Choices", "picks within her safe bounds", c && { active: c.active, model: c.model, sent: c.sent, answered: c.answered, none: c.dropped, errors: c.errors, errorAt: c.last_error_at, last: c.last_error }],
    ["Leads", "reads NPC talk and lore for leads", lead && { active: lead.active, model: lead.model, sent: lead.sent, answered: lead.read, none: lead.no_answer, errors: lead.errors, errorAt: lead.last_error_at, last: lead.last_error, extra: `${lead.leads || 0} leads, ${lead.named || 0} read as a place or person` }],
    ["Lessons", "learns from her fights", lessons && { active: lessons.active, model: lessons.model, sent: lessons.sent, answered: Math.max(0, (lessons.sent || 0) - (lessons.no_answer || 0) - (lessons.errors || 0)), none: lessons.no_answer, errors: lessons.errors, errorAt: lessons.last_error_at, last: lessons.last_error, extra: `${lessons.applied || 0} applied` }],
    ["Journal", "writes her diary and pages", pages && { active: pages.active, model: pages.model, sent: pages.sent, answered: pages.written + pages.rejected, none: pages.no_answer, errors: pages.errors, errorAt: pages.last_error_at, last: pages.last_error, extra: `${pages.written || 0} pages, ${pages.entries || 0} diary entries written` }],
    ["Thoughts", "what she makes of what just happened", mull && { active: mull.active, model: mull.model, sent: mull.sent, answered: mull.answered, none: mull.no_answer, errors: mull.errors, errorAt: mull.last_error_at, last: mull.last_error }],
    ["Pictures", "draws people, lands and days", art && { active: art.active, model: art.model, sent: art.sent, answered: art.answered, none: 0, errors: art.errors, errorAt: art.last_error_at, last: art.last_error, extra: [art.waiting && `${art.waiting} to draw`, art.busy && `painter busy ${art.busy} times`].filter(Boolean).join(", ") }],
    ["Review", "words her half-day reviews", rev && { active: rev.active, model: rev.model, sent: rev.sent, answered: rev.answered, none: rev.no_answer, errors: rev.errors, errorAt: rev.last_error_at, last: rev.last_error, extra: rev.dropped ? `${rev.dropped} sentences dropped` : "" }],
    ["Chat", "answers you in the Sera tab", chat && { active: chat.active, model: chat.model, sent: chat.sent, answered: chat.answered, none: 0, errors: chat.errors, last: chat.last_error }],
    ["Embeddings", "files texts by meaning", emb && { active: emb.active, model: emb.model, sent: emb.sent, answered: emb.embedded, none: emb.dropped, errors: emb.errors, errorAt: emb.last_error_at, last: emb.last_error }],
  ];
  const table = node("table", "m-models");
  const head = node("tr");
  ["", "Sent", "Answered", "No answer", "Errors"].forEach(h => head.append(node("th", "", h)));
  table.append(node("thead"), node("tbody"));
  table.firstChild.append(head);
  for (const [name, what, v] of users) {
    const row = node("tr");
    const who = node("td", "m-model-name");
    // "check": an error in the last hour (or ever, where no time is kept),
    // or more than one in five requests unanswered.
    const recentError = (v && v.errors || 0) > 0 && (v.errorAt == null || Date.now() / 1000 - v.errorAt < 3600);
    const state = !v ? ["muted", "—"] : !v.active ? ["muted", "off"] : recentError || (v.none || 0) > (v.sent || 0) / 5 ? ["warn", "check"] : ["good", "ok"];
    who.append(node("span", `flag ${state[0]}`, state[1]), node("b", "", name), node("small", "", ` ${v && v.active ? v.model : what}`));
    if (v && v.active && (v.extra || v.last)) who.append(node("small", "m-model-note", [v.extra, v.last ? `last error: ${v.last}` : ""].filter(Boolean).join(" · ")));
    row.append(who);
    for (const n of v && v.active ? [v.sent, v.answered, v.none, v.errors] : ["", "", "", ""]) row.append(node("td", "num", n == null ? "—" : Number(n).toLocaleString()));
    table.lastChild.append(row);
  }
  $("#m-models").replaceChildren(table);
}

// ----- Feedback and guidance -----
const GITHUB_ISSUE = /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/issues\/\d+$/;
function renderMindFeedback() {
  const f = mind.feedback;
  if (!f) return;
  const counts = f.counts || {}, total = s => Object.values(counts[s] || {}).reduce((a, b) => a + b, 0);
  $("#m-feedback-summary").textContent = Object.keys(counts).filter(total).map(s => `${total(s)} ${FEEDBACK_STATUS_LABELS[s] || s}`).join(" · ") || "Nothing queued or filed yet.";
  fill($("#m-feedback"), (f.items || []).slice(0, 12).map(x => {
    const row = node("div", "reading");
    const head = node("div", "reading-head");
    head.append(node("b", "", FEEDBACK_KIND_LABELS[x.kind] || x.kind), node("span", "", x.withheld ? "(withheld: names a private term)" : x.title), node("span", `flag${x.withheld || FEEDBACK_WARN.has(x.status) ? " warn" : ""}`, x.withheld ? "withheld" : (FEEDBACK_STATUS_LABELS[x.status] || x.status)), node("span", "flag", `×${x.occurrences}`));
    row.append(head);
    const where = node("small", "", `${x.repo} · last seen ${when(x.last_seen)}`);
    if (x.issue_url && GITHUB_ISSUE.test(x.issue_url)) {
      const link = node("a", "", "issue");
      link.href = x.issue_url; link.target = "_blank"; link.rel = "noopener noreferrer";
      where.append(" · ", link);
    }
    row.append(where);
    return row;
  }), f.busy ? "Her memory is busy; trying again shortly." : "Nothing queued or filed yet.");
}
// Guidance still acting on her: active, or removable (a used one-shot
// override holds its farm spot until it expires).
const inForce = g => g.status === "active" || !!g.removable;
function renderMindGuidance() {
  const s = mind.sera;
  if (!s) return;
  const items = [...(s.guidance || [])].sort((a, b) => inForce(b) - inForce(a) || b.updated_at - a.updated_at);
  fill($("#m-guidance"), items.slice(0, 12).map(g => {
    const row = node("div", `reading${inForce(g) ? "" : " ended"}`);
    const head = node("div", "reading-head");
    head.append(node("b", "", SERA_KIND_LABELS[g.kind] || g.kind), node("span", `flag${inForce(g) ? " good" : ""}`, g.status), node("time", "", when(g.updated_at || g.created_at)));
    row.append(head, node("p", "", g.text));
    if (g.data && g.data.outcome) row.append(node("small", "", g.data.outcome));
    return row;
  }), "No guidance yet.");
}

// ----- Knowledge: one model for the graph and the cards -----
const KNOW_KINDS = {
  region: ["Regions", "region"], place: ["Places", "place"], npc: ["NPC dialogue", "npc"], item: ["Items", "item"], book: ["Books", "book"], painting: ["Paintings", "painting"], sign: ["Signs", "sign"], sight: ["Sights", "sight"],
  lead: ["Leads", "lead"], quest: ["Quests", "quest"], lesson: ["Combat lessons", "lesson"], fact: ["Facts", "fact"], reading: ["Readings", "reading"], topic: ["Topics", "topic"],
};
const LEAD_KINDS = { item: "Item", place: "Place", npc_need: "Someone needs", quest: "Quest", npc: "NPC" };
// The graph's other grouping: what each node is about.
const TOPICS = { people: "People", places: "Places", items: "Items", creatures: "Creatures", quests: "Quests", texts: "Texts" };
function topicOf(v) {
  if (v.kind === "npc" || (v.kind === "lead" && /^npc/.test(v.leadKind))) return "people";
  if (v.kind === "place" || v.kind === "region" || v.kind === "sight" || (v.kind === "lead" && v.leadKind === "place")) return "places";
  if (v.kind === "item" || v.examined || (v.kind === "lead" && v.leadKind === "item")) return "items";
  if (v.kind === "lesson") return "creatures";
  if (v.kind === "quest" || (v.kind === "lead" && v.leadKind === "quest")) return "quests";
  return "texts";
}
// Where a map is, from /api/knowledge's places and regions: "Region · Place".
function placeLabel(path) {
  const k = mind.knowledge || {}, p = (k.places || {})[path], r = p && (k.regions || {})[p.region];
  return p ? (r ? `${r.name} · ${p.name}` : p.name) : placeName(path);
}
// Nodes keyed by id: {id, kind, label, texts, meta, parent, from}.
// ``parent`` is the group it belongs to: regions hold regions (an island its
// towns) and places (every map of one name in one region: a library's floors
// are one place), places hold what belongs there. A book, a painting or an
// item belongs to no place (the server blanks its map, unless the content
// places that item): it sits in a group of its kind, and where she read it is
// only a line of its details. ``from`` is the node a lead or fact came from.
// Edges are {id, from, to, type, term}: RELATIONS says what each type means.
const RELATIONS = {
  // type: [on the link, and in the details from its start, from its end]
  here: ["found here", "Found at", "Here"], lies: ["lies in", "Lies in", "Holds"],
  told: ["told by", "Told by", "Told her about"], wants: ["wanted by", "Wanted by", "Wants"],
  read: ["read in", "Read in", "Told her about"], learned: ["learned from", "Learned from", "Showed her"],
  mentions: ["mentions", "Mentions", "Mentioned by"], about: ["is about", "Is about", "Leads about it"],
  involves: ["involves", "Involves", "Part of"],
};
function knowledgeModel() {
  const k = mind.knowledge || {}, nodes = new Map(), edges = new Map();
  const add = (id, kind, label, extra = {}) => { let n = nodes.get(id); if (!n) { n = { id, kind, label, texts: [], meta: [], parent: "", from: "", ...extra }; nodes.set(id, n); } return n; };
  // Two nodes may have several links, one for each thing they mean.
  const link = (from, to, type, term = "") => {
    if (!from || !to || from === to || !nodes.has(from) || !nodes.has(to)) return;
    const id = `${from}\n${to}\n${type}`;
    if (!edges.has(id)) edges.set(id, { id, from, to, type, term });
  };
  const regions = k.regions || {}, places = k.places || {};
  const pathOf = new Map(Object.entries(places).map(([path, p]) => [p.key, path]));
  // Regions that lie in each other (a mistake in the content) lie in none.
  const loops = key => { const seen = new Set(); for (let up = (regions[key] || {}).parent; up && !seen.has(up); up = (regions[up] || {}).parent) { if (up === key) return true; seen.add(up); } return false; };
  // A region, inside the region it lies in; "Elsewhere" for none.
  const region = (key, depth = 0) => {
    const id = `region:${key || ""}`;
    if (nodes.has(id)) return id;
    const r = regions[key];
    const n = add(id, "region", key ? (r && r.name) || key : "Elsewhere", { meta: key ? [] : ["Places in no region of their own"] });
    if (r && r.parent && depth < 12 && !loops(key)) { n.parent = region(r.parent, depth + 1); link(id, n.parent, "lies"); }
    return id;
  };
  const place = path => {
    if (!path) return "";
    const p = places[path] || { key: path, name: placeName(path), region: "" };
    const id = `place:${p.key}`;
    if (!nodes.has(id)) { const r = region(p.region); add(id, "place", p.name, { parent: r }); link(id, r, "lies"); }
    const n = nodes.get(id);
    if (!n.meta.includes(path)) n.meta.push(path);
    return id;
  };
  const hub = (kind, label) => add(`hub:${kind}`, kind, label, { hub: true }).id;
  const LOOSE = { book: ["book", "Books"], scroll: ["book", "Books"], painting: ["painting", "Paintings"], item: ["item", "Items"], examine: ["item", "Items"] };
  // Where a text sits: its place, or the group of what it is.
  const seat = (map, kind) => map ? place(map) : LOOSE[kind] ? hub(...LOOSE[kind]) : "";
  const settle = (n, parent) => { n.parent = parent; if (parent.startsWith("place:")) link(n.id, parent, "here"); };
  // Once a node, the newest (rows come newest first).
  const readOn = (n, row) => {
    if (!row.read_on || n.readOn) return;
    n.readOn = row.read_on.map;
    n.meta.push(`Read at ${placeLabel(n.readOn)}`);
  };
  for (const key of Object.keys(TOPICS)) add(`topic:${key}`, "topic", TOPICS[key], { topic: true });
  const byWorld = new Map(), bySource = new Map();
  // World knowledge is kept without markup and blank lines, readings are not.
  const opening = t => clean(t).replace(/\s+/g, " ").trim().slice(0, 60);
  for (const w of k.world || []) {
    // The daily digests of old are in her diary.
    if (w.kind === "digest") continue;
    const kind = KNOW_KINDS[w.kind] ? w.kind : "reading";
    const id = `${kind}:${w.source_key || w.id}`;
    const n = add(id, kind, w.name || (w.map ? placeName(w.map) : KNOW_KINDS[kind][0].replace(/s$/, "")));
    n.texts.push({ text: w.text, summary: w.summary, at: w.last_at, by: w.read_by });
    n.at = Math.max(n.at || 0, w.last_at || 0);
    if (w.map) n.map = w.map;
    readOn(n, w);
    settle(n, seat(w.map, w.kind) || region(""));
    byWorld.set(w.id, id);
    if (w.source_key) bySource.set(w.source_key, id);
  }
  // How many of a source's texts did not come with the answer.
  const counted = (n, o) => { n.more = Math.max(0, (o.texts || 0) - n.texts.length); };
  for (const o of k.observations || []) {
    // A text kept as world knowledge too is one node, not two.
    const twin = bySource.get(o.source_key);
    if (twin && !twin.startsWith("reading:")) {
      const n = nodes.get(twin), same = n.texts.find(t => opening(t.text) === opening(o.text));
      if (!same) n.texts.push({ text: o.text, at: o.last_at });
      counted(n, o);
      continue;
    }
    const id = `reading:${o.source_key}`;
    const n = add(id, "reading", o.source_name || KIND_LABELS[o.source_kind] || o.source_kind);
    n.texts.push({ text: o.text, at: o.last_at, by: KIND_LABELS[o.source_kind] || o.source_kind });
    n.examined = o.source_kind === "examine";
    counted(n, o);
    n.at = Math.max(n.at || 0, o.last_at || 0);
    if (o.map) n.map = o.map;
    readOn(n, o);
    if (!n.parent) settle(n, seat(o.map, o.source_kind) || hub("reading", "Readings"));
    bySource.set(o.source_key, id);
  }
  // Where a lead or a fact came from, and how she got it from there.
  const came = (n, from, type) => { if (from) { n.from = from; link(n.id, from, type); } };
  for (const l of k.leads || []) {
    const id = `lead:${l.id}`;
    const n = add(id, "lead", l.subject, { status: l.status, leadKind: l.kind });
    n.texts.push({ text: l.detail !== l.subject ? l.detail : "", at: l.updated_at, by: l.model });
    n.meta.push(`${LEAD_KINDS[l.kind] || l.kind} · ${l.status}${l.note ? ` · ${l.note}` : ""}${l.read_as ? ` · read as ${l.read_as}` : ""}`);
    n.at = l.updated_at; n.map = l.map;
    const from = byWorld.get(l.knowledge_id), teller = from && nodes.get(from).kind === "npc";
    readOn(n, l);
    n.parent = l.map ? place(l.map) : from ? nodes.get(from).parent : hub("lead", "Leads");
    if (from) came(n, from, teller ? (l.kind === "npc_need" ? "wants" : "told") : "read"); else settle(n, n.parent);
  }
  for (const f of k.facts || []) {
    const id = `fact:${f.id}`;
    const n = add(id, "fact", `${FACT_LABELS[f.kind] || f.kind}: ${f.value || f.subject}`);
    n.texts.push({ text: f.detail || f.subject, at: f.updated_at, by: f.parser });
    n.meta.push(`${f.status} · ${Math.round((f.confidence || 0) * 100)}%${String(f.parser || "").startsWith("llm/") ? " · hypothesis" : ""}`);
    n.at = f.updated_at;
    if (f.map) n.map = f.map;
    readOn(n, f);
    settle(n, seat(f.map, "") || hub("fact", "Facts"));
    came(n, bySource.get(f.source_key), "learned");
  }
  for (const q of slow.quest_journal || []) {
    const n = add(`quest:${q.name}`, "quest", q.name, { status: q.status, parent: hub("quest", "Quests") });
    for (const p of q.parts || []) n.texts.push({ text: `${p.name} (${p.status})${p.description ? `: ${p.description}` : ""}` });
  }
  const lessons = (((slow.internals || {}).combat || {}).lessons || {}).tactics || [];
  for (const t of lessons) {
    const n = add(`lesson:${t.kind}`, "lesson", t.kind, { parent: hub("lesson", "Combat") });
    n.texts.push({ text: `${TACTIC_WORDS[t.tactic] || t.tactic}${t.reason && t.reason !== t.tactic ? `: ${t.reason}` : ""}`, at: t.at });
    n.at = t.at;
  }
  // What each text names (the server matched her own names and the
  // authored place names on the full texts).
  const ref = r => {
    const at = String(r).indexOf(":"), kind = String(r).slice(0, at), key = String(r).slice(at + 1);
    if (kind === "world") return byWorld.get(Number(key)) || "";
    if (kind === "reading") return bySource.get(key) || "";
    if (kind === "place") return pathOf.has(key) ? place(pathOf.get(key)) : "";
    if (kind === "region") return key && regions[key] ? region(key) : "";
    return ["lead", "quest", "lesson"].includes(kind) ? `${kind}:${key}` : "";
  };
  for (const a of k.about || []) {
    const from = ref(a.from), kind = from && nodes.has(from) ? nodes.get(from).kind : "";
    link(from, ref(a.to), kind === "lead" ? "about" : kind === "quest" ? "involves" : "mentions", a.term || "");
  }
  // Where she is: her place, or the region around it while she knows
  // nothing there. Only a mark, so walking adds, moves and opens nothing. A
  // map the server has not placed yet leaves it where it was.
  const now = (live.map || {}).path;
  if (!now) mind.herePath = ""; else if (places[now]) mind.herePath = now;
  const at = mind.herePath && places[mind.herePath];
  let here = at ? `place:${at.key}` : "";
  for (let r = at ? at.region : "", depth = 0; here && !nodes.has(here) && depth < 16; depth++) { here = r ? `region:${r}` : ""; r = (regions[r] || {}).parent; }
  return { nodes, edges, here };
}

// ----- the graph's groups, places on the canvas and what is drawn -----
// Pure functions of the model (test_mind_graph.py runs them in node).
// By place, regions and the groups without one are areas with a titled
// background, and places are dots with what belongs there around them. By
// topic, the topics are the areas and places are things like any other.
function graphTree(model, mode) {
  const topic = mode === "topic", nodes = new Map(), kids = new Map(), box = new Map();
  for (const v of model.nodes.values()) if (topic ? !v.hub : v.kind !== "topic") nodes.set(v.id, v);
  const parentOf = id => { const v = nodes.get(id); return !v || v.kind === "topic" ? "" : topic ? `topic:${topicOf(v)}` : nodes.has(v.parent) ? v.parent : ""; };
  const isArea = id => { const v = nodes.get(id); return !!v && (topic ? v.kind === "topic" : v.kind === "region" || !!v.hub); };
  const isGroup = id => isArea(id) || (!topic && nodes.has(id) && nodes.get(id).kind === "place");
  const above = id => { const out = []; for (let up = parentOf(id); up && !out.includes(up) && up !== id; up = parentOf(up)) out.push(up); return out; };
  for (const id of nodes.keys()) box.set(id, above(id).find(isArea) || "");
  // Drawn next to: what it came from when that is in the same group, else
  // its place, else anywhere in its area.
  const anchor = id => {
    const v = nodes.get(id), up = parentOf(id);
    if (v.from && nodes.has(v.from) && box.get(v.from) === box.get(id)) return v.from;
    return isArea(up) ? "" : up;
  };
  for (const id of nodes.keys()) {
    const holder = anchor(id) || box.get(id);
    if (!kids.has(holder)) kids.set(holder, []);
    kids.get(holder).push(id);
  }
  const near = new Map([...nodes.keys()].map(id => [id, new Set()]));
  for (const e of model.edges.values()) if (nodes.has(e.from) && nodes.has(e.to)) { near.get(e.from).add(e.to); near.get(e.to).add(e.from); }
  // A topic with nothing in it is not drawn.
  for (const [id, v] of nodes) if (v.kind === "topic" && !kids.has(id)) nodes.delete(id);
  if (kids.has("")) kids.set("", kids.get("").filter(id => nodes.has(id)));
  // An area is one only once it holds something; until then it is a dot.
  const areas = new Set([...nodes.keys()].filter(id => isArea(id) && kids.has(id)));
  return { nodes, kids, box, areas, near, parentOf, isArea, isGroup, above, anchor };
}
const SLOT = 44, PITCH = 22, PAD = 16, GAP = 22;
// A fixed number from a string: the same node gets the same small offset.
function hash(text) { let h = 2166136261; for (let i = 0; i < text.length; i++) { h ^= text.charCodeAt(i); h = Math.imul(h, 16777619); } return (h >>> 0) / 4294967296; }
// Points around a centre, the nearest first, wider than high by ``aspect``.
const lattices = new Map();
function lattice(aspect, wanted) {
  const key = aspect.toFixed(1);
  let had = lattices.get(key);
  if (!had || had.length < wanted) {
    const a = +key, r = Math.ceil(Math.sqrt(Math.max(wanted, 4000) * 2 / Math.PI / a)), out = [];
    for (let y = -r; y <= r; y++) for (let x = Math.ceil(-r * a); x <= r * a; x++) {
      const d = (x / a) ** 2 + y ** 2;
      if (d <= r * r) out.push([x * PITCH, y * PITCH, d]);
    }
    out.sort((p, q) => p[2] - q[2] || p[1] - q[1] || p[0] - q[0]);
    lattices.set(key, had = out);
  }
  return had;
}
const overlaps = (a, b) => a.x1 < b.x2 && b.x1 < a.x2 && a.y1 < b.y2 && b.y1 < a.y2;
const around = (x, y, w, h) => ({ x1: x - w / 2, y1: y - h / 2, x2: x + w / 2, y2: y + h / 2 });
const joined = (a, b) => a ? { x1: Math.min(a.x1, b.x1), y1: Math.min(a.y1, b.y1), x2: Math.max(a.x2, b.x2), y2: Math.max(a.y2, b.y2) } : { ...b };
const padded = (r, by) => ({ x1: r.x1 - by, y1: r.y1 - by, x2: r.x2 + by, y2: r.y2 + by });
// The first layout (and Tidy up): each group packed around its own centre,
// the largest first and beside what it links to, then the groups the same
// way. No simulation, so the same knowledge always gives the same picture.
function packGraph(tree, aspect) {
  const block = (id, seen) => {
    const own = tree.areas.has(id) ? "" : id, kids = seen.has(id) ? [] : tree.kids.get(id) || [];
    if (!kids.length) return { w: SLOT, h: SLOT, at: [[id, 0, 0]] };
    const inside = pack(kids.map(kid => block(kid, new Set(seen).add(id))), own, 1.4);
    if (!own) { inside.w += 2 * PAD + GAP; inside.h += 2 * PAD + GAP; }
    return inside;
  };
  const pack = (blocks, centre, wide) => {
    const rects = [], at = new Map(), resume = new Map();
    if (centre) { rects.push(around(0, 0, SLOT, SLOT)); at.set(centre, [0, 0]); }
    blocks.sort((a, b) => b.w * b.h - a.w * a.h || (a.at[0][0] < b.at[0][0] ? -1 : 1));
    for (const b of blocks) {
      // Beside what it links to among those placed; else at the centre.
      let cx = 0, cy = 0, n = 0;
      for (const [id] of b.at) for (const other of tree.near.get(id)) if (other !== centre && at.has(other)) { const p = at.get(other); cx += p[0]; cy += p[1]; n++; }
      if (n) { cx = Math.round(cx / n / PITCH) * PITCH; cy = Math.round(cy / n / PITCH) * PITCH; }
      // Bigger steps for a big group, or the search takes too long.
      const size = `${b.w}x${b.h}@${cx},${cy}`, step = Math.max(1, Math.floor(Math.min(b.w, b.h) / PITCH / 8));
      for (let i = resume.get(size) || 0; ; i++) {
        const p = lattice(wide, i + 1)[i], o = [p[0] * step, p[1] * step], r = around(cx + o[0], cy + o[1], b.w, b.h);
        if (rects.some(x => overlaps(x, r))) continue;
        rects.push(r);
        resume.set(size, i + 1);
        for (const [id, x, y] of b.at) at.set(id, [x + cx + o[0], y + cy + o[1]]);
        break;
      }
    }
    let all = null;
    for (const r of rects) all = joined(all, r);
    const mx = (all.x1 + all.x2) / 2, my = (all.y1 + all.y2) / 2;
    const up = v => Math.ceil(v / PITCH) * PITCH;
    return { w: up(all.x2 - all.x1), h: up(all.y2 - all.y1), at: [...at].map(([id, p]) => [id, p[0] - mx, p[1] - my]) };
  };
  const tops = (tree.kids.get("") || []).map(id => block(id, new Set()));
  if (!tops.length) return new Map();
  // The shape that fills a box of this aspect best.
  const size = p => Math.max(p.w / aspect, p.h);
  const best = [0.5, 0.7, 1, 1.4, 2, 2.8].map(wide => pack(tops, "", wide)).reduce((a, b) => size(b) < size(a) ? b : a);
  const out = new Map();
  // A little off the grid, so links do not run along rows of dots.
  for (const [id, x, y] of best.at) out.set(id, { x: Math.round(x + (hash(id) - 0.5) * 12), y: Math.round(y + (hash(`${id}y`) - 0.5) * 12) });
  return out;
}
// Each area's rectangle, from where what it holds is.
function areaRects(tree, at) {
  const out = new Map();
  const measure = (id, seen) => {
    let all = null;
    for (const kid of tree.members.get(id) || []) {
      if (seen.has(kid)) continue;
      const r = tree.areas.has(kid) ? measure(kid, new Set(seen).add(kid)) : at.has(kid) ? around(at.get(kid).x, at.get(kid).y, SLOT, SLOT) : null;
      if (r) all = joined(all, r);
    }
    if (all) { all = padded(all, PAD); out.set(id, all); }
    return all;
  };
  if (!tree.members) { tree.members = new Map(); for (const [id, box] of tree.box) { if (!tree.members.has(box)) tree.members.set(box, []); tree.members.get(box).push(id); } }
  for (const id of tree.areas) if (!tree.box.get(id)) measure(id, new Set([id]));
  return out;
}
// Where every node goes. One that has a position keeps it, always; a new
// one takes the nearest free spot beside what it hangs off or links to.
function arrangeGraph(tree, kept, aspect = 1.6) {
  const at = new Map();
  for (const id of tree.nodes.keys()) if (!tree.areas.has(id) && kept.has(id)) at.set(id, kept.get(id));
  if (!at.size) return packGraph(tree, aspect);
  const left = [], walk = (id, seen) => { for (const kid of tree.kids.get(id) || []) if (!seen.has(kid)) { seen.add(kid); if (!tree.areas.has(kid) && !at.has(kid)) left.push(kid); walk(kid, seen); } };
  walk("", new Set());
  if (!left.length) return at;
  let rects = areaRects(tree, at);
  const middle = r => ({ x: (r.x1 + r.x2) / 2, y: (r.y1 + r.y2) / 2 });
  // The dots by grid cell: a spot is tried against those near it only.
  const cells = new Map(), cell = v => Math.floor(v / SLOT), dot = SLOT - 12, resume = new Map();
  const put = (id, p) => { const key = `${cell(p.x)},${cell(p.y)}`; if (!cells.has(key)) cells.set(key, []); cells.get(key).push({ id, r: around(p.x, p.y, dot, dot) }); };
  for (const [id, p] of at) put(id, p);
  const taken = r => { for (let x = cell(r.x1) - 1; x <= cell(r.x2) + 1; x++) for (let y = cell(r.y1) - 1; y <= cell(r.y2) + 1; y++) if ((cells.get(`${x},${y}`) || []).some(o => overlaps(o.r, r))) return true; return false; };
  for (const id of left) {
    const boxes = tree.above(id).filter(up => tree.areas.has(up)), mine = new Set(boxes);
    const linked = [...tree.near.get(id)].map(x => at.get(x)).filter(Boolean);
    const mean = linked.length ? { x: linked.reduce((s, p) => s + p.x, 0) / linked.length, y: linked.reduce((s, p) => s + p.y, 0) / linked.length } : null;
    const home = boxes.find(up => rects.has(up));
    // Its own area, when new, starts where that was a dot before.
    const from = at.get(tree.anchor(id)) || (home && home === boxes[0] ? middle(rects.get(home)) : boxes.length && kept.get(boxes[0]) || (home ? middle(rects.get(home)) : mean)) || { x: 0, y: 0 };
    const inside = up => x => x === up || tree.above(x).includes(up);
    const foreign = [...rects].filter(([x]) => !mine.has(x));
    // An area that grows to hold it covers nothing that is not in it.
    const grown = boxes.map((up, i) => ({ up, i, own: inside(up) })).map(b => ({ ...b, dots: boxes.length ? [...cells.values()].flat().filter(o => !b.own(o.id)) : [], areas: foreign.filter(([x]) => !b.own(x)) }));
    const free = (x, y, strict) => {
      const r = around(x, y, dot, dot);
      if (taken(r) || foreign.some(([, f]) => overlaps(f, r))) return false;
      if (!strict) return true;
      let grow = around(x, y, SLOT, SLOT);
      return grown.every(b => { grow = padded(grow, PAD); if (rects.has(b.up)) grow = joined(rects.get(b.up), grow); return !b.dots.some(o => overlaps(o.r, grow)) && !b.areas.some(([, f]) => overlaps(f, grow)); });
    };
    // An area already over something else cannot grow clear of it.
    const clear = grown.every(b => { const r = rects.get(b.up); return !r || (!b.dots.some(o => overlaps(o.r, r)) && !b.areas.some(([, f]) => overlaps(f, r))); });
    let spot = null;
    for (const strict of clear ? [true, false] : [false]) {
      // Spots are only ever taken, so a search from the same point goes on
      // where the last one ended.
      const key = `${from.x},${from.y},${boxes[0] || ""},${strict}`;
      const points = lattice(1.4, 4000), most = strict ? 2500 : Infinity;
      let i = resume.get(key) || 0;
      for (; !spot && i < most; i++) { const o = i < points.length ? points[i] : lattice(1.4, i + 1)[i]; if (free(from.x + o[0], from.y + o[1], strict)) spot = { x: Math.round(from.x + o[0]), y: Math.round(from.y + o[1]) }; }
      resume.set(key, i);
      if (spot) break;
    }
    at.set(id, spot);
    put(id, spot);
    if (boxes.length) rects = areaRects(tree, at);
  }
  return at;
}
// What is drawn now: every node whose kind is on and whose groups are all
// open, a folded group for what it holds, and every link between them.
function graphPlan(model, tree, folded, hidden) {
  const things = [...tree.nodes.keys()].filter(id => !tree.isGroup(id) && !hidden.has(tree.nodes.get(id).kind));
  const inside = new Map(), shown = new Set(things);
  for (const id of things) for (const up of tree.above(id)) { inside.set(up, (inside.get(up) || 0) + 1); shown.add(up); }
  // A group with nothing in it shows when something names it.
  for (const e of model.edges.values()) for (const [a, b] of [[e.from, e.to], [e.to, e.from]]) if (tree.isGroup(a) && e.type !== "lies" && shown.has(b) && !tree.isGroup(b)) { shown.add(a); for (const up of tree.above(a)) shown.add(up); }
  const standIn = id => { let top = id; for (const up of tree.above(id)) if (folded.has(up)) top = up; return top; };
  const drawn = new Set([...shown].map(standIn)), nodes = [], edges = new Map();
  const open = new Set([...drawn].flatMap(id => tree.above(id)));
  for (const id of drawn) {
    const v = tree.nodes.get(id), area = tree.areas.has(id) && open.has(id);
    nodes.push({ id, kind: v.kind, label: v.label, box: tree.box.get(id), area, group: tree.isGroup(id), folded: folded.has(id) && inside.has(id), count: inside.get(id) || 0 });
  }
  for (const e of model.edges.values()) {
    if (!shown.has(e.from) || !shown.has(e.to)) continue;
    const from = standIn(e.from), to = standIn(e.to);
    // Inside an area needs no line to it.
    if (from === to || tree.above(from).some(up => up === to && tree.isArea(up)) || tree.above(to).some(up => up === from && tree.isArea(up))) continue;
    const id = `${from}\n${to}\n${e.type}`, had = edges.get(id);
    if (had) had.n++; else edges.set(id, { id, from, to, type: e.type, term: e.term, n: 1 });
  }
  return { nodes, edges: [...edges.values()], things: things.length, standIn };
}

// An answer can lack her knowledge: her memory was locked (busy), or she is
// not in the game yet (no rows). One whose maps have no places lacks those.
const answerRows = k => [...(k.world || []), ...(k.leads || []), ...(k.facts || []), ...(k.observations || [])];
function wholeAnswer(k) {
  const rows = answerRows(k);
  return !k.busy && rows.length > 0 && (Object.keys(k.places || {}).length > 0 || !rows.some(r => r.map));
}
// The knowledge to show after an answer. What was there stays while her
// memory is locked, and for a minute when the answer lacks something for
// another reason; after that it is taken as it is (she may have forgotten
// all, or be someone else).
const PATIENCE = 60000;
function keepAnswer(had, k, now) {
  if (!had || wholeAnswer(k) || !answerRows(had).length) return k;
  if (k.busy) return { ...had, late: true, lacking: 0 };
  // It lacks places, but so does what is shown.
  if (answerRows(k).length && !wholeAnswer(had)) return k;
  const lacking = had.lacking || now;
  return now - lacking < PATIENCE ? { ...had, late: true, lacking } : k;
}
// Whether the first picture can be drawn: new positions are kept and the view
// is fitted to it, so it waits for all of her knowledge, and a little for her
// quests and lessons (another poll). An answer that still lacks something
// after a minute is drawn as it is.
function readyToDraw(k, slowHere, waited) {
  return wholeAnswer(k) ? slowHere || waited > 12000 : !k.busy && waited > PATIENCE;
}

// ----- the graph on the page: drawn by Cytoscape.js -----
const GROUP_KEY = "observer.graph-group", GRAPH_KEY = "observer.graph2.";
const byTopic = () => mind.group === "topic";
// What a grouping keeps on this device: each node's position, the groups
// opened, the kinds switched off, whether every link is drawn and, once she
// (the owner) has moved it, the view. At first every group is folded, so new
// ones come folded too, and the kinds that are many and say little are off.
const QUIET_KINDS = ["item", "fact", "reading"];
function graphMemory(mode) {
  if (mind.kept[mode]) return mind.kept[mode];
  let had = null;
  try { had = JSON.parse(localStorage.getItem(GRAPH_KEY + mode)); } catch { /* private mode, or not ours */ }
  const ok = had && typeof had === "object" ? had : {}, list = x => Array.isArray(x) ? x : [];
  const at = new Map(Object.entries(ok.at || {}).filter(([, p]) => Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)).map(([id, p]) => [id, { x: p[0], y: p[1] }]));
  const view = ok.view && [ok.view.zoom, ok.view.x, ok.view.y].every(Number.isFinite) && ok.view.zoom > 0 ? ok.view : null;
  return mind.kept[mode] = { at, open: new Set(list(ok.open)), hidden: new Set(Array.isArray(ok.hidden) ? ok.hidden : QUIET_KINDS), links: ok.links === true, view };
}
let graphSaving = 0;
function saveGraph() {
  clearTimeout(graphSaving);
  graphSaving = setTimeout(() => {
    for (const [mode, m] of Object.entries(mind.kept)) {
      try { localStorage.setItem(GRAPH_KEY + mode, JSON.stringify({ at: Object.fromEntries([...m.at].map(([id, p]) => [id, [p.x, p.y]])), open: [...m.open], hidden: [...m.hidden], links: m.links, view: m.view })); } catch { /* private mode or full: not kept */ }
    }
  }, 400);
}
const kept = () => graphMemory(mind.group);
const foldedNow = tree => new Set([...tree.nodes.keys()].filter(id => tree.isGroup(id) && !kept().open.has(id)));
const cssColor = (name, fallback) => getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback;
const middleOf = r => ({ x: (r.x1 + r.x2) / 2, y: (r.y1 + r.y2) / 2 });
const shorten = (text, most) => text.length > most ? `${text.slice(0, most - 1)}…` : text;
function graphStyle() {
  const text = cssColor("--text", "#e8e4d6"), back = "#0b0e10", gold = cssColor("--gold", "#d9ad5b");
  const label = { "font-family": "Inter, ui-sans-serif, system-ui, sans-serif", color: text, "text-background-color": back, "text-background-opacity": 0.75, "text-background-padding": 2, "text-background-shape": "roundrectangle" };
  return [
    { selector: "node", style: { ...label, width: 11, height: 11, "background-color": "#6d7774", "border-width": 1, "border-color": back, label: "data(short)", "font-size": 6, "min-zoomed-font-size": 8, "text-wrap": "wrap", "text-max-width": SLOT + 4, "text-valign": "bottom", "text-margin-y": 2, "overlay-opacity": 0 } },
    ...Object.keys(KNOW_KINDS).map(kind => ({ selector: `node[kind = "${kind}"]`, style: { "background-color": cssColor(`--k-${kind}`, "#8f9996") } })),
    { selector: "node[group = 1]", style: { width: "data(size)", height: "data(size)", "border-color": text, "border-width": 1.5, "text-wrap": "none", "min-zoomed-font-size": 0, "text-valign": "top", "text-margin-y": -2 } },
    { selector: "node[folded = 1]", style: { "border-width": 3, "border-style": "double" } },
    // A comment-like area behind a region or group, its title above it.
    { selector: "node[area = 1]", style: { shape: "round-rectangle", "corner-radius": 12, padding: PAD - 6, "background-opacity": 0.1, "border-width": 1, "border-opacity": 0.45, "compound-sizing-wrt-labels": "exclude", "font-weight": 600, "text-margin-y": -3, "text-background-opacity": 0.9, "z-compound-depth": "auto" } },
    ...Object.keys(KNOW_KINDS).map(kind => ({ selector: `node[area = 1][kind = "${kind}"]`, style: { "border-color": cssColor(`--k-${kind}`, "#8f9996") } })),
    { selector: "edge", style: { ...label, width: 1, "line-color": "#56656c", "curve-style": "bezier", "control-point-step-size": 14, label: "data(label)", "font-size": 4.5, "min-zoomed-font-size": 8, "text-rotation": "autorotate", "target-arrow-color": "#6a93aa", "arrow-scale": 0.6, "overlay-opacity": 0 } },
    { selector: 'edge[type = "mentions"], edge[type = "about"], edge[type = "involves"]', style: { "line-color": "#6a93aa", "target-arrow-shape": "triangle" } },
    { selector: 'edge[type = "told"], edge[type = "wants"], edge[type = "read"], edge[type = "learned"]', style: { "line-color": "#a08c4e" } },
    { selector: ".quiet", style: { "text-opacity": 0, "text-background-opacity": 0 } },
    { selector: "edge.off", style: { display: "none" } },
    { selector: ".dim", style: { opacity: 0.25 } },
    { selector: "node[area = 1].dim", style: { opacity: 0.55 } },
    { selector: ".near", style: { "min-zoomed-font-size": 0, "z-index": 5 } },
    { selector: "edge.near", style: { "line-color": gold, "target-arrow-color": gold, width: 2 } },
    { selector: "node.here", style: { "underlay-color": gold, "underlay-opacity": 0.45, "underlay-padding": 9, "underlay-shape": "ellipse", "border-color": gold, "border-width": 3, "border-opacity": 1, "font-weight": 700 } },
    { selector: "node[area = 1].here", style: { "underlay-opacity": 0 } },
    { selector: ".chosen", style: { "border-color": text, "border-width": 3, "border-opacity": 1, "z-index": 6 } },
  ];
}
const stillMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
// The graph, once its box is on the page and has a size.
function openGraph() {
  const box = $("#m-graph");
  if (mind.cy || !box.clientWidth || !box.clientHeight || typeof cytoscape !== "function") return mind.cy;
  const cy = mind.cy = cytoscape({ container: box, style: graphStyle(), layout: { name: "preset" }, minZoom: 0.02, maxZoom: 6, autoungrabify: true, boxSelectionEnabled: false, selectionType: "single" });
  mind.room = [box.clientWidth, box.clientHeight];
  cy.on("tap", e => {
    if (e.target === cy) { if (mind.selected) chooseInGraph(""); } else chooseInGraph(e.target.id() === mind.selected ? "" : e.target.id());
  });
  cy.on("dbltap", "node[group = 1]", e => foldGroup(e.target.id()));
  cy.on("mouseover", "node, edge", e => showTip(e.target, e.renderedPosition));
  cy.on("mouseout", "node, edge", hideTip);
  cy.on("viewport", () => { hideTip(); if (mind.level !== cy.zoom()) { mind.level = cy.zoom(); clearTimeout(mind.settling); mind.settling = setTimeout(graphLabels, 90); } });
  cy.on("scrollzoom pinchzoom dragpan", viewMoved);
  return cy;
}
// The view is the owner's from their first move on, and kept.
function viewMoved() {
  const cy = mind.cy, e = cy.extent();
  kept().view = { zoom: cy.zoom(), x: (e.x1 + e.x2) / 2, y: (e.y1 + e.y2) / 2 };
  saveGraph();
}
function centreView(view) {
  const cy = mind.cy;
  cy.viewport({ zoom: view.zoom, pan: { x: cy.width() / 2 - view.x * view.zoom, y: cy.height() / 2 - view.y * view.zoom } });
}
function fitGraph() { if (!mind.cy) return; kept().view = null; mind.cy.fit(undefined, 22); saveGraph(); }
function zoomGraph(by) {
  const cy = mind.cy;
  if (!cy) return;
  cy.zoom({ level: cy.zoom() * by, renderedPosition: { x: cy.width() / 2, y: cy.height() / 2 } });
  viewMoved();
}
// Bring a node into the middle, near enough to read.
function goToNode(id) {
  const cy = mind.cy, ele = cy && cy.getElementById(id);
  if (!ele || !ele.length) return;
  const p = ele.isEdge() ? ele.midpoint() : ele.position(), view = { zoom: Math.max(cy.zoom(), ele.data("area") ? 0.8 : 1.6), x: p.x, y: p.y };
  if (ele.data("area")) { const b = ele.boundingBox({ includeLabels: false }); view.zoom = Math.min(view.zoom, cy.width() / (b.w + 60), cy.height() / (b.h + 60)); }
  kept().view = view;
  saveGraph();
  cy.stop();
  if (stillMotion()) centreView(view);
  else cy.animate({ zoom: view.zoom, pan: { x: cy.width() / 2 - p.x * view.zoom, y: cy.height() / 2 - p.y * view.zoom } }, { duration: 250 });
}
// Names of areas, places, what is chosen and what it links to keep one size
// on the screen; where two would cover each other the smaller group's waits
// for a closer look. Every other name shows once zoomed in. Measured once
// a zoom rests, not on its every frame.
let labelFrame = 0;
const measure = document.createElement("canvas").getContext("2d");
function graphLabels() {
  if (labelFrame) return;
  labelFrame = requestAnimationFrame(() => {
    labelFrame = 0;
    const cy = mind.cy;
    if (!cy) return;
    const zoom = cy.zoom(), taken = [];
    const rank = n => (n.hasClass("chosen") ? 4e6 : n.hasClass("here") ? 3e6 : n.hasClass("near") ? 2e6 : n.data("area") ? 1e6 : 0) + (n.data("count") || 0);
    const names = cy.nodes("[group = 1], .near, .chosen, .here").toArray().sort((a, b) => rank(b) - rank(a));
    cy.batch(() => {
      for (const n of names) {
        const px = n.data("area") ? 12 : 11, area = n.data("area"), b = area ? n.boundingBox({ includeLabels: false }) : null, p = n.position();
        measure.font = `${area ? 600 : 400} ${px}px Inter, system-ui, sans-serif`;
        const w = measure.measureText(n.data("short")).width + 6, h = px + 5, x = (area ? (b.x1 + b.x2) / 2 : p.x) * zoom, above = n.data("group");
        const y = (area ? b.y1 : p.y + (above ? -1 : 1) * n.height() / 2) * zoom + (above ? -h / 2 - 3 : h / 2 + 3);
        const r = around(x, y, w, h), covered = taken.some(t => overlaps(t, r));
        if (!covered) taken.push(r);
        n.toggleClass("quiet", covered);
        n.style({ "font-size": px / zoom, "text-max-width": 400 / zoom, "text-margin-y": (above ? -3 : 3) / zoom, "text-background-padding": 2 / zoom });
      }
      cy.edges(".near").style({ "font-size": 10 / zoom, "text-background-padding": 2 / zoom });
    });
  });
}
const OWN_SIZE = "font-size text-max-width text-margin-y text-background-padding";
const edgeWords = e => { const word = e.type === "here" ? { npc: "met here", sign: "stands here", fact: "true here" }[(mind.model.nodes.get(e.from) || {}).kind] || RELATIONS.here[0] : RELATIONS[e.type][0]; return e.n > 1 ? `${word} ×${e.n}` : word; };
const GRAPH_FAILED = "The graph could not be drawn. Knowledge and lore, below, has all of it as text.";
function graphNote(text) { const note = $("#m-graph-note"); note.textContent = text; note.hidden = !text; }
// Bring the drawing up to date: only what is new, gone or changed is
// touched, and what is already drawn is never moved.
function renderGraph() {
  const model = mind.model;
  if (!model) return;
  renderGraphBound();
  const memory = kept(), wrap = $("#m-graph-wrap");
  const tree = mind.tree = graphTree(model, mind.group);
  renderGraphChips(tree);
  const cy = openGraph();
  if (!cy) { if (typeof cytoscape !== "function") graphNote(GRAPH_FAILED); return; }
  mind.waiting = !cy.nodes().length && !readyToDraw(mind.knowledge, memory.at.size > 0 || Object.keys(slow).length > 0, Date.now() - mind.since);
  graphNote(mind.waiting ? "Waiting for her knowledge…" : "");
  if (mind.waiting) return;
  const at = arrangeGraph(tree, memory.at, Math.min(2.4, Math.max(0.7, wrap.clientWidth / wrap.clientHeight)));
  let placed = false;
  for (const [id, p] of at) if (!memory.at.has(id)) { memory.at.set(id, p); placed = true; }
  if (placed) saveGraph();
  const rects = areaRects(tree, at), plan = mind.plan = graphPlan(model, tree, foldedNow(tree), memory.hidden);
  const here = model.here && tree.nodes.has(model.here) ? plan.standIn(model.here) : "";
  const wantNodes = new Map(plan.nodes.map(n => [n.id, n])), wantEdges = new Map(plan.edges.map(e => [e.id, e]));
  const first = !cy.nodes().length;
  cy.batch(() => {
    const set = (ele, data) => { for (const k in data) if (ele.data(k) !== data[k]) ele.data(k, data[k]); };
    const nodeData = n => ({ kind: n.kind, label: n.label, short: shorten(n.folded ? `${n.label} (${n.count})` : n.label, n.group ? 40 : 34), group: n.group ? 1 : 0, area: n.area ? 1 : 0, folded: n.folded ? 1 : 0, count: n.count, size: !n.folded ? 15 : n.box ? 16 + Math.min(26, Math.sqrt(n.count) * 3) : 34 + Math.min(80, Math.sqrt(n.count) * 7) });
    const edgeData = e => ({ type: e.type, label: edgeWords(e), n: e.n });
    const spot = n => at.get(n.id) || (rects.has(n.id) ? middleOf(rects.get(n.id)) : { x: 0, y: 0 });
    cy.edges().filter(e => !wantEdges.has(e.id())).remove();
    const depth = n => tree.above(n.id).length, fresh = plan.nodes.filter(n => !cy.getElementById(n.id).length).sort((a, b) => depth(a) - depth(b));
    cy.add(fresh.map(n => ({ group: "nodes", data: { id: n.id, parent: n.box || undefined, ...nodeData(n) }, position: { ...spot(n) }, pannable: true })));
    for (const n of plan.nodes) {
      const ele = cy.getElementById(n.id), box = n.box || null;
      if ((ele.data("parent") || null) !== box) ele.move({ parent: box });
    }
    cy.nodes().filter(n => !wantNodes.has(n.id())).remove();
    for (const n of plan.nodes) {
      const ele = cy.getElementById(n.id), was = ele.data("area");
      set(ele, nodeData(n));
      // An area has no position of its own; folded to a dot it gets one.
      if (was && !n.area) ele.position({ ...spot(n) });
    }
    cy.add(plan.edges.filter(e => !cy.getElementById(e.id).length).map(e => ({ group: "edges", data: { id: e.id, source: e.from, target: e.to, ...edgeData(e) }, pannable: true })));
    for (const e of plan.edges) set(cy.getElementById(e.id), edgeData(e));
    cy.nodes(".here").filter(n => n.id() !== here).removeClass("here");
    if (here) cy.getElementById(here).addClass("here");
  });
  if (first || mind.refit) { mind.refit = false; if (memory.view) centreView(memory.view); else cy.fit(undefined, 22); }
  $("#m-graph-count").textContent = `${plan.things} things · ${plan.edges.length} links${hereWords(model)}`;
  markChoice();
  renderGraphDetail();
}
function hereWords(model) {
  if (!mind.herePath) return "";
  const at = placeLabel(mind.herePath);
  return model.here.startsWith("place:") ? ` · she is at ${at}` : ` · she is at ${at}, where she knows nothing yet`;
}
// The chosen node or link, and what it touches, stand out.
function markChoice() {
  const cy = mind.cy;
  if (!cy) return;
  const chosen = mind.selected ? cy.getElementById(mind.selected) : cy.collection();
  cy.batch(() => {
    cy.elements(".near, .chosen, .here, .dim").removeStyle(OWN_SIZE).removeClass("near chosen dim quiet");
    const all = kept().links;
    cy.edges().toggleClass("off", !all);
    if (!chosen.length) return;
    const near = chosen.isEdge() ? chosen.union(chosen.connectedNodes()) : chosen.closedNeighborhood();
    // An open area's links are those of what it holds, and what they reach.
    const held = chosen.isNode() ? chosen.descendants() : cy.collection(), links = held.connectedEdges();
    const inside = held.union(links).union(links.connectedNodes());
    near.union(inside).edges().removeClass("off");
    cy.elements().not(near).not(inside).not(inside.ancestors()).not(near.ancestors()).addClass("dim");
    near.not(chosen).addClass("near");
    chosen.addClass(chosen.isEdge() ? "near" : "chosen");
  });
  graphLabels();
}
function chooseInGraph(id) { hideTip(); mind.selected = id; markChoice(); renderGraphDetail(); }
function foldGroup(id, fold) {
  const memory = kept();
  if (!mind.tree || !mind.tree.isGroup(id)) return;
  if (fold === undefined ? !memory.open.has(id) : !fold) memory.open.add(id); else memory.open.delete(id);
  mind.selected = id;
  saveGraph(); renderGraph();
}
// Show one node: its kind on, its groups open, chosen and in the middle.
function revealNode(id, scroll) {
  const v = mind.model && mind.model.nodes.get(id);
  if (!v) return;
  if (byTopic() && v.hub || !byTopic() && v.kind === "topic") return;
  const memory = kept();
  memory.hidden.delete(v.kind);
  const tree = mind.tree;
  if (tree) for (const up of tree.above(id)) memory.open.add(up);
  mind.selected = id;
  // A group shows for what it holds or what names it: those kinds on too.
  if (tree && tree.isGroup(id) && !(mind.plan && mind.plan.nodes.some(n => n.id === id))) {
    const within = x => x === id || tree.above(x).includes(id);
    for (const x of tree.nodes.values()) if (within(x.id) || [...tree.near.get(x.id)].some(within)) memory.hidden.delete(x.kind);
  }
  saveGraph(); renderGraph(); goToNode(id);
  if (scroll) $("#m-graph-wrap").scrollIntoView({ block: "nearest", behavior: stillMotion() ? "auto" : "smooth" });
}
// A small bubble at the pointer: a node's name and first words, or a link
// as a sentence.
function showTip(ele, p) {
  const tip = $("#m-graph-tip"), wrap = $("#m-graph-wrap"), model = mind.model;
  if (!model || !p || ele.data("area")) return;
  if (ele.isEdge()) tip.replaceChildren(node("span", "", linkSentence(ele.id())));
  else {
    const v = model.nodes.get(ele.id());
    if (!v) return;
    const first = v.texts.find(t => t.text) || {}, words = first.summary || first.text || v.meta[0] || "";
    tip.replaceChildren(node("b", "", v.label), node("small", "muted", `${KNOW_KINDS[v.kind][0].replace(/s$/, "")}${ele.data("count") ? ` · ${ele.data("count")} inside` : ""}`), ...(words ? [node("span", "", shorten(clean(words), 160))] : []));
  }
  tip.hidden = false;
  tip.style.left = `${Math.max(4, Math.min(p.x + 12, wrap.clientWidth - tip.offsetWidth - 4))}px`;
  tip.style.top = `${p.y + 14 + tip.offsetHeight > wrap.clientHeight ? Math.max(4, p.y - tip.offsetHeight - 10) : p.y + 14}px`;
}
function hideTip() { $("#m-graph-tip").hidden = true; }
function linkSentence(id) {
  const e = mind.plan && mind.plan.edges.find(x => x.id === id), name = x => (mind.model.nodes.get(x) || {}).label || x;
  return e ? `${name(e.from)} — ${edgeWords(e)}${e.term && e.n === 1 ? ` (“${e.term}”)` : ""} — ${name(e.to)}` : "";
}
// The keyboard: the arrows step to the nearest node that way, Page Up and
// Page Down out to its group and back in, Enter folds or opens a group, + and - zoom, 0 shows everything, Escape lets go.
function stepGraph(dx, dy) {
  const cy = mind.cy, dots = cy.nodes("[area = 0]"), from = cy.getElementById(mind.selected);
  if (!dots.length) return;
  if (!from.length || from.isEdge()) { const start = cy.nodes(".here"); return revealNode((start.length ? start[0] : dots[0]).id()); }
  const p = from.position();
  let best = null, least = Infinity;
  dots.forEach(n => {
    if (n.id() === from.id()) return;
    const q = n.position(), along = (q.x - p.x) * dx + (q.y - p.y) * dy, off = Math.abs((q.x - p.x) * dy) + Math.abs((q.y - p.y) * dx);
    if (along > 1 && along + 2 * off < least) { least = along + 2 * off; best = n; }
  });
  if (best) { chooseInGraph(best.id()); goToNode(best.id()); }
}
// Out to the group around the chosen node, or in to the first thing it holds.
function stepLevel(out) {
  const plan = mind.plan, tree = mind.tree;
  if (!plan || !tree) return;
  const to = out ? tree.parentOf(mind.selected) : (plan.nodes.find(n => tree.parentOf(n.id) === mind.selected) || {}).id;
  if (to) { chooseInGraph(to); goToNode(to); }
}
$("#m-graph-wrap").addEventListener("keydown", e => {
  if (!mind.cy || e.ctrlKey || e.metaKey || e.altKey || e.target !== e.currentTarget) return;
  const step = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] }[e.key];
  if (step) stepGraph(...step);
  else if (e.key === "PageUp" || e.key === "PageDown") stepLevel(e.key === "PageUp");
  else if (e.key === "Enter" || e.key === " ") foldGroup(mind.selected);
  else if (e.key === "+" || e.key === "=") zoomGraph(1.3);
  else if (e.key === "-") zoomGraph(1 / 1.3);
  else if (e.key === "0") fitGraph();
  else if (e.key === "Escape" && mind.selected) chooseInGraph("");
  else return;
  e.preventDefault();
});
$("#m-graph-in").onclick = () => zoomGraph(1.4);
$("#m-graph-out").onclick = () => zoomGraph(1 / 1.4);
$("#m-graph-fit").onclick = fitGraph;
// The only thing that moves nodes: a new layout, asked for.
$("#m-graph-tidy").onclick = () => {
  if (!mind.cy || !mind.model) return;
  const memory = kept();
  memory.at.clear(); memory.view = null;
  mind.cy.elements().remove();
  mind.refit = true;
  renderGraph(); saveGraph();
};
$("#m-graph-collapse").onclick = () => { const m = kept(); m.open.clear(); m.links = false; m.hidden.clear(); for (const kind of QUIET_KINDS) m.hidden.add(kind); mind.selected = ""; saveGraph(); renderGraph(); };
// Everything she knows: every group open, every kind and every link.
$("#m-graph-expand").onclick = () => {
  if (!mind.tree) return;
  const m = kept();
  for (const id of mind.tree.nodes.keys()) if (mind.tree.isGroup(id)) m.open.add(id);
  m.hidden.clear(); m.links = true;
  saveGraph(); renderGraph();
};
$("#m-graph-links").onclick = () => { const m = kept(); m.links = !m.links; saveGraph(); renderGraph(); };
$$("[data-group]").forEach(b => { b.onclick = () => {
  const mode = b.dataset.group === "topic" ? "topic" : "place";
  if (mode === mind.group) return;
  mind.group = mode;
  try { localStorage.setItem(GROUP_KEY, mode); } catch { /* private mode */ }
  mind.selected = "";
  if (mind.cy) mind.cy.elements().remove();
  mind.refit = true;
  renderGraph();
}; });
// Find: every match in turn, each brought into the middle.
function findInGraph(turn) {
  const q = $("#m-graph-find").value.trim().toLowerCase(), note = $("#m-graph-found");
  if (!q || !mind.tree) { note.textContent = ""; mind.found = null; return; }
  // A name that is just that first (a group before a thing), then names
  // holding it, then texts.
  const fits = v => { const name = v.label.toLowerCase(); return (name === q ? 4 : name.includes(q) ? 2 : 0) + (mind.tree.isGroup(v.id) ? 1 : 0); };
  const hits = [...mind.tree.nodes.values()].filter(v => [v.label, ...v.meta, ...v.texts.map(t => t.text)].join(" ").toLowerCase().includes(q))
    .sort((a, b) => fits(b) - fits(a) || (a.id < b.id ? -1 : 1)).map(v => v.id);
  const last = mind.found && mind.found.q === q ? hits.indexOf(mind.found.id) : -1;
  if (!hits.length) { note.textContent = "Nothing matches"; mind.found = null; return; }
  const next = (last + turn + hits.length) % hits.length;
  mind.found = { q, id: hits[last < 0 ? 0 : next] };
  note.textContent = `${hits.indexOf(mind.found.id) + 1} of ${hits.length}`;
  revealNode(mind.found.id);
}
$("#m-graph-find").addEventListener("keydown", e => { if (e.key === "Enter") { e.preventDefault(); findInGraph(e.shiftKey ? -1 : 1); } });
$("#m-graph-find").oninput = () => { mind.found = null; $("#m-graph-found").textContent = $("#m-graph-find").value.trim() ? "Enter to find" : ""; };
// The box changed size: the same spot stays in the middle, nothing moves.
new ResizeObserver(() => {
  const box = $("#m-graph");
  if (!box.clientWidth || !box.clientHeight) return;
  if (!mind.cy) { if (mindShown()) renderGraph(); return; }
  if (mind.room && mind.room[0] === box.clientWidth && mind.room[1] === box.clientHeight) return;
  mind.room = [box.clientWidth, box.clientHeight];
  mind.cy.resize();
  if (kept().view) centreView(kept().view); else mind.cy.fit(undefined, 22);
}).observe($("#m-graph-wrap"));
function renderGraphChips(tree) {
  const counts = {}, hidden = kept().hidden;
  for (const v of tree.nodes.values()) if (!tree.isGroup(v.id)) counts[v.kind] = (counts[v.kind] || 0) + 1;
  $("#m-graph-links").setAttribute("aria-pressed", String(kept().links));
  const sig = JSON.stringify([counts, [...hidden], mind.group]);
  if (sig === mind.chipSig) return;
  mind.chipSig = sig;
  const chips = Object.keys(KNOW_KINDS).filter(kind => counts[kind]).map(kind => {
    const b = node("button", `chip kind-${kind}`, `${KNOW_KINDS[kind][0]} ${counts[kind]}`);
    b.type = "button";
    b.dataset.kind = kind;
    b.setAttribute("aria-pressed", String(!hidden.has(kind)));
    b.onclick = () => { if (hidden.has(kind)) hidden.delete(kind); else hidden.add(kind); saveGraph(); renderGraph(); const again = $(`#m-graph-kinds [data-kind="${kind}"]`); if (again) again.focus(); };
    return b;
  });
  $("#m-graph-kinds").replaceChildren(...chips);
  $$("[data-group]").forEach(b => b.setAttribute("aria-pressed", String(b.dataset.group === mind.group)));
}
// What the page left out: it asks for every row up to the server's bound.
function renderGraphBound() {
  const k = mind.knowledge || {}, sum = o => Object.values(o || {}).reduce((a, b) => a + b, 0), out = [];
  // The facts list holds the interpreter's hypotheses too.
  const texts = sum(k.world_counts), facts = sum(k.fact_counts) + sum(k.hypothesis_counts);
  if ((k.world || []).length < texts) out.push(`the newest ${(k.world || []).length.toLocaleString()} of ${texts.toLocaleString()} texts`);
  if ((k.leads || []).length >= ROW_LIMIT) out.push(`the newest ${ROW_LIMIT.toLocaleString()} leads`);
  if ((k.facts || []).length < facts) out.push(`the newest ${(k.facts || []).length.toLocaleString()} of ${facts.toLocaleString()} facts`);
  if ((k.observations || []).length >= ROW_LIMIT) out.push(`the newest ${ROW_LIMIT.toLocaleString()} readings`);
  const note = $("#m-graph-bound");
  note.textContent = out.length ? `Not everything is drawn, only ${out.join(", ")}; the rest is in her memory.` : "";
  note.hidden = !out.length;
}
// A node's texts in full, each after its summary: `most` of them, the rest
// behind a button. What did not come with the answer is only counted.
const textsOpen = new Set();
function wholeTexts(v, most, redraw) {
  const texts = v.texts.filter(t => t.text), out = [];
  const shown = textsOpen.has(v.id) ? texts : texts.slice(0, most);
  for (const t of shown) {
    if (t.summary && t.summary !== t.text) out.push(node("p", "", `In short: ${clean(t.summary)}`));
    out.push(node("p", "", clean(t.text)));
  }
  if (texts.length > shown.length) {
    const all = node("button", "secondary small", `Show ${texts.length - shown.length} more`);
    all.type = "button";
    all.onclick = () => { textsOpen.add(v.id); redraw(); };
    out.push(all);
  }
  if (v.more) out.push(node("small", "muted", `and ${v.more} earlier text${v.more === 1 ? "" : "s"} in her memory`));
  return out;
}
function linkChips(label, ids, model) {
  const row = node("div", "m-links"), most = 24;
  row.append(node("small", "muted", label));
  const chip = id => {
    const other = model.nodes.get(id), b = node("button", `chip kind-${other.kind}`, shorten(other.label, 32));
    b.type = "button"; b.title = other.label;
    b.onclick = () => revealNode(id);
    return b;
  };
  row.append(...ids.slice(0, most).map(chip));
  if (ids.length > most) {
    const all = node("button", "secondary small", `Show ${ids.length - most} more`);
    all.type = "button";
    all.onclick = () => all.replaceWith(...ids.slice(most).map(chip));
    row.append(all);
  }
  return row;
}
const GRAPH_HINT = "Double-tap an area to open or fold it. Tap a dot or an area to see its links and what she knows about it. Drag to move, pinch or scroll to zoom; names appear as you come closer.";
function renderGraphDetail() {
  const box = $("#m-graph-detail"), model = mind.model, tree = mind.tree;
  const show = (parts, sig) => {
    if (box.dataset.sig === sig) return;
    // The keyboard stays in the panel, on Fold where that was pressed.
    const at = document.activeElement, inside = at !== box && box.contains(at), fold = inside && at.dataset.fold;
    box.dataset.sig = sig;
    box.replaceChildren(...parts);
    // Another entry starts at its top; a redraw keeps the reading place.
    if (box.dataset.entry !== String(mind.selected)) box.scrollTop = 0;
    box.dataset.entry = String(mind.selected);
    if (inside) ((fold && $("#m-graph-detail [data-fold]")) || box).focus({ preventScroll: true });
  };
  const v = model && tree && tree.nodes.get(mind.selected);
  if (!v) {
    const e = mind.plan && mind.plan.edges.find(x => x.id === mind.selected);
    if (!e) { show([node("span", "muted small", GRAPH_HINT)], "hint"); return; }
    const said = linkSentence(e.id);
    show([node("strong", "", said), linkChips("Between: ", [e.from, e.to], model)], said);
    return;
  }
  const group = tree.isGroup(v.id), folded = group && !kept().open.has(v.id), count = (mind.plan.nodes.find(n => n.id === v.id) || {}).count || 0;
  const head = node("div", "reading-head");
  head.append(node("b", "", KNOW_KINDS[v.kind][0].replace(/s$/, "")), node("strong", "", v.label));
  if (v.id === model.here) head.append(node("span", "flag good", "she is here"));
  if (group) head.append(node("span", "flag", `${count} inside`));
  if (v.at) head.append(node("time", "", when(v.at)));
  const parts = [head], sig = [v.id, v.label, v.at, v.texts, v.meta, count, folded, v.id === model.here];
  if (group && (count || folded)) {
    const fold = node("button", "secondary small", folded ? "Open" : "Fold");
    fold.type = "button"; fold.dataset.fold = "1"; fold.onclick = () => foldGroup(v.id);
    head.append(fold);
  }
  const up = tree.above(v.id).map(id => tree.nodes.get(id).label).reverse();
  if (up.length) parts.push(node("small", "muted", up.join(" · ")));
  const page = journalFor(v);
  if (page) {
    const open = node("button", "secondary small", "Open in her journal");
    open.type = "button"; open.onclick = () => openJournal(page.key);
    parts.push(node("p", "", page.summary), open);
    sig.push(page.key, page.updated_at);
  }
  for (const m of v.meta.slice(0, 6)) parts.push(node("small", "", m));
  parts.push(...wholeTexts(v, 6, renderGraphDetail));
  sig.push(textsOpen.has(v.id), v.more);
  // What it holds, then its links by what they mean.
  const rows = new Map(), note = (label, id) => { if (!rows.has(label)) rows.set(label, new Set()); rows.get(label).add(id); };
  if (group) for (const x of tree.nodes.keys()) if (tree.parentOf(x) === v.id) note("Inside", x);
  for (const e of model.edges.values()) {
    const other = e.from === v.id ? e.to : e.to === v.id ? e.from : "";
    if (!other || !tree.nodes.has(other) || (group && tree.parentOf(other) === v.id)) continue;
    note(RELATIONS[e.type][e.from === v.id ? 1 : 2], other);
  }
  for (const [label, ids] of rows) { parts.push(linkChips(`${label}: `, [...ids], model)); sig.push(label, [...ids]); }
  show(parts, JSON.stringify(sig));
}

// ----- Knowledge and lore: the same nodes as grouped cards -----
const LORE_ORDER = ["lead", "quest", "npc", "book", "painting", "sign", "sight", "item", "lesson", "fact", "reading"];
const loreOpen = new Set(["lead"]), loreAll = new Set();
function renderLore() {
  const model = mind.model;
  if (!model) return;
  const q = $("#m-lore-search").value.trim().toLowerCase();
  const matches = v => !q || [v.label, ...v.meta, ...v.texts.map(t => `${t.summary || ""} ${t.text}`), placeLabel(v.map)].join(" ").toLowerCase().includes(q);
  const groups = LORE_ORDER.map(kind => [kind, [...model.nodes.values()].filter(v => v.kind === kind && !v.hub && matches(v)).sort((a, b) => (b.at || 0) - (a.at || 0))]).filter(([, list]) => list.length);
  const k = mind.knowledge || {};
  const wc = k.world_counts || {}, total = Object.entries(wc).reduce((a, [x, n]) => a + (x === "digest" ? 0 : n), 0);
  $("#m-lore-summary").textContent = `${total.toLocaleString()} texts read (${Object.entries(wc).filter(([x]) => x !== "digest").map(([x, n]) => `${n} ${x}`).join(", ") || "none yet"}) · ${(k.leads || []).length} leads · ${Object.values(k.fact_counts || {}).reduce((a, b) => a + b, 0)} facts${k.busy || k.late ? " · her memory is busy; trying again shortly" : ""}`;
  const sections = groups.map(([kind, list]) => {
    const box = node("details", `m-group kind-${kind}`);
    box.open = !!q || loreOpen.has(kind);
    box.ontoggle = () => { if (q) return; if (box.open) loreOpen.add(kind); else loreOpen.delete(kind); };
    box.append(node("summary", "", `${KNOW_KINDS[kind][0]} (${list.length})`));
    const inner = node("div", "list");
    const most = loreAll.has(kind) ? list.length : 40;
    for (const v of list.slice(0, most)) {
      const row = node("div", `reading${v.status === "open" || v.status === "active" ? " open" : ""}`);
      const head = node("div", "reading-head");
      head.append(node("b", "", v.label));
      if (v.status) head.append(node("span", `flag${v.status === "open" || v.status === "active" ? " good" : ""}`, v.status));
      if (v.map) head.append(node("span", "muted", placeLabel(v.map)));
      if (v.at) head.append(node("time", "", when(v.at)));
      if (mind.graphable(v)) {
        const show = node("button", "secondary small", "Graph");
        show.type = "button"; show.title = "Show it in the graph";
        show.onclick = () => revealNode(v.id, true);
        head.append(show);
      }
      row.append(head);
      for (const m of v.meta) row.append(node("small", "", m));
      row.append(...wholeTexts(v, 3, renderLore));
      inner.append(row);
    }
    if (list.length > most) {
      const all = node("button", "secondary small", `Show all ${list.length}`);
      all.type = "button";
      all.onclick = () => { loreAll.add(kind); renderLore(); };
      inner.append(all);
    }
    box.append(inner);
    return box;
  });
  fill($("#m-lore"), sections, q ? "Nothing matches." : "She has not read anything yet.");
}
// Any node the graph has: the Graph button opens its groups and switches
// its kind on.
mind.graphable = v => !!mind.cy && !!mind.model && mind.model.nodes.has(v.id);
$("#m-lore-search").oninput = renderLore;

// ----- Her journal: her own pages (journals.py), one open at a time -----
const JOURNAL_KINDS = { island: "Islands and lands", region: "Regions", place: "Places", person: "People", creature: "Creatures" };
const JOURNAL_VIEWS = { deadly: "bad", evil: "bad", shady: "warn", risky: "warn", tough: "warn", safe: "good", kind: "good", helpful: "good", easy: "good", fond: "good", trust: "good", admire: "good", amused: "good", wary: "warn", dislike: "bad" };
// ----- Pictures from her imagination (pictures.py) -----
const IMAGINED = "Drawn by an image model from her own words: how she imagines it, not how it looks in the game";
function picture(key, kind, alt, instead) {
  const file = ((mind.journals || {}).pictures || {})[key];
  if (!file) return null;
  const img = node("img", kind);
  img.src = `/api/pictures/${encodeURIComponent(file)}`; img.alt = alt; img.title = IMAGINED;
  img.loading = "lazy"; img.decoding = "async";
  img.onerror = () => { if (instead) img.replaceWith(instead); else (img.closest("figure") || img).remove(); };
  return img;
}
function captioned(key, alt) {
  const img = picture(key, `m-picture${key.startsWith("person:") ? " portrait" : ""}`, alt);
  if (!img) return [];
  const figure = node("figure", "m-figure");
  figure.append(img, node("figcaption", "muted", "As she imagines it"));
  return [figure];
}
function journalPages() { return ((mind.journals || {}).pages) || []; }
// The page on a node of the graph: places and regions share its ids, a
// person goes by name.
function journalFor(v) {
  return journalPages().find(p => p.key === v.id || (v.kind === "npc" && p.kind === "person" && p.name.toLowerCase() === v.label.toLowerCase()));
}
function journalHead(p) {
  const head = node("div", "reading-head");
  head.append(node("b", "", p.kind === "world" ? "The world" : JOURNAL_KINDS[p.kind].replace(/^People$/, "Person").replace(/^Islands and lands$/, "Island").replace(/s$/, "")), node("strong", "", p.name));
  if (p.view && p.view !== "unsure") head.append(node("span", `flag ${JOURNAL_VIEWS[p.view] || ""}`.trim(), p.view));
  head.append(node("time", "", `${p.revision > 1 ? "rewritten" : "written"} ${when(p.updated_at)}`));
  return head;
}
function openJournal(key, focus = true) {
  mind.journalKey = key;
  renderJournal();
  if (focus) $("#m-journal").focus({ preventScroll: true });
}
function renderJournal() {
  if (!mind.journals) return;
  const pages = journalPages(), by = new Map(pages.map(p => [p.key, p])), w = mind.journals.writer || {}, box = $("#m-journal");
  $("#m-journal-summary").textContent = `${pages.length} page${pages.length === 1 ? "" : "s"}${w.active ? w.waiting ? ` · ${w.waiting} still to write or rewrite` : "" : " · the writer is off"}`;
  const names = JSON.stringify(pages.map(p => p.name));
  if (mind.journalNames !== names) {
    mind.journalNames = names;
    $("#m-journal-names").replaceChildren(...[...new Set(pages.map(p => p.name))].sort().map(n => { const o = document.createElement("option"); o.value = n; return o; }));
  }
  // The world, until it is written: what no written page holds.
  const page = by.get(mind.journalKey) || by.get("world:");
  const below = pages.filter(p => p !== page && (page ? p.parent === page.key || (page.kind === "world" && !by.has(p.parent)) : !by.has(p.parent)));
  const sig = JSON.stringify([page && [page.key, page.updated_at, (mind.journals.pictures || {})[page.key]], below.map(p => [p.key, p.view])]);
  if (box.dataset.sig === sig) return;
  box.dataset.sig = sig;
  const parts = [], chip = p => {
    const b = node("button", `chip${JOURNAL_VIEWS[p.view] ? ` ${JOURNAL_VIEWS[p.view]}` : ""}`, p.name);
    b.type = "button"; b.title = p.summary; b.onclick = () => openJournal(p.key);
    return b;
  };
  const row = (label, list) => { const r = node("div", "chips"); r.append(node("small", "muted", label), ...list.map(chip)); return r; };
  if (page) {
    const up = [], seen = new Set([page.key]);
    for (let p = by.get(page.parent) || (page.kind !== "world" && by.get("world:")); p && !seen.has(p.key); p = by.get(p.parent) || (p.kind !== "world" && by.get("world:"))) { seen.add(p.key); up.unshift(p); }
    if (up.length) parts.push(row("Part of", up));
    parts.push(journalHead(page), ...captioned(page.key, `${page.name}, as she imagines it`));
    if (page.opinion) parts.push(node("blockquote", "m-opinion", page.opinion));
    parts.push(node("p", "m-journal-text", page.text));
    for (const old of page.was || []) parts.push(node("small", "muted", `Before, on ${when(old.at)}, ${old.view}: “${old.opinion}”`));
  } else parts.push(node("span", "muted", pages.length ? "Her page on the whole world comes last, once the others are written." : "She has not written anything yet."));
  for (const [kind, label] of Object.entries(JOURNAL_KINDS)) {
    const list = below.filter(p => p.kind === kind).sort((a, b) => a.name.localeCompare(b.name));
    if (list.length) parts.push(row(label, list));
  }
  box.replaceChildren(...parts);
}
// ----- Her diary (diary.py): dated entries, the newest first -----
const GOOD_MOODS = ["happy", "proud", "curious", "calm"], BAD_MOODS = ["angry", "sad", "scared", "frustrated"];
const diaryOpen = { most: 2 };
// The daily digests kept before she had a diary are its oldest entries,
// shown once every newer one is loaded.
function diaryEntries() {
  const { diary = [], diary_total: total = 0 } = mind.journals || {};
  if (diary.length < total) return [...diary];
  const old = ((mind.knowledge || {}).world || []).filter(w => w.kind === "digest")
    .map(w => ({ id: `old-${w.id}`, at: w.first_at, kind: "learned", title: "What I had learned", mood: "", text: w.text }));
  return [...diary, ...old].sort((a, b) => b.at - a.at);
}
function diaryHead(e) {
  const head = node("div", "m-diary-head");
  head.append(node("h3", "", e.title), node("time", "", when(e.at)));
  if (e.mood) head.append(node("span", `flag ${GOOD_MOODS.includes(e.mood) ? "good" : BAD_MOODS.includes(e.mood) ? "warn" : ""}`.trim(), e.mood));
  return head;
}
// ----- Her thoughts (thoughts.py): the last one, the others on request -----
function renderThoughts() {
  if (!mind.journals) return;
  const all = mind.journals.thoughts || [], box = $("#m-thoughts"), sig = JSON.stringify(all.map(t => t.id));
  if (sig === mind.thoughtSig) return;
  mind.thoughtSig = sig;
  box.hidden = !all.length;
  if (!all.length) return;
  const wasOpen = !!$("#m-thoughts details[open]");
  const line = t => {
    const quote = node("blockquote", "m-thought"), foot = node("footer"), about = clean(t.about);
    foot.append(node("time", "", when(t.at)));
    if (t.mood) foot.append(node("span", `flag ${GOOD_MOODS.includes(t.mood) ? "good" : BAD_MOODS.includes(t.mood) ? "warn" : ""}`.trim(), t.mood));
    foot.append(node("span", "", about.length > 140 ? `${about.slice(0, 139)}…` : about));
    quote.append(node("p", "", clean(t.text)), foot);
    return quote;
  };
  const parts = [node("small", "muted", "On her mind"), line(all[0])];
  if (all.length > 1) {
    const old = node("details", "m-group");
    old.open = wasOpen;
    old.append(node("summary", "", `Earlier thoughts (${all.length - 1})`), ...all.slice(1).map(line));
    parts.push(old);
  }
  box.replaceChildren(...parts);
}
function renderDiary() {
  renderThoughts();
  if (!mind.journals) return;
  const all = diaryEntries(), days = all.filter(e => e.kind !== "game"), views = all.filter(e => e.kind === "game");
  const drawn = mind.journals.pictures || {}, sig = JSON.stringify([all.map(e => [e.id, drawn[`diary:${e.id}`]]), diaryOpen.most, mind.journals.diary_total]);
  if (sig === mind.diarySig) return;
  mind.diarySig = sig;
  const count = Math.max(all.length, mind.journals.diary_total || 0);
  $("#m-diary-count").textContent = count ? `${count} entr${count === 1 ? "y" : "ies"}` : "";
  const rows = days.slice(0, diaryOpen.most).map(e => {
    const entry = node("article", "m-diary-entry");
    entry.append(diaryHead(e), ...captioned(`diary:${e.id}`, `A moment of “${e.title}”, as she imagines it`), node("p", "", clean(e.text)));
    return entry;
  });
  const unloaded = (mind.journals.diary || []).length < (mind.journals.diary_total || 0);
  if (days.length > diaryOpen.most || unloaded) {
    const more = node("button", "secondary small", "Show older entries");
    more.type = "button";
    more.onclick = () => {
      const from = diaryOpen.most;
      diaryOpen.most += 10;
      renderDiary();
      if (unloaded) pollMind(true);
      // On to the first of the older ones, for the keyboard too.
      const next = $$("#m-diary .m-diary-entry")[from];
      if (next) { next.tabIndex = -1; next.focus({ preventScroll: true }); }
    };
    rows.push(more);
  }
  fill($("#m-diary"), rows, "Her first entry comes after some play.");
  renderGameView(views);
}
function renderGameView([now, ...before]) {
  const box = $("#m-game"), sig = JSON.stringify([now && now.id, before.length]);
  if (sig === mind.gameSig) return;
  mind.gameSig = sig;
  const wasOpen = !!$("#m-game details[open]");
  box.hidden = !now;
  if (!now) return;
  const list = (label, points) => { const ul = node("ul", "", ""); ul.append(...points.map(p => node("li", "", p))); return [node("h4", "", label), ul]; };
  const parts = [node("small", "muted", "What she thinks of the game"), diaryHead(now)];
  if (now.score) parts.push(node("p", "m-score", `${now.score} out of 10`));
  parts.push(node("p", "", now.text));
  if ((now.loves || []).length) parts.push(...list("Enjoys", now.loves));
  if ((now.hates || []).length) parts.push(...list("Would change", now.hates));
  if (before.length) {
    const old = node("details", "m-group");
    old.open = wasOpen;
    old.append(node("summary", "", `Earlier views (${before.length})`), ...before.map(e => {
      const entry = node("article", "m-diary-entry");
      entry.append(diaryHead(e), node("p", "", `${e.score ? `${e.score} out of 10. ` : ""}${e.text}`));
      return entry;
    }));
    parts.push(old);
  }
  box.replaceChildren(...parts);
}

// ----- People she has met: her pages on them, by what she thinks -----
const people = { view: "", all: false };
const PEOPLE_FIRST = 12;
function renderPeople() {
  if (!mind.journals) return;
  const pages = journalPages(), by = new Map(pages.map(p => [p.key, p]));
  const met = pages.filter(p => p.kind === "person").sort((a, b) => !!b.opinion - !!a.opinion || b.updated_at - a.updated_at);
  const counts = {};
  for (const p of met) if (p.opinion) counts[p.view] = (counts[p.view] || 0) + 1;
  if (people.view && !counts[people.view]) people.view = "";
  const sig = JSON.stringify([met.map(p => [p.key, p.updated_at, p.parent, (mind.journals.pictures || {})[p.key]]), people]);
  if (sig === mind.peopleSig) return;
  mind.peopleSig = sig;
  const painted = met.some(p => (mind.journals.pictures || {})[p.key]);
  $("#m-people-count").textContent = met.length ? `${met.length} people${painted ? " · portraits as she imagines them" : ""}` : "";
  $("#m-people-views").replaceChildren(...Object.entries(counts).sort((a, b) => b[1] - a[1]).map(([view, n]) => {
    const b = node("button", "chip", `${view} ${n}`);
    b.type = "button"; b.dataset.feeling = view;
    b.setAttribute("aria-pressed", String(people.view === view));
    b.onclick = () => { people.view = people.view === view ? "" : view; renderPeople(); const again = $(`#m-people-views [data-feeling="${view}"]`); if (again) again.focus(); };
    return b;
  }));
  const wanted = met.filter(p => !people.view || (p.opinion && p.view === people.view));
  const cards = wanted.slice(0, people.all || people.view ? wanted.length : PEOPLE_FIRST).map(p => {
    const card = node("button", "m-person"), words = node("span", "m-person-words"), head = node("span", "m-person-head");
    card.type = "button"; card.title = "Open her page on them"; card.dataset.key = p.key;
    card.onclick = () => { openJournal(p.key); $("#m-journal").scrollIntoView({ block: "nearest" }); };
    head.append(node("strong", "", p.name));
    if (p.view && p.view !== "unsure") head.append(node("span", `flag ${JOURNAL_VIEWS[p.view] || ""}`.trim(), p.view));
    words.append(head);
    if (by.get(p.parent) && p.parent !== "world:") words.append(node("small", "muted", by.get(p.parent).name));
    words.append(node("span", p.opinion ? "m-opinion" : "", p.opinion || p.summary));
    if ((p.was || []).length) words.append(node("small", "muted", `She used to feel ${p.was[0].view} about them.`));
    // The name stands beside it, so a screen reader needs no more.
    const letter = node("span", "m-face", p.name.slice(0, 1));
    card.append(picture(p.key, "m-face", "", letter) || letter, words);
    return card;
  });
  if (wanted.length > cards.length) {
    const all = node("button", "secondary small", `Show all ${wanted.length}`);
    all.type = "button"; all.onclick = () => { people.all = true; renderPeople(); const next = $$("#m-people .m-person")[PEOPLE_FIRST]; if (next) next.focus({ preventScroll: true }); };
    cards.push(all);
  }
  const at = document.activeElement, key = at && at.closest("#m-people") ? at.dataset.key : "";
  fill($("#m-people"), cards, "She has not spoken to anyone yet.");
  const again = key && cards.find(card => card.dataset.key === key);
  if (again) again.focus({ preventScroll: true });
}
$("#m-journal-find").onchange = () => {
  const q = $("#m-journal-find").value.trim().toLowerCase();
  if (!q) return;
  const hits = journalPages().filter(p => p.name.toLowerCase().includes(q)).sort((a, b) => a.name.length - b.name.length);
  if (hits.length) { openJournal(hits[0].key, false); $("#m-journal-find").value = ""; }
};

// ----- polling and redraws -----
async function pollMind(now = false) {
  if (!mindShown() || mind.busy) return;
  if (!now && Date.now() - mind.at < 15000) return;
  mind.busy = true;
  mind.at = Date.now();
  mind.since = mind.since || mind.at;
  pollReview();
  try {
    const [k, f, j] = await Promise.all([
      fetch("/api/knowledge?per_source=3&fact_limit=10000&world_limit=10000&lead_limit=10000&links=1", { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null),
      fetch("/api/feedback?limit=30", { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null),
      fetch(`/api/journals?diary=${diaryOpen.most + 60}`, { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null),
    ]);
    // A busy memory sends no pages: the last ones stay.
    if (j && !j.busy) mind.journals = j;
    if (k) mind.knowledge = keepAnswer(mind.knowledge, k, Date.now());
    if (f) mind.feedback = f;
    // Never answered yet: say so rather than leave "Loading…".
    if (!mind.knowledge) fill($("#m-lore"), [], "Her knowledge is unavailable; trying again shortly.");
    if (!mind.feedback) fill($("#m-feedback"), [], "Her feedback is unavailable; trying again shortly.");
    if (!mind.journals) for (const id of ["#m-journal", "#m-diary", "#m-people"]) fill($(id), [], "Her journal is unavailable; trying again shortly.");
    renderDiary();
    renderPeople();
    renderJournal();
    renderMindKnowledge();
    renderMindFeedback();
    renderMindModels();
  } finally { mind.busy = false; }
}
function renderMindKnowledge() {
  // Never loaded: the "unavailable" note stays until an answer comes.
  if (!mind.knowledge) return;
  mind.model = knowledgeModel();
  const sig = JSON.stringify([mind.model.here, mind.herePath, [...mind.model.nodes.values()].map(v => [v.id, v.label, v.texts.length, v.at, v.status, v.parent]), [...mind.model.edges.keys()], !!(mind.cy && mind.cy.nodes().length), !!(mind.knowledge.busy || mind.knowledge.late)]);
  if (sig === mind.loreSig && !mind.waiting) return;
  mind.loreSig = sig;
  // The text list never depends on the drawing.
  try { renderGraph(); } catch (error) { console.error(error); graphNote(GRAPH_FAILED); }
  renderLore();
}
function renderMindSlow() {
  if (!mindShown()) return;
  const sig = JSON.stringify([slow.choices && slow.choices.recent, (slow.decisions || []).slice(-60), slow.internals && slow.internals.combat, slow.post_mortems, slow.interpreter, slow.embeddings, slow.quest_journal]);
  if (sig === mind.slowSig) return;
  mind.slowSig = sig;
  renderMindChoices(); renderMindLedger(); renderMindCombat(); renderMindModels();
  if (mind.knowledge) renderMindKnowledge();
}
// The Sera poll hands its answer here: guidance and the chat's counters.
function mindSera(s) { mind.sera = s; if (mindShown()) { renderMindGuidance(); renderMindModels(); } }
(function initView() {
  let saved = "mind";
  try { saved = localStorage.getItem(VIEW_KEY) || "mind"; } catch { /* private mode */ }
  setView(saved === "live" ? "live" : "mind", false, true);
})();

// ---------- Sera (the owner's chat with her) ----------
// Text nodes only: chat, proposals and guidance are shown with node() and
// textContent, never as HTML. Nothing runs until Confirm is pressed.
const sera = { session: "", sig: "", busy: false, cards: new Map(), open: new Set(), running: false,
  scroll: new Map(), restore: [] };
// One stage of a turn (the plan, a tool call, a condense, the answer) as a
// collapsed bubble: its label and a one-line status, opening to its tool,
// arguments and reasoning (text only). ``key`` remembers an opened one
// across redraws.
function seraStage(stage, key, running) {
  const label = clean(stage.label || "working");
  const status = running ? `${label}…` : `${label}${stage.summary ? ` · ${clean(stage.summary)}` : ""}`;
  const fold = node("details", `sera-stage${running ? " running" : ""}`);
  fold.append(node("summary", "", status.charAt(0).toUpperCase() + status.slice(1)));
  const body = node("div", "sera-stage-body");
  if (stage.tool) body.append(node("small", "", `Tool ${clean(stage.tool)}${stage.args ? ` with ${clean(stage.args)}` : ""}`));
  if (stage.reasoning) {
    // Its scroll is kept across redraws by key, and follows the end while
    // it is there (or new), so growing reasoning can be read as it comes.
    const text = node("div", "sera-think-text", clean(stage.reasoning));
    text.onscroll = () => sera.scroll.set(key, { top: text.scrollTop, end: text.scrollHeight - text.scrollTop - text.clientHeight < 8 });
    sera.restore.push([text, key]);
    body.append(text);
  }
  if (!body.childNodes.length) body.append(node("small", "muted", running ? "Nothing yet." : "No details."));
  fold.append(body);
  fold.open = sera.open.has(key);
  fold.ontoggle = () => { if (fold.open) sera.open.add(key); else sera.open.delete(key); };
  return fold;
}
function seraCard(p, turnText) {
  const card = node("div", `sera-proposal${p.flagged ? " flagged" : ""}`);
  const head = node("div", "reading-head"), expiry = node("span", "flag", "");
  const title = { override: "Proposed safety override", guidance: "Proposed redirect: where she walks or what she farms" }[p.kind] || "Proposed action";
  head.append(node("b", "", title),
    node("span", `flag ${p.flagged ? "bad" : "warn"}`, p.risk), expiry);
  card.append(head, node("span", "", p.summary));
  if (p.warning) card.append(node("span", "warning", p.warning));
  const args = { ...p.args };
  delete args.owner_words;
  card.append(node("small", "", `Tool ${p.tool} with:`), node("pre", "", JSON.stringify(args, null, 2)));
  card.append(node("small", "", `${p.kind === "guidance" ? "Stored as your own message" : "From your message"}: “${clean(p.kind === "guidance" ? p.owner_text : (turnText.get(p.owner_turn) || p.owner_text))}”`));
  const buttons = node("div", "row");
  const yes = node("button", p.flagged ? "danger" : "", "Confirm"), no = node("button", "secondary", "Dismiss");
  yes.onclick = () => { yes.disabled = no.disabled = true; seraPost("/api/sera/confirm", { id: p.id }, `Confirmed ${p.tool}`); };
  no.onclick = () => { yes.disabled = no.disabled = true; seraPost("/api/sera/dismiss", { id: p.id }, "Dismissed"); };
  buttons.append(yes, no);
  card.append(buttons);
  return { card, expiry, yes, no };
}
const SERA_KIND_LABELS = { hint: "Hint", goal: "Goal", fact: "Told fact", override: "Override" };
async function pollSera() {
  if (sera.busy) return;
  sera.busy = true;
  try {
    const r = await fetch(`/api/sera${sera.session ? `?session=${encodeURIComponent(sera.session)}` : ""}`, { cache: "no-store" });
    if (r.ok) renderSera(await r.json());
  } catch { /* offline: the next poll retries */ } finally { sera.busy = false; }
}
function seraPost(path, data, label) {
  return post(path, { session: sera.session, ...data })
    .then(out => { if (label) toast(label); pollSera(); return out; })
    .catch(e => { toast(`${label || "Sera"} failed: ${e.message}`, true); pollSera(); return null; });
}
function renderSera(s) {
  mindSera(s);
  const sig = JSON.stringify([s, Math.floor(Date.now() / 5000)]);
  if (sig === sera.sig) return;
  sera.sig = sig;
  if (!sera.session && s.session) sera.session = s.session;
  const st = s.status || {};
  sera.running = !!(st.busy || st.stage || st.queue);
  $("#sera-status").textContent = s.enabled
    ? `Model ${st.model}${st.context ? ` (${Math.round(st.context / 1024)}k context)` : ""}${st.stage ? ` · ${st.stage}…` : st.busy || st.queue ? " · thinking…" : ""}${st.overflows ? ` · context full ${st.overflows}×` : ""}${st.trimmed ? ` · older messages left out ${st.trimmed}×` : ""}${st.last_error ? ` · last error: ${st.last_error}` : ""}${s.busy ? " · the database is busy" : ""}`
    : "The chat is off (the owner sets --chat-url). Her guidance is listed below.";
  $("#sera-form").hidden = !s.enabled;
  $("#sera-new").hidden = !s.enabled;
  const box = $("#sera-turns"), atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
  const turns = (s.turns || []).map(t => {
    const row = node("div", `sera-turn ${t.role}`);
    // Its stages, collapsed above the answer (text only); a turn stored
    // before stages has one Thinking toggle. The tab redraws every few
    // seconds, so an opened bubble is remembered.
    const stages = t.role !== "owner" && t.data && Array.isArray(t.data.stages) ? t.data.stages : null;
    const thought = !stages && t.role !== "owner" && t.data && typeof t.data.reasoning === "string" ? clean(t.data.reasoning) : "";
    if (stages && stages.length) {
      const list = node("div", "sera-stages");
      stages.forEach((stage, index) => list.append(seraStage(stage || {}, `${t.id}:${index}`, false)));
      row.append(list);
    }
    if (thought) {
      const fold = node("details", "sera-think");
      fold.append(node("summary", "", "Thinking"), node("div", "sera-think-text", thought));
      fold.open = sera.open.has(t.id);
      fold.ontoggle = () => { if (fold.open) sera.open.add(t.id); else sera.open.delete(t.id); };
      row.append(fold);
    }
    if (t.role === "owner") row.append(node("b", "", "You: "));
    else if (t.role === "sera") row.append(node("b", "", "Sera: "));
    row.append(document.createTextNode(clean(t.text)));
    return row;
  });
  // What the running turn of this conversation does now (planning,
  // checking her state, condensing, answering…), below its last message.
  // Its stages as they stream in, and the answer as it is written.
  const liveStages = st.live_session && st.live_session === sera.session && Array.isArray(st.live) ? st.live : [];
  if (!liveStages.length) {
    // No turn running here: its live bubbles' open and scroll state goes.
    for (const key of [...sera.open]) if (key.startsWith("live:")) sera.open.delete(key);
    for (const key of [...sera.scroll.keys()]) if (key.startsWith("live:")) sera.scroll.delete(key);
  }
  if (liveStages.length) {
    const row = node("div", "sera-turn sera sera-live"), list = node("div", "sera-stages");
    liveStages.forEach((stage, index) => list.append(seraStage(stage || {}, `live:${index}`, !(stage && stage.done))));
    row.append(list);
    const last = liveStages[liveStages.length - 1] || {};
    if (!last.tool && last.content) row.append(node("b", "", "Sera: "), document.createTextNode(clean(last.content)));
    turns.push(row);
  }
  if (st.stage && st.stage_session && st.stage_session === sera.session && !liveStages.length) {
    const since = st.stage_since ? Math.max(0, Math.round(Date.now() / 1000 - st.stage_since)) : 0;
    turns.push(node("div", "sera-turn event sera-progress", `Sera is ${st.stage}…${since >= 5 ? ` (${since}s)` : ""}`));
  }
  box.replaceChildren(...(turns.length ? turns : [node("span", "muted", s.enabled ? "Ask her anything about her game, or tell her what to check out." : "")]));
  for (const [text, key] of sera.restore.splice(0)) {
    const kept = sera.scroll.get(key);
    // New: a live one follows its end, a stored one starts at the top.
    text.scrollTop = kept ? (kept.end ? text.scrollHeight : kept.top) : key.startsWith("live:") ? text.scrollHeight : 0;
  }
  if (atEnd) box.scrollTop = box.scrollHeight;
  const now = Date.now() / 1000;
  const turnText = new Map((s.turns || []).map(t => [t.id, t.text]));
  // Cards are kept by proposal id: an existing card only updates its
  // expiry, new ones go at the end, and none is removed while the pointer
  // is over the list, so a click never lands on a card that moved.
  const list = $("#sera-proposals"), live = new Set();
  for (const p of s.proposals || []) {
    live.add(p.id);
    let entry = sera.cards.get(p.id);
    if (!entry) {
      entry = seraCard(p, turnText);
      sera.cards.set(p.id, entry);
      list.append(entry.card);
    }
    entry.expiry.textContent = `expires in ${Math.max(0, Math.round(p.expires_at - now))}s`;
  }
  const hovered = list.matches(":hover");
  for (const [id, entry] of sera.cards) {
    if (live.has(id)) continue;
    entry.yes.disabled = entry.no.disabled = true;
    entry.card.classList.add("ended");
    if (!hovered) { entry.card.remove(); sera.cards.delete(id); }
  }
  $("#sera-badge").textContent = live.size ? String(live.size) : "";
  // Her guidance, folded to one line: the active items, then the ended
  // ones under their own toggle.
  const guidanceRow = g => {
    const row = node("div", "sera-guidance");
    const text = node("div");
    text.append(node("span", `flag ${g.kind === "override" ? "bad" : ""}`.trim(), SERA_KIND_LABELS[g.kind] || g.kind), node("span", "", g.text));
    const ends = g.expires_at ? ` · until ${new Date(g.expires_at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" })}` : "";
    const outcome = g.data && g.data.outcome ? ` · ${g.data.outcome}` : "";
    text.append(node("br"), node("small", "", `${g.status}${ends}${outcome}${g.data && g.data.owner_words ? ` · from your message: “${g.data.owner_words}”` : ""}`));
    row.append(text);
    if (g.removable) {
      const remove = node("button", "secondary small", "Remove");
      remove.onclick = () => { remove.disabled = true; seraPost("/api/sera/guidance", { action: "remove", id: g.id }, "Removed"); };
      row.append(remove);
    }
    return row;
  };
  // In force: active, or still removable (a used one-shot override holds
  // its farm spot until it expires).
  const current = (s.guidance || []).filter(inForce), ended = (s.guidance || []).filter(g => !inForce(g));
  $("#sera-guidance").replaceChildren(...(current.length ? current.map(guidanceRow) : [node("span", "muted", ended.length ? "No active guidance." : "No guidance yet.")]));
  $("#sera-guidance-old").replaceChildren(...ended.map(guidanceRow));
  $("#sera-guidance-ended").hidden = !ended.length;
  $("#sera-guidance-ended-summary").textContent = `Ended (${ended.length})`;
  $("#sera-guidance-summary").textContent = `Her guidance · ${current.length} active${ended.length ? ` · ${ended.length} ended` : ""}`;
}
$("#sera-form").addEventListener("submit", e => {
  e.preventDefault();
  const input = $("#sera-input"), text = input.value.trim();
  if (!text) return;
  input.disabled = true;
  post("/api/sera/message", { session: sera.session, text })
    .then(out => { sera.session = out.session; input.value = ""; pollSera(); })
    .catch(err => toast(`Sera: ${err.message}`, true))
    .finally(() => { input.disabled = false; input.focus(); });
});
$("#sera-proposals").addEventListener("mouseleave", () => { sera.sig = ""; pollSera(); });
$("#sera-new").onclick = () => post("/api/sera/session", {})
  .then(out => { sera.session = out.session; sera.sig = ""; pollSera(); })
  .catch(err => toast(`New conversation failed: ${err.message}`, true));
// Faster while a turn runs, so its stages and answer stream in.
(function seraTick() {
  setTimeout(async () => {
    if (tabVisible("sera")) await pollSera();
    seraTick();
  }, sera.running ? 700 : 2000);
})();

// ---------- polling ----------
let liveBusy = false, slowBusy = false;
async function pollLive() {
  if (liveBusy) return;
  liveBusy = true;
  try {
    const r = await fetch(`/api/state?include=${LIVE_KEYS}`, { cache: "no-store" });
    if (!r.ok) throw Error(`${r.status} ${r.statusText}`);
    const next = await r.json();
    next.map = live.map || {}; // The pulse brings it.
    live = next;
    renderHeader(); renderAlerts(); renderVitals(); renderTask(); renderCharacter(); showOnMap(); renderGround(); renderInventory(); renderChat(); renderSlowLists(); renderReadingLast(); renderMindNow();
  } catch (e) {
    $("#connection").textContent = `Dashboard offline (${e.message})`;
    $("#connection-dot").classList.remove("on");
  } finally { liveBusy = false; }
}
async function pollSlow() {
  if (slowBusy) return;
  slowBusy = true;
  try {
    const r = await fetch(`/api/state?include=${SLOW_KEYS}`, { cache: "no-store" });
    if (r.ok) { slow = await r.json(); renderBuild(); renderFarming(); renderCombatBuild(); renderDeaths(); renderKeyHunts(); renderTrends(); renderSlowLists(); renderEquipment(); renderUnlocks(); renderVoyages(); renderBlocks(); renderLearned(); renderShadow(); if (tabVisible("internals")) renderInternals(); if (tabVisible("activity") && $("#activity-mode").value !== "record") renderActivity(); }
    if (tabVisible("knowledge")) pollKnowledge();
    if (tabVisible("farming")) { pollTerrain(); pollOwnerWatch(); }
    if (tabVisible("feedback")) pollFeedback();
    // The Mind view: its slow cards, and its knowledge every 15 s.
    if (mindShown()) { renderMindSlow(); pollMind(); }
    // The proposal badge shows on every tab.
    if (!tabVisible("sera")) pollSera();
  } finally { slowBusy = false; }
}
// The live pulse (GET /api/live): her position, vitals, action and task
// four times a second. The full live slice above stays at once a second: it
// is the costly one. The map polls for itself (drawn_map.js).
const PULSE_MS = 250;
async function pollPulse() {
  if (document.hidden || liveBusy || !live.phase) return;
  const r = await fetch("/api/live", { cache: "no-store" });
  if (!r.ok) return;
  Object.assign(live, await r.json());
  renderHeader(); renderVitals(); renderTask(); showOnMap(); renderMindNow();
}
(function pulseTick() {
  setTimeout(() => pollPulse().catch(() => {}).finally(pulseTick), PULSE_MS);
})();
pollLive(); pollSlow();
openMap();
setInterval(pollLive, 1000);
setInterval(pollSlow, 5000);
