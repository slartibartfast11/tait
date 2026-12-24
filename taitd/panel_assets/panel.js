"use strict";
// Relative URLs preserve the reverse proxy path prefix.
const el = id => document.getElementById(id);
const radios = new Map(), tabs = new Map(), pending = new Set();
let channelMap = [];
function mapped(radio, number, zone) {
    return channelMap.find(e => e.radio === radio && e.local === number && e.zone === zone)
        || channelMap.find(e => e.radio === radio && e.local === number && e.zone == null);
}
async function refreshChannelMap() {
    try {
        const response = await fetch("./channel-map", {cache:"no-store"});
        if (response.ok) {
            const entries = await response.json();
            if (Array.isArray(entries)) channelMap = entries;
        }
    } catch (_) { /* Existing labels remain available during reconnect. */ }
}
refreshChannelMap();
setInterval(refreshChannelMap, 10000);
const modes = {selected:"Selected", captured:"Captured", scanning:"Scanning",
               temporary:"Temporary", invalid:"Invalid"};
const clock = new Intl.DateTimeFormat("en-GB", {timeZone:"Australia/Perth", hour12:false,
                                               hour:"2-digit", minute:"2-digit", second:"2-digit"});
const day = new Intl.DateTimeFormat("en-AU", {timeZone:"Australia/Perth", dateStyle:"medium"});
const showTime = () => { el("clocktime").textContent = clock.format(new Date()); };
showTime();
setInterval(showTime, 1000);
let active, online = false, feed, watchdog, previousLog, lastNumber, noticeTimer;
const connected = r => online && r.connected;
const replay = r => online && r.source === "replay";
const scan = r => r.channel?.mode === "scanning";
const configured = r => r.capabilities.position === "enabled" ? "AVL" :
    r.capabilities.receiver_activity === "enabled" && r.capabilities.channel_reporting !== "enabled"
        ? "Carrier only" : "Waiting";

function status(r) {
    if (!online) return "Reconnecting";
    if (replay(r)) return "Replay";
    if (!r.connected) return r.phase === "connecting" ? "Connecting" : "Offline";
    if (r.busy) return r.channel?.channel == null ? "RX busy" : "RX · Ch " + r.channel.channel;
    if (r.channel?.channel != null) return "Ch " + r.channel.channel;
    return modes[r.channel?.mode] || (r.busy === false ? "RX idle" : configured(r));
}

function drawTabs() {
    let count = 0;
    for (const [key, r] of radios) {
        let tab = tabs.get(key);
        if (!tab) {
            tab = el("station").content.firstElementChild.cloneNode(true);
            tab.querySelector("strong").textContent = r.name;
            tab.querySelector("small").textContent = key.replace(/^radio(\d+)$/, "R$1");
            tab.querySelector(".subline span").textContent = r.model;
            tab.addEventListener("click", () => choose(key));
            tabs.set(key, tab);
            el("radios").append(tab);
        }
        if (connected(r)) count++;
        tab.querySelector("b").textContent = status(r);
        tab.classList.toggle("live", connected(r));
        tab.classList.toggle("receiving", connected(r) && r.busy === true);
        tab.setAttribute("aria-pressed", String(active === key));
    }
    el("count").textContent = online ? count + " / " + radios.size + " connected" : "Reconnecting";
    el("connection").classList.toggle("live", count > 0);
}

// The digits show the channel or group from the latest radio report.
const segments = [
    "M6 1H42L37 6H11Z", "M43 2L38 7V34L43 39Z", "M43 41L38 46V73L43 78Z",
    "M6 79H42L37 74H11Z", "M5 41L10 46V73L5 78Z", "M5 2L10 7V34L5 39Z",
    "M6 40L11 37H37L42 40L37 43H11Z"
];
const masks = [63,6,91,79,102,109,125,7,127,111];
function figures(number, unit, model) {
    const numericHead = model === "TM8100";
    const text = number == null ? "--" : numericHead ? String(number).padStart(2, "0") :
        String(number).padStart(unit === "GROUP" ? 2 : 3, "0");
    el("unit").textContent = unit;
    el("digits").setAttribute("aria-label", number == null ? "No number reported" : unit + " " + number);
    const key = model + "/" + text;
    if (key === lastNumber) return;
    lastNumber = key;
    el("digits").replaceChildren();
    if (model === "TM8200" || model === "SRM9000") {
        el("digits").textContent = text;
        return;
    }
    for (const digit of text) {
        const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        svg.setAttribute("viewBox", "3 0 42 80");
        const mask = digit === "-" ? 64 : masks[Number(digit)];
        segments.forEach((points, i) => {
            const path = document.createElementNS(svg.namespaceURI, "path");
            path.setAttribute("d", points);
            if (!(mask & (1 << i))) path.classList.add("ghost");
            svg.append(path);
        });
        el("digits").append(svg);
    }
}

let previousReports;
function reportRows(r) {
    el("avl").hidden = !r.mdc1200 && r.capabilities.position !== "enabled";
    if (el("avl").hidden || previousReports === r.reports) return;
    previousReports = r.reports;
    el("reports").replaceChildren();
    el("noReports").hidden = r.reports.length > 0;
    el("reportCount").textContent = r.reports.length ? "Latest " + r.reports.length : "";
    for (const item of r.reports.slice().reverse()) {
        const data = item.position || item.ani;
        const row = el("reports").insertRow();
        const when = new Date(item.timestamp);
        const stamp = row.insertCell();
        stamp.textContent = clock.format(when);
        stamp.title = day.format(when) + " AWST";
        // The event snapshot preserves the channel at reception.
        const channel = item.channel;
        const channelCell = row.insertCell();
        const identified = channel?.channel != null &&
            ["selected", "captured", "temporary"].includes(channel.mode);
        channelCell.textContent = identified ? activityChannel({
            number:channel.channel, zone:channel.zone}) : "—";
        channelCell.title = identified ? "Channel reported when this event was received" :
            "No individual channel identified when this event was received";
        const label = document.createElement("span");
        const full = item.event === "position.report";
        label.className = "badge " + (full ? "captured" : item.ani ? "scanning" : "selected");
        const mdc = data.protocol === "MDC1200";
        label.textContent = mdc ? "MDC1200" : full ? "GPS" : item.ani ? "ANI" : "Partial";
        row.insertCell().append(label);
        const status = mdc ? "Op " + data.op + " / Arg " + data.arg : data.status;
        for (const value of [data.unit_id, status, data.time_utc]) {
            row.insertCell().textContent = value ?? "—";
        }
        const locationCell = row.insertCell();
        if (full && Number.isFinite(data.latitude) && Number.isFinite(data.longitude)) {
            const link = document.createElement("a");
            const lat = data.latitude.toFixed(5), lon = data.longitude.toFixed(5);
            link.textContent = lat + ", " + lon;
            link.href = "https://www.openstreetmap.org/?mlat=" + lat + "&mlon=" + lon + "#map=15/" + lat + "/" + lon;
            link.target = "_blank";
            link.rel = "noopener noreferrer";
            link.title = "Open coordinates in OpenStreetMap";
            locationCell.append(link);
        } else locationCell.textContent = "—";
        row.insertCell().textContent = data.speed_kmh?.toFixed(1) ?? "—";
    }
}

function historyRows(r, enabled) {
    const filter = el("filter").value;
    const entries = r.history.slice().reverse().filter(e => !filter || e.channel?.mode === filter);
    const key = [active, online, enabled, filter, entries.length, entries[0]?.id].join("/");
    if (key === previousLog) return;
    previousLog = key;
    el("events").replaceChildren();
    el("empty").hidden = entries.length > 0;
    el("empty").textContent = !online ? "Waiting for connection" : filter ? "No matching channel changes" :
        "No recent channel reports for " + r.name;
    for (const item of entries) {
        const c = item.channel;
        const row = el("events").insertRow();
        const when = new Date(item.timestamp);
        const stamp = row.insertCell();
        stamp.textContent = clock.format(when);
        stamp.title = day.format(when) + " AWST";
        const label = document.createElement("span");
        label.className = "badge " + c.mode;
        const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
        const use = document.createElementNS(icon.namespaceURI, "use");
        use.setAttribute("href", "#" + ({scanning:"scan", captured:"wave", selected:"target"}[c.mode] || "clock"));
        icon.append(use);
        label.append(icon, modes[c.mode] || "Unknown");
        row.insertCell().append(label);
        for (const value of [c.channel, c.zone, c.group]) {
            const cell = row.insertCell();
            cell.textContent = value ?? "—";
            if (value == null) cell.className = "missing";
        }
        const action = row.insertCell();
        if (enabled && c.channel != null) {
            const button = document.createElement("button");
            button.className = "load";
            button.title = "Load channel " + c.channel + " into the selector";
            button.setAttribute("aria-label", button.title);
            button.innerHTML = '<svg><use href="#pick"/></svg>';
            button.addEventListener("click", () => {
                el("number").value = c.channel;
                el("area").value = c.zone ?? "";
                el("number").focus();
                draw();
            });
            action.append(button);
        }
    }
}

let diagnostic = null, diagnosticsPending = false;
async function refreshDiagnostics() {
    const r = radios.get(active);
    if (!r || r.model !== "SRM9000" || !connected(r) || diagnosticsPending || pending.has(active)) return;
    const key = active, session = r.session, generation = activityGeneration;
    diagnosticsPending = true;
    try {
        const response = await fetch("./diagnostics/" + encodeURIComponent(key),
            {signal:AbortSignal.timeout(5000), redirect:"error"});
        if (!response.ok) throw Error("Diagnostics unavailable");
        const data = await response.json();
        if (active !== key || generation !== activityGeneration || !online ||
            radios.get(key)?.session !== session || data.session !== session || data.radio !== key) return;
        diagnostic = data;
        draw();
    } catch {
        if (active === key && generation === activityGeneration) {
            diagnostic = null;
            draw();
        }
    } finally { diagnosticsPending = false; }
}
setInterval(refreshDiagnostics, 5000);
function simocoDetails(r, available) {
    const sim = r.model === "SRM9000";
    for (const id of ["rssiHistory","utilRssiHead","utilSamplesHead","utilRssiNote"])
        el(id).hidden = false;
    el("tune").hidden = sim;
    el("simocoControls").hidden = !sim;
    el("simocoKeypad").hidden = !sim;
    el("maker").textContent = sim ? "SIMOCO" : "TAIT";
    if (!sim) return;
    const live = connected(r);
    const d = diagnostic?.radio === r.radio && diagnostic?.session === r.session &&
        Number(diagnostic.id.split(":")[1]) >= Number(r.event_id?.split(":")[1] ?? 0) ? diagnostic : r;
    const value = live ? d.volume : null;
    const enabled = available && r.volume_control && Number.isInteger(value);
    el("volValue").textContent = value ?? "—";
    el("volDown").disabled = !enabled || value <= 0;
    el("volUp").disabled = !enabled || value >= 31;
    el("simFirmware").textContent = live ? d.firmware ?? "—" : "—";
    el("simRssi").textContent = live && Number.isFinite(d.rssi_dbm) ? d.rssi_dbm + " dBm" : "—";
    el("simReported").textContent = live ? d.reported_channel ?? "—" : "—";
    el("simMean").textContent = live && r.busy && Number.isFinite(d.rx_rssi?.average_dbm) ?
        d.rx_rssi.average_dbm.toFixed(1) + " dBm (" + d.rx_rssi.samples + ")" : "—";
    el("simFresh").textContent = !live ? "Offline" : d === diagnostic ? "Polled status · 5 s" : "Last event telemetry";
    const labels = {carrier:"Carrier",ctcss_open:"CTCSS",selcall_open:"Selcall mute open",
        valid_signal:"Valid signal",scan_vote_multiax:"Group active",stopped:"Stopped",
        dual_watch:"Dual watch",transmitting:"TX",talkaround:"Talkaround",low_power:"Low power"};
    el("simFlags").replaceChildren();
    for (const [key,label] of Object.entries(labels)) {
        const span = document.createElement("span");
        const value = live ? d.flags?.[key] : null;
        span.className = value === true ? "on" : "";
        span.textContent = label + (value == null ? " ?" : value ? " ON" : " OFF");
        el("simFlags").append(span);
    }
    if (live && r.volume_control) el("access").textContent = "Volume control · Channel monitoring only";
}
function draw() {
    drawTabs();
    const r = radios.get(active);
    if (!r) return;
    const available = connected(r) && !pending.has(active);
    const control = available && r.control;
    const c = (connected(r) || replay(r)) ? r.channel : null;
    const receiver = r.capabilities.receiver_activity === "enabled" || r.busy != null;
    el("model").textContent = r.model;
    el("faceplate").dataset.model = r.model;
    // Only live reports drive the indicator lamps.
    const live = connected(r) && !replay(r);
    const scanLit = live && (c?.mode === "scanning" || c?.mode === "captured");
    const rxLit = live && r.busy === true;
    for (const [id, lit, label] of [["scanLamp", scanLit, "Scan"], ["rxLamp", rxLit, "RX"]]) {
        el(id).classList.toggle("lit", lit);
        el(id).setAttribute("aria-label", label + (lit ? " active" : " not indicated"));
    }
    el("name").textContent = r.name;
    el("display").classList.toggle("offline", !connected(r));
    el("receiver").textContent = replay(r) ? "REPLAY" : !connected(r) ? "NO LINK" :
        !receiver ? "DATA" : r.busy == null ? "RX —" : r.busy ? "RX BUSY" : "RX IDLE";
    el("receiver").classList.toggle("busy", connected(r) && r.busy === true);
    const unit = r.model === "SRM9000" ? "dBm" : "dB";
    const level = live && Number.isFinite(r.rssi_dbm) ? r.rssi_dbm : null;
    const meter = el("signalLevel");
    meter.hidden = level == null;
    if (level != null) {
        meter.value = level;
        meter.title = level.toFixed(1) + " " + unit;
        el("receiver").textContent += " · " + meter.title;
        if (Number.isFinite(r.idle_rssi_db))
            meter.title += " · Idle median " + r.idle_rssi_db.toFixed(1) + " dB";
    }
    el("mode").textContent = !connected(r) && !replay(r) ? status(r) : modes[c?.mode] || configured(r);
    const entry = c?.mode !== "scanning" ? mapped(active, c?.channel, c?.zone) : null;
    el("zone").textContent = (c?.zone != null ? "ZONE " + String(c.zone).padStart(2, "0") : "") +
        (entry ? " · " + entry.official + " " + entry.brief : "");
    el("zone").title = entry?.name || "";
    figures(c?.mode === "scanning" ? c.group : c?.channel, !c ? "" : scan(r) ? "GROUP" : "CH", r.model);
    el("channel").disabled = !(available && r.query);
    el("holdChannel").disabled = !(control && c?.mode === "captured" && c.channel != null);
    const scanTargets = r.scan_targets || [];
    const multipleScans = scanTargets.length > 1;
    const chosenScan = scanTargets[0] || r.scan;
    if (!control) el("scanChooser").close();
    el("resume").setAttribute("aria-haspopup", multipleScans ? "dialog" : "false");
    const scanLabel = !chosenScan ? "" : chosenScan.name || (r.model === "TM8100" ? "Selector " + chosenScan.selector :
        "Zone " + chosenScan.zone + " / Group " + chosenScan.group);
    const scanning = !multipleScans && c?.mode === "scanning" && (r.model === "TM8100" ||
        (c.zone === chosenScan?.zone && c.group === chosenScan?.group));
    el("resume").disabled = !control || !chosenScan || scanning;
    el("resume").title = !r.control ? "Control unavailable" : !chosenScan ? "Configure a scan target" :
        multipleScans ? "Choose a scan list" : scanning ? "Already scanning" : "Resume scan · " + scanLabel;
    el("number").disabled = !control;
    el("zoneField").hidden = r.model !== "TM8200";
    el("area").disabled = !control || el("zoneField").hidden;
    el("select").disabled = !control || !el("number").validity.valid || !el("area").validity.valid;
    el("access").textContent = !online ? "Connection lost · controls locked" :
        replay(r) ? "Replay · read only" : !r.connected ? "Waiting for " + r.name :
        !r.control ? "Monitor only · Controls disabled" : multipleScans ? "Scan lists available" : chosenScan ?
        (scanning ? "Already scanning · " : "Scan target · ") + scanLabel :
        "Scan unavailable · Set scan_target in radios.toml";
    simocoDetails(r, available);
    reportRows(r);
    historyRows(r, control);
}

function message(text, error = false) {
    clearTimeout(noticeTimer);
    el("notice").textContent = text;
    el("notice").classList.toggle("error", error);
}
function activityChannel(c) {
    if (!c) return "Unidentified";
    const local = (c.zone == null ? "" : "Z" + c.zone + "/") + String(c.number);
    const entry = mapped(active, c.number, c.zone);
    return (entry ? local + " · " + entry.official + " " + entry.brief : local) + (c.inferred ? " ≈" : "");
}
function clearActivity(message) {
    el("activityChart").replaceChildren();
    el("activityRows").replaceChildren();
    el("rssiRows").replaceChildren();
    el("rssiEmpty").hidden = false;
    el("activityStatus").textContent = message;
    el("activityStats").textContent = "";
    el("activityEmpty").hidden = false;
}
function renderActivity(data) {
    const chart = el("activityChart"), rows = el("activityRows");
    chart.replaceChildren();
    rows.replaceChildren();
    const range = data.end - data.start;
    const x = stamp => 24 + 952 * (stamp - data.start) / range;
    function node(tag, attrs, text, parent = chart) {
        const n = document.createElementNS(chart.namespaceURI, tag);
        for (const [key, value] of Object.entries(attrs)) n.setAttribute(key, value);
        if (text != null) n.textContent = text;
        parent.append(n);
        return n;
    }
    for (let i = 0; i <= 4; i++) {
        const stamp = data.start + range * i / 4;
        node("line", {x1:x(stamp), x2:x(stamp), y1:18, y2:79, class:"activityGrid"});
        node("text", {x:x(stamp), y:101, "text-anchor":i === 0 ? "start" : i === 4 ? "end" : "middle"},
             clock.format(new Date(stamp * 1000)));
    }
    const bursts = data.intervals.filter(e => e.state === "busy");
    for (const e of data.intervals) {
        const left = x(e.start), width = x(e.end) - left;
        const label = e.channel ? activityChannel(e.channel) : "?";
        const rect = node("rect", {x:left, y:e.state === "busy" ? 32 : 57, width,
            height:e.state === "busy" ? 45 : 20, class:"activity" + e.state[0].toUpperCase() + e.state.slice(1)});
        node("title", {}, clock.format(new Date(e.start * 1000)) + "–" +
             clock.format(new Date(e.end * 1000)) + " AWST · " + e.state +
             (e.state === "busy" ? " · " + label : "") + " · " + (e.end-e.start).toFixed(2) + " s", rect);
        if (e.state === "busy" && width >= label.length * 8 + 5) {
            node("text", {x:left+width/2, y:25, "text-anchor":"middle", class:"activityTag"}, label);
        } else if (e.state === "busy" && e.channel && width >= String(e.channel.number).length * 7 + 4) {
            node("text", {x:left+width/2, y:25, "text-anchor":"middle", class:"activityTag activityTagCompact"},
                String(e.channel.number) + (e.channel.inferred ? "≈" : ""));
        }
    }
    for (const e of bursts.slice(-12).reverse()) {
        const row = rows.insertRow();
        for (const value of [clock.format(new Date(e.start*1000)), clock.format(new Date(e.end*1000)),
            activityChannel(e.channel), (e.end-e.start).toFixed(2) + " s"]) row.insertCell().textContent = value;
    }
    const rssis = data.receptions || [];
    el("rssiRows").replaceChildren();
    el("rssiEmpty").hidden = rssis.length > 0;
    for (const r of rssis.slice(0,12)) {
        const row = el("rssiRows").insertRow();
        for (const value of [clock.format(new Date(r.start*1000)),
            activityChannel(r.channel == null ? null : {number:r.channel,zone:r.zone,inferred:r.inferred}),
            r.initial_dbm.toFixed(1),r.average_dbm.toFixed(1),r.min_dbm.toFixed(1),r.peak_dbm.toFixed(1),r.samples,
            r.complete ? "Complete" : "Partial"]) row.insertCell().textContent = value;
    }
    el("activityEmpty").hidden = bursts.length > 0;
    el("captureNote").hidden = radios.get(active)?.model !== "TM8100" || !bursts.some(e => !e.channel);
    el("activityStatus").textContent = data.known_seconds > 0 ? "Observed receiver state" : "No known receiver state";
    el("activityStats").textContent = data.known_seconds > 0
        ? (100 * data.busy_seconds/data.known_seconds).toFixed(1) + "% busy · " +
          Math.round(100 * data.known_seconds/range) + "% coverage" : "Coverage unknown";
}
let activityPending = false, activityGeneration = 0;
async function refreshActivity() {
    if (activityPending || !active || !el("receiverHistory").open || !online) return;
    activityPending = true;
    const key = active, minutes = el("activityWindow").value, generation = activityGeneration;
    try {
        const response = await fetch("./activity/" + encodeURIComponent(key) + "?minutes=" + minutes,
                                     {signal:AbortSignal.timeout(5000), redirect:"error"});
        if (!response.ok) throw Error("Activity unavailable");
        const data = await response.json();
        if (generation === activityGeneration && active === key && online) renderActivity(data);
    } catch {
        if (generation === activityGeneration && active === key) clearActivity("Activity unavailable");
    } finally { activityPending = false; }
}
el("activityWindow").onchange = () => { activityGeneration++; clearActivity("Loading"); refreshActivity(); };
el("receiverHistory").ontoggle = refreshActivity;
setInterval(refreshActivity, 1000);

const utilDate = new Intl.DateTimeFormat("en-AU", {timeZone:"Australia/Perth", dateStyle:"short", timeStyle:"medium", hour12:false});
const rxDate = stamp => stamp == null ? "—" : utilDate.format(new Date(stamp*1000));
function duration(seconds) {
    return seconds >= 3600 ? (seconds/3600).toFixed(2)+" h" :
        seconds >= 60 ? (seconds/60).toFixed(1)+" min" : seconds.toFixed(2)+" s";
}
function clearUtil(message) {
    el("utilRows").replaceChildren();
    el("utilStatus").textContent = message;
    el("utilCoverage").textContent = "";
    el("lastRx").textContent = "";
}
let utilPending = false;
async function refreshUtil() {
    if (utilPending || !active || !online || !el("utilisation").open) return;
    utilPending = true;
    const key = active, days = el("utilDays").value, generation = activityGeneration;
    try {
        const response = await fetch("./utilisation/"+encodeURIComponent(key)+"?days="+days,
                                      {signal:AbortSignal.timeout(10000),redirect:"error"});
        if (!response.ok) throw Error("Utilisation unavailable");
        const data = await response.json();
        if (active !== key || generation !== activityGeneration || days !== el("utilDays").value || !online) return;
        const rows = el("utilRows");
        rows.replaceChildren();
        const last = data.channels.reduce((a,b) => (b.last_rx||0) > (a?.last_rx||0) ? b : a, null);
        const label = r => activityChannel(r.channel == null ? null : {number:r.channel,zone:r.zone});
        el("lastRx").textContent = last ? "Last RX: "+label(last)+" · "+rxDate(last.last_rx) : "Last RX: no observations yet";
        el("utilStatus").textContent = data.start == null ? "No recorded history" : "From "+rxDate(data.start);
        el("utilCoverage").textContent = duration(data.known_seconds)+" observed · "+duration(data.busy_seconds)+" RX";
        for (const r of data.channels) {
            const row = rows.insertRow();
            for (const value of [label(r),rxDate(r.last_rx),r.segments,duration(r.seconds),
                data.known_seconds ? (100*r.seconds/data.known_seconds).toFixed(2)+"%" : "—",
                data.busy_seconds ? (100*r.seconds/data.busy_seconds).toFixed(1)+"%" : "—"])
                row.insertCell().textContent = value;
            const unit = radios.get(key)?.model === "SRM9000" ? "dBm" : "dB";
            row.insertCell().textContent = Number.isFinite(r.average_rssi_dbm) ?
                r.average_rssi_dbm.toFixed(1) + " " + unit : "—";
            row.insertCell().textContent = r.rssi_samples || "—";
        }
    } catch {
        if (key === active && generation === activityGeneration) clearUtil("Utilisation unavailable");
    } finally { utilPending = false; }
}
el("utilDays").onchange = () => { clearUtil("Loading"); refreshUtil(); };
el("utilisation").ontoggle = refreshUtil;
setInterval(refreshUtil, 10000);

function choose(id) {
    el("scanChooser").close();
    active = id;
    diagnostic = null;
    activityGeneration++;
    clearActivity("Loading");
    clearUtil("Loading");
    refreshActivity();
    refreshUtil();
    window.history.replaceState(null, "", "#" + id);
    el("tune").reset();
    el("filter").value = "";
    message(pending.has(id) ? "Waiting for radio…" : "");
    draw();
    refreshDiagnostics();
}
async function send(action, args = {}) {
    const key = active, r = radios.get(key);
    if (!connected(r) || pending.has(key)) return;
    pending.add(key);
    message("Waiting for radio…");
    draw();
    try {
        const response = await fetch("./command/" + key + "/" + action, {
            method: "POST", headers: {"Content-Type":"application/json", "X-Tait-Radio":key},
            body: JSON.stringify({session:r.session, args, capture:action === "hold" ? r.channel : undefined}),
            signal: AbortSignal.timeout(30000), redirect:"error"
        });
        const data = await response.json();
        if (key !== active) return;
        if (!response.ok) {
            message(typeof data.detail === "string" ? data.detail : "Command failed. Check current channel.", true);
            return;
        }
        if (action === "volume") {
            diagnostic = null;
            message(data.verified ? "Volume " + data.volume + " · verified" : "Volume not verified", !data.verified);
            noticeTimer = setTimeout(() => message(""), 7000);
            return;
        }
        if (action === "select") el("tune").reset();
        const c = data.channel;
        const text = c?.mode === "scanning" ? (c.group == null ? "Scanning" : "Scanning group " + c.group) :
            c?.channel != null ? modes[c.mode] + " channel " + c.channel : "Channel unknown";
        message(text + (c?.zone != null ? " · Zone " + c.zone : ""));
        noticeTimer = setTimeout(() => message(""), 7000);
    } catch {
        if (key === active) message(action === "volume" ? "Reply lost. Check volume before retrying." : "Reply lost. Check the channel before retrying.", true);
    } finally {
        pending.delete(key);
        draw();
        if (action === "volume") refreshDiagnostics();
    }
}
function volumeStep(delta) {
    const button = el(delta < 0 ? "volDown" : "volUp");
    if (button.disabled) return;
    const level = Number(el("volValue").textContent);
    if (Number.isInteger(level) && level + delta >= 0 && level + delta <= 31)
        send("volume", {volume:level + delta});
}
el("volDown").onclick = () => volumeStep(-1);
el("volUp").onclick = () => volumeStep(1);
el("channel").onclick = () => send("channel");
el("holdChannel").onclick = () => send("hold");
el("resume").onclick = () => {
    const r = radios.get(active);
    const targets = r.scan_targets || [];
    if (targets.length < 2) {
        send("resume", targets.length ? {target: targets[0].name} : {});
        return;
    }
    const dialog = el("scanChooser");
    const choices = el("scanChoices");
    choices.replaceChildren();
    for (const target of targets) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = target.name;
        button.onclick = () => {
            dialog.close();
            send("resume", {target: target.name});
        };
        choices.append(button);
    }
    dialog.showModal();
    const anchor = el("resume").getBoundingClientRect();
    const {width, height} = dialog.getBoundingClientRect();
    dialog.style.left = Math.max(8, Math.min(anchor.right - width, innerWidth - width - 8)) + "px";
    const below = anchor.bottom + 8;
    dialog.style.top = (below + height <= innerHeight - 8
        ? below : Math.max(8, anchor.top - height - 8)) + "px";
};
el("filter").onchange = draw;
el("tune").oninput = draw;
el("tune").onsubmit = event => {
    event.preventDefault();
    if (el("select").disabled) return;
    const args = {channel:Number(el("number").value)};
    if (!el("area").disabled && el("area").value !== "") args.zone = Number(el("area").value);
    send("select", args);
};
function connect() {
    feed = new EventSource("./events");
    watchdog = setTimeout(lost, 18000);
    feed.onmessage = event => {
        clearTimeout(watchdog);
        watchdog = setTimeout(lost, 18000);
        if (!online) {
            radios.clear();
            tabs.clear();
            el("radios").replaceChildren();
            previousLog = null;
        }
        online = true;
        for (const item of JSON.parse(event.data).radios) {
            const old = radios.get(item.radio);
            if (!item.reports) item.reports = old?.reports || [];
            if (!item.history) item.history = old?.history || [];
            if (active === item.radio && old && (old.session !== item.session || !item.connected)) {
                diagnostic = null;
                el("tune").reset();
                message("");
            }
            radios.set(item.radio, item);
        }
        if (!radios.has(active)) {
            const saved = location.hash.slice(1);
            const list = [...radios.values()];
            choose(radios.has(saved) ? saved : (list.find(r => r.preferred) ||
                list.find(r => r.model === "TM8200") || list[0]).radio);
        } else draw();
    };
    feed.onerror = lost;
}
function lost() {
    clearTimeout(watchdog);
    feed.close();
    online = false;
    diagnostic = null;
    activityGeneration++;
    clearActivity("Connection lost");
    clearUtil("Connection lost");
    el("tune").reset();
    message("");
    draw();
    setTimeout(connect, 2000);
}
connect();
