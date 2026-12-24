"use strict";
const rows = document.getElementById("journalRows");
const status = document.getElementById("journalStatus");
const empty = document.getElementById("journalEmpty");
const pause = document.getElementById("journalPause");
const date = new Intl.DateTimeFormat("en-AU", {timeZone:"Australia/Perth", dateStyle:"full"});
const clock = new Intl.DateTimeFormat("en-GB", {timeZone:"Australia/Perth", hour12:false,
    hour:"2-digit", minute:"2-digit", second:"2-digit"});
let paused = false, pending = false, previous = "";
function cell(row, value, className) {
    const td = row.insertCell();
    td.textContent = value ?? "—";
    if (className) td.className = className;
    return td;
}
function render(data) {
    status.textContent = data.sources.filter(s => s.connected).length + "/" + data.sources.length + " receivers live";
    const signature = JSON.stringify(data.entries);
    if (signature === previous) return;
    previous = signature;
    rows.replaceChildren();
    empty.hidden = data.entries.length > 0;
    empty.textContent = "No recent observations";
    let previousDay;
    for (const event of data.entries) {
        const when = new Date(event.timestamp * 1000);
        const day = date.format(when);
        if (day !== previousDay) {
            const header = rows.insertRow();
            header.className = "journalDate";
            cell(header, day).colSpan = 5;
            previousDay = day;
        }
        const row = rows.insertRow();
        cell(row, clock.format(when));
        cell(row, event.name === event.radio ? event.name : event.name + " (" + event.radio + ")");
        cell(row, event.event === "carrier" ? "Carrier" : event.event,
             event.event === "carrier" ? "journalCarrier" : "journalAVL");
        const c = event.channel;
        const local = c ? (c.zone == null ? "" : "Z" + c.zone + "/") + c.number : "—";
        const name = event.channel_name ? " · " + event.channel_name : "";
        const official = event.official_channel && event.official_channel !== String(c?.number)
            ? " [" + event.official_channel + "]" : "";
        cell(row, local + name + official);
        const report = event.report;
        const details = [];
        if (report) {
            if (report.unit_id != null) details.push("Unit " + report.unit_id);
            if (report.protocol === "MDC1200") details.push("Op " + report.op + " / Arg " + report.arg);
            if (report.status != null) details.push("Status " + report.status);
            if (Number.isFinite(report.latitude) && Number.isFinite(report.longitude))
                details.push(report.latitude.toFixed(5) + ", " + report.longitude.toFixed(5));
            if (Number.isFinite(report.speed_kmh)) details.push(report.speed_kmh.toFixed(1) + " km/h");
        }
        cell(row, details.join(" · ") || "—");
    }
}
async function refresh() {
    if (paused || pending) return;
    pending = true;
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);
    try {
        const response = await fetch("./journal-data", {cache:"no-store", signal:controller.signal});
        if (!response.ok) throw Error("HTTP " + response.status);
        const data = await response.json();
        if (!paused) render(data);
    } catch (error) {
        if (!paused) status.textContent = "Unavailable · showing last update";
    } finally {
        clearTimeout(timeout);
        pending = false;
    }
}
pause.addEventListener("click", () => {
    paused = !paused;
    pause.setAttribute("aria-pressed", String(paused));
    pause.textContent = paused ? "Resume" : "Pause";
    if (paused) status.textContent = "Paused";
    else refresh();
});
refresh();
setInterval(refresh, 1000);
