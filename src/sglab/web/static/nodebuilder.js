// Node builder (Nodes page): board + parts from config/hardware/ (GET /api/hardware), one GPIO field per
// pin of a part's description, checked by the server on every change (POST /api/hardware/check: the
// rules live in sglab/hardware.py only), then flashed from the browser over Web Serial with esptool-js.
//
// Flashing writes the firmware package's images at their offsets plus the node's config blob (nbe_cfg).
// The server hands out the config lines (POST /api/nodes/<ID>/config); the Wi-Fi networks are added
// here, so Wi-Fi passwords never leave this page. Blob format: sglab/hardware.py / main/nodecfg.h.

const $ = (sel, el = document) => el.querySelector(sel);
const h = (tag, attrs = {}, ...kids) => {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === false || v == null) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "value") e.value = v;
    else if (k === "checked") e.checked = !!v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) e.append(c.nodeType ? c : String(c));
  return e;
};

async function api(method, path, body) {
  const r = await fetch(path, {
    method, credentials: "same-origin",
    headers: body !== undefined ? { "Content-Type": "application/json" } : {},
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!r.ok) {
    let msg = r.statusText;
    try { const j = await r.json(); msg = j.detail || j.error || msg; } catch (e) { /* not JSON */ }
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return r.json();
}

// ------------------------------------------------------------------ config blob (sglab.hardware.encode_blob)
const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let i = 0; i < 256; i++) { let c = i; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; t[i] = c >>> 0; }
  return t;
})();
function crc32(bytes) {
  let c = 0xffffffff;
  for (const b of bytes) c = CRC_TABLE[(c ^ b) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}
const esc = (v) => String(v).replace(/\\/g, "\\\\").replace(/\n/g, "\\n").replace(/\r/g, "\\r");

export function encodeBlob(lines, size) {
  const body = new TextEncoder().encode(lines.map(([k, v]) => `${k}=${esc(v)}\n`).join(""));
  if (16 + body.length > size) throw new Error(`the config is ${body.length} bytes; the partition holds ${size - 16}`);
  const out = new Uint8Array(size).fill(0xff);
  const dv = new DataView(out.buffer);
  out.set([0x4e, 0x42, 0x45, 0x43]); // "NBEC"
  dv.setUint16(4, 1, true); dv.setUint16(6, 0, true);
  dv.setUint32(8, body.length, true); dv.setUint32(12, crc32(body), true);
  out.set(body, 16);
  return out;
}

export function wifiLines(nets) {
  const out = [];
  nets.filter((w) => w.ssid.trim()).slice(0, 3).forEach((w, i) => {
    const n = i + 1;
    out.push([`wifi.${n}.ssid`, w.ssid.trim()]);
    if (w.password) out.push([`wifi.${n}.pass`, w.password]);
    if (w.dns) out.push([`wifi.${n}.dns`, w.dns.trim()]);
    if (w.eap_user) out.push([`wifi.${n}.eap_user`, w.eap_user.trim()]);
  });
  return out;
}

// ------------------------------------------------------------------ the builder
const root = typeof document !== "undefined" ? document.getElementById("builder") : null;  // null: imported by a test
const S = {
  hw: null, board: "", wifi: true, parts: [], editing: null, site: "glasses", check: null, pkgVersion: "",
  nets: (typeof localStorage !== "undefined" && JSON.parse(localStorage.getItem("nbe.builder.nets") || "null")) || [{ ssid: "", eap_user: "" }, { ssid: "" }, { ssid: "" }],
};
let checkTimer = null, checkSeq = 0;

function pinOptions(board, pin, value) {
  const b = S.hw.boards[board], opts = [];
  if (pin.optional) opts.push(h("option", { value: -1, selected: value < 0 }, "not connected"));
  else if (value < 0) opts.push(h("option", { value: -1, selected: true }, "choose…"));
  for (let g = 0; g <= b.gpio_max; g++) {
    if (b.unusable[g] !== undefined) continue;
    const lab = b.labels[g] ? ` · ${b.labels[g]}` : "";
    const warn = b.caution[g] !== undefined ? " ⚠" : "";
    opts.push(h("option", { value: g, selected: g === value, title: b.caution[g] || "" }, `GPIO${g}${lab}${warn}`));
  }
  return opts;
}

function settingField(s, value, onchange) {
  const title = s.help || "";
  if (s.type === "bool") {
    return h("label", { class: "nb-set nb-bool", title },
      h("input", { type: "checkbox", checked: !!value, onchange: (e) => onchange(e.target.checked) }), s.label);
  }
  let input;
  if (s.type === "choice") {
    input = h("select", { onchange: (e) => onchange(e.target.value) },
      s.choices.map(([v, lab]) => h("option", { value: v, selected: String(v) === String(value) }, lab)));
  } else {
    input = h("input", { type: "number", value, min: s.min, max: s.max, step: s.step || 1,
                         onchange: (e) => onchange(e.target.value === "" ? s.default : Number(e.target.value)) });
  }
  return h("label", { class: "nb-set", title }, h("span", {}, s.label), input, s.unit ? h("span", { class: "note" }, s.unit) : null);
}

function sensorName(id) {
  if (id === "peripheral") return "Peripherals";
  return (S.hw.sensors.find((s) => s.id === id) || {}).name || id;
}

function pkg() {
  const prof = S.hw.boards[S.board]?.firmware;
  const list = S.hw.packages.filter((p) => p.profile === prof);
  return list.find((p) => p.version === S.pkgVersion) || list[0] || null;
}

function addMenu() {
  const p = pkg(), counts = {};
  for (const x of S.parts) counts[x.part] = (counts[x.part] || 0) + 1;
  const groups = {};
  for (const part of Object.values(S.hw.parts)) (groups[part.sensor] ||= []).push(part);
  const sel = h("select", { onchange: (e) => { if (e.target.value) addPart(e.target.value); } },
    h("option", { value: "" }, "+ Add a sensor or peripheral…"));
  const order = Object.keys(groups).sort((a, b) => (a === "peripheral") - (b === "peripheral") || sensorName(a).localeCompare(sensorName(b)));
  for (const sid of order) {
    sel.append(h("optgroup", { label: sensorName(sid) }, groups[sid].map((part) => {
      const noDriver = p && !(part.driver in p.drivers);
      const cap = Math.min(part.max_per_node, p?.drivers[part.driver]?.max ?? part.max_per_node);
      const full = (counts[part.id] || 0) >= cap;
      const why = noDriver ? " (no firmware driver yet)" : full ? ` (at most ${cap})` : "";
      return h("option", { value: part.id, disabled: noDriver || full }, part.name + why);
    })));
  }
  const described = new Set(Object.values(S.hw.parts).map((x) => x.sensor));
  const bare = S.hw.sensors.filter((s) => !described.has(s.id));
  if (bare.length) {
    sel.append(h("optgroup", { label: "No hardware description yet (config/hardware/parts/)" },
      bare.map((s) => h("option", { disabled: true }, s.name))));
  }
  return sel;
}

function addPart(id) {
  S.parts.push(structuredClone(S.hw.defaults[S.board][id]));
  render(); scheduleCheck();
}

function partCard(lp, i) {
  const part = S.hw.parts[lp.part];
  const head = h("div", { class: "nb-part-head" },
    h("b", {}, part.name), h("span", { class: "pill" }, sensorName(part.sensor)),
    h("span", { class: "nb-spacer" }),
    h("button", { type: "button", class: "link", onclick: () => { S.parts.splice(i, 1); render(); scheduleCheck(); } }, "remove"));
  const pins = h("div", { class: "nb-pins" }, part.pin.map((pin) =>
    h("label", { class: "nb-pin", "data-field": `${i}:pin.${pin.role}` },
      h("span", {}, pin.label + (pin.optional ? "" : " *")),
      h("select", { onchange: (e) => { lp.pins[pin.role] = Number(e.target.value); scheduleCheck(); } },
        pinOptions(S.board, pin, lp.pins[pin.role] ?? -1)))));
  const sets = part.setting.length ? h("details", { class: "nb-sets" }, h("summary", { class: "note" }, `Settings (${part.setting.length})`),
    h("div", { class: "nb-set-grid" }, part.setting.map((s) => {
      const f = settingField(s, lp.settings[s.key] ?? s.default, (v) => { lp.settings[s.key] = v; scheduleCheck(); });
      f.dataset.field = `${i}:set.${s.key}`;
      return f;
    }))) : null;
  let frame = null;
  const d = pkg()?.drivers[part.driver];
  if (d?.frame) frame = h("div", { class: "note" }, `Frames from this firmware: ${d.frame.w}×${d.frame.h} ${d.frame.fmt}, ${d.frame.sent}×${d.frame.sent} sent (fixed by the image).`);
  return h("div", { class: "card nb-part", "data-part": i }, head, part.help ? h("div", { class: "note" }, part.help) : null, pins, frame, sets);
}

function layout() {
  return { v: 1, board: S.board, wifi: S.wifi, parts: S.parts };
}

function scheduleCheck() {
  clearTimeout(checkTimer);
  checkTimer = setTimeout(runCheck, 200);
}

async function runCheck() {
  const seq = ++checkSeq;
  try {
    const r = await api("POST", "/api/hardware/check", { layout: layout(), package_version: pkg()?.version });
    if (seq !== checkSeq) return; // a newer change is on its way
    S.check = r;
  } catch (e) {
    S.check = { ok: false, errors: [{ msg: e.message }], warnings: [] };
  }
  renderChecks();
}

function renderChecks() {
  const r = S.check, box = $("#nb-checks", root);
  if (!box) return;
  box.replaceChildren();
  root.querySelectorAll(".nb-bad, .nb-warn").forEach((e) => e.classList.remove("nb-bad", "nb-warn"));
  if (!r) return;
  for (const [list, cls] of [[r.errors, "nb-bad"], [r.warnings, "nb-warn"]]) {
    for (const m of list) {
      box.append(h("li", { class: cls }, m.msg));
      if (m.part != null && m.field) root.querySelector(`[data-field="${m.part}:${m.field}"]`)?.classList.add(cls);
    }
  }
  if (r.ok && !r.warnings.length) box.append(h("li", { class: "nb-ok" }, "Wiring checks out."));
  const ok = r.ok && $("#nb-id", root).value.trim();
  $("#nb-save", root).disabled = !ok;
  const fl = $("#nb-flash", root);
  if (fl) fl.disabled = !(S.editing && r.ok && pkg());
}

function loadLayout(lay) {
  S.board = lay.board in S.hw.boards ? lay.board : Object.keys(S.hw.boards)[0];
  S.wifi = lay.wifi !== false;
  S.parts = structuredClone(lay.parts || []);
}

function startFrom(value) {
  if (!value) return;
  const [board, idx] = value.split("|");
  const p = S.hw.boards[board].preset[Number(idx)];
  S.board = board; S.wifi = p.wifi !== false;
  S.parts = p.parts.filter((id) => id in S.hw.parts).map((id) => structuredClone(S.hw.defaults[board][id]));
  if (p.site) S.site = p.site;
  render(); scheduleCheck();
}

function render() {
  const boards = Object.values(S.hw.boards);
  const node = S.editing;
  const top = h("div", { class: "nb-top" },
    h("label", { class: "nb-field" }, "Node ID",
      h("input", { id: "nb-id", type: "text", placeholder: "e.g. GLS04", value: node?.node_id || $("#nb-id", root)?.value || "",
                   disabled: !!node, pattern: "[A-Za-z0-9][A-Za-z0-9_\\-]{1,31}", oninput: renderChecks })),
    h("label", { class: "nb-field" }, "Name", h("input", { id: "nb-name", type: "text", value: node?.name || $("#nb-name", root)?.value || "", disabled: !!node })),
    h("label", { class: "nb-field" }, "Role / site",
      h("input", { id: "nb-site", type: "text", list: "sites", value: S.site, oninput: (e) => { S.site = e.target.value; } })),
    h("label", { class: "nb-field" }, "Notes", h("input", { id: "nb-notes", type: "text", value: node?.notes || $("#nb-notes", root)?.value || "", disabled: !!node })),
    h("label", { class: "nb-field" }, "Board",
      h("select", { onchange: (e) => { S.board = e.target.value; S.parts = S.parts.map((p) => ({ ...structuredClone(S.hw.defaults[S.board][p.part]), settings: p.settings })); render(); scheduleCheck(); } },
        boards.map((b) => h("option", { value: b.id, selected: b.id === S.board, title: b.help || "" }, b.name)))),
    h("label", { class: "nb-field" }, "Start from",
      h("select", { onchange: (e) => startFrom(e.target.value) }, h("option", { value: "" }, "…"),
        boards.map((b) => b.preset.map((p, i) => h("option", { value: `${b.id}|${i}` }, `${p.name} (${b.name})`))))),
  );
  const link = h("div", { class: "nb-link" },
    h("label", { class: "nb-bool" }, h("input", { type: "checkbox", checked: S.wifi, onchange: (e) => { S.wifi = e.target.checked; render(); scheduleCheck(); } }),
      "Wi-Fi + MQTT"),
    h("span", { class: "note" }, S.wifi
      ? "Streams to this server over Wi-Fi; the NBE USB gateway takes over while it talks to the board over USB-C."
      : "USB only: the board streams through the NBE USB gateway on the operator's computer (which holds its certificate)."));
  const parts = h("div", { class: "nb-parts" }, S.parts.map(partCard), addMenu());
  const pk = pkg(), prof = S.hw.boards[S.board]?.firmware;
  const pkgs = S.hw.packages.filter((p) => p.profile === prof);
  const pkgLine = h("div", { class: "note" }, pkgs.length
    ? h("span", {}, "Firmware ", h("select", { onchange: (e) => { S.pkgVersion = e.target.value; render(); scheduleCheck(); } },
        pkgs.map((p) => h("option", { value: p.version, selected: p === pk }, `${p.profile} ${p.version} (${p.commit}, ${(p.uploaded_at || "").slice(0, 10)})`))),
      ` · drivers: ${Object.keys(pk.drivers).join(", ")}`)
    : `No firmware package for ${prof} yet: upload one below (firmware/tools/package.py) to flash from here.`);
  const actions = h("div", { class: "row-inline" },
    h("button", { id: "nb-save", type: "button", class: "primary", disabled: true, onclick: save }, node ? "Save layout" : "Register node"),
    node ? h("button", { type: "button", class: "link", onclick: () => { S.editing = null; history.replaceState(null, "", "/admin/nodes#builder"); render(); scheduleCheck(); } }, "new node instead") : null,
    h("span", { id: "nb-msg", class: "note" }));
  const side = h("div", { class: "nb-side" },
    h("div", { class: "card" }, h("div", { class: "note" }, "Checks"), h("ul", { id: "nb-checks", class: "nb-checks" })),
    node ? flashPanel() : h("div", { class: "card note" }, "Register the node first; then flash it from here (Chrome or Edge, USB-C)."));
  root.replaceChildren(h("div", { class: "nb-grid" },
    h("div", { class: "nb-main" }, node ? h("div", { class: "nb-editing" }, `Editing ${node.node_id}`, node.name && node.name !== node.node_id ? ` – ${node.name}` : "") : null,
      top, link, parts, pkgLine, actions), side));
  renderChecks();
}

async function save() {
  const msg = $("#nb-msg", root);
  msg.textContent = "saving…";
  try {
    if (S.editing) {
      S.editing = await api("PUT", `/api/nodes/${S.editing.node_id}/layout`, { layout: layout(), site: S.site.trim() });
      msg.textContent = "Saved. Write the config to the board for it to take effect.";
    } else {
      const n = await api("POST", "/api/nodes", {
        node_id: $("#nb-id", root).value.trim(), name: $("#nb-name", root).value.trim(),
        site: S.site.trim(), notes: $("#nb-notes", root).value.trim(), layout: layout(),
      });
      location.href = `/admin/nodes?edit=${encodeURIComponent(n.node_id)}#builder`;  // the table shows it, the panel can flash it
      return;
    }
    render();
  } catch (e) { msg.textContent = e.message; }
}

// ------------------------------------------------------------------ flashing
function flashPanel() {
  const serial = "serial" in navigator;
  const nets = S.wifi ? h("div", { class: "nb-nets" }, h("div", { class: "note" }, "Wi-Fi networks, tried in order (kept in this browser only; passwords are never saved or sent to the server)"),
    S.nets.map((w, i) => h("div", { class: "nb-net" },
      h("input", { type: "text", placeholder: `SSID ${i + 1}${i ? " (fallback)" : ""}`, value: w.ssid, oninput: (e) => { w.ssid = e.target.value; } }),
      h("input", { type: "password", placeholder: "password (empty = open)", autocomplete: "off", oninput: (e) => { w.password = e.target.value; } }),
      i === 0 ? h("input", { type: "text", placeholder: "PEAP username (UCSD-PROTECTED)", value: w.eap_user || "", oninput: (e) => { w.eap_user = e.target.value; } }) : null,
      h("input", { type: "text", placeholder: "DNS (optional)", value: w.dns || "", class: "nb-dns", oninput: (e) => { w.dns = e.target.value; } }))))
    : null;
  return h("div", { class: "card nb-flash" },
    h("div", {}, h("b", {}, "Flash over USB"), " ", h("span", { class: "note" }, serial ? "Chrome / Edge, board on USB-C" : "needs Chrome or Edge (Web Serial)")),
    nets,
    h("label", { class: "nb-bool note" }, h("input", { id: "nb-erase", type: "checkbox" }), "Erase the whole flash first (clears Wi-Fi calibration and anything old)"),
    h("div", { class: "row-inline" },
      h("button", { id: "nb-flash", type: "button", class: "primary", disabled: true, onclick: () => flash(false) }, "Flash firmware + config"),
      h("button", { type: "button", disabled: !serial, onclick: () => flash(true) }, "Write config only"),
      h("button", { type: "button", class: "link", onclick: downloadConfig }, "download config .bin")),
    h("div", { class: "note" }, "First time on this board (or flashed the old way): use Flash firmware + config — it writes the new partition table. Hold BOOT while plugging in if the board isn't found."),
    h("div", { class: "nb-bar" }, h("span", { id: "nb-bar" })),
    h("pre", { id: "nb-log", class: "nb-log" }));
}

function log(s) {
  const el = $("#nb-log", root);
  el.textContent = (el.textContent + String(s).trimEnd() + "\n").split("\n").slice(-200).join("\n");
  el.scrollTop = el.scrollHeight;
}

async function configBlob() {
  localStorage.setItem("nbe.builder.nets", JSON.stringify(S.nets.map((w) => ({ ssid: w.ssid, eap_user: w.eap_user || "", dns: w.dns || "" }))));
  const c = await api("POST", `/api/nodes/${S.editing.node_id}/config`, { package_version: pkg()?.version });
  const lines = [...c.lines, ...(S.wifi ? wifiLines(S.nets) : [])];
  if (S.wifi && !lines.some(([k]) => k === "wifi.1.ssid")) throw new Error("Wi-Fi is on: enter at least one network");
  return { cfg: c, blob: encodeBlob(lines, c.size) };
}

async function downloadConfig() {
  try {
    const { cfg, blob } = await configBlob();
    const a = h("a", { href: URL.createObjectURL(new Blob([blob])), download: `nbe_cfg-${cfg.node_id}.bin` });
    document.body.append(a); a.click(); a.remove();
    log(`config for ${cfg.node_id}: esptool write-flash 0x${(cfg.package?.config_partition.offset ?? 0x11000).toString(16)} nbe_cfg-${cfg.node_id}.bin`);
  } catch (e) { log("error: " + e.message); }
}

async function sha256hex(bytes) {
  const d = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(d)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function flash(configOnly) {
  $("#nb-log", root).textContent = "";
  const bar = $("#nb-bar", root);
  bar.style.width = "0";
  let transport;
  try {
    const p = pkg();
    if (!p) throw new Error("no firmware package for this board");
    const { cfg, blob } = await configBlob();
    const files = [];
    if (!configOnly) {
      for (const f of p.files) {
        log(`downloading ${f.name} (${f.size} bytes)`);
        const r = await fetch(`/api/firmware/packages/${p.profile}/${p.version}/${f.name}`, { credentials: "same-origin" });
        if (!r.ok) throw new Error(`${f.name}: ${r.statusText}`);
        const data = new Uint8Array(await r.arrayBuffer());
        if (data.length !== f.size || (await sha256hex(data)) !== f.sha256) throw new Error(`${f.name} failed its checksum`);
        files.push({ data, address: f.offset });
      }
    }
    files.push({ data: blob, address: p.config_partition.offset });
    const { ESPLoader, Transport } = await import("/static/vendor/esptool-js-0.7.1.mjs");
    const port = await navigator.serial.requestPort();
    transport = new Transport(port, false);
    const loader = new ESPLoader({ transport, baudrate: 460800, terminal: { clean() {}, writeLine: log, write: log } });
    log("connecting…");
    await loader.main();
    const chip = loader.chip.CHIP_NAME.replace(/-/g, "").toLowerCase();
    if (chip !== cfg.chip) throw new Error(`this board is an ${loader.chip.CHIP_NAME}, the node is set up as ${cfg.chip}`);
    await loader.writeFlash({
      fileArray: files, flashMode: configOnly ? "keep" : p.flash.mode, flashFreq: configOnly ? "keep" : p.flash.freq,
      flashSize: configOnly ? "keep" : p.flash.size, eraseAll: !configOnly && $("#nb-erase", root).checked, compress: true,
      reportProgress: (i, written, total) => { bar.style.width = `${Math.round(((i + written / total) / files.length) * 100)}%`; },
    });
    bar.style.width = "100%";
    log(`done: ${configOnly ? "config" : `${p.profile} ${p.version} + config`} (layout ${cfg.layout_crc}). Resetting the board.`);
    await loader.after("hard_reset");
    log(S.wifi ? "It joins Wi-Fi and shows up online in the table within a minute." : "Plug it into the operator's computer and start the USB gateway.");
  } catch (e) {
    log("error: " + (e.message || e));
  } finally {
    if (transport) await transport.disconnect().catch(() => {});
  }
}

// ------------------------------------------------------------------ start
(async function init() {
  if (!root) return;
  try {
    S.hw = await api("GET", "/api/hardware");
  } catch (e) {
    root.textContent = "Node builder unavailable: " + e.message;
    return;
  }
  // the board with the most presets first (the camera glasses' XIAO Sense today)
  S.board = Object.values(S.hw.boards).sort((a, b) => b.preset.length - a.preset.length)[0].id;
  const edit = new URLSearchParams(location.search).get("edit");
  if (edit) {
    const { nodes } = await api("GET", "/api/nodes");
    S.editing = nodes.find((n) => n.node_id === edit.toUpperCase()) || null;
    if (S.editing) S.site = S.editing.site || S.site;
    if (S.editing?.layout) loadLayout(S.editing.layout);
    else if (S.editing) S.parts = [];
  }
  if (!S.editing && !S.parts.length) {
    const b = S.hw.boards[S.board];
    if (b.preset.length) { startFrom(`${S.board}|0`); return; }
  }
  render();
  scheduleCheck();
})();
