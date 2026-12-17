(() => {
    "use strict";
    const strip = document.getElementById("streamStats");
    const status = document.getElementById("streamStatsStatus");
    if (!strip || !status) return;
    const streams = ["warsug", "dfes", "railway"];
    const clock = new Intl.DateTimeFormat("en-AU", {timeZone:"Australia/Perth",
        hour:"2-digit", minute:"2-digit", hour12:false});
    let pending = false, lastTimestamp = null;
    function markUnavailable() {
        strip.dataset.state = lastTimestamp === null ? "unavailable" : "stale";
        status.textContent = lastTimestamp === null ? "Stats unavailable" :
            "Stats unavailable · last " + clock.format(new Date(lastTimestamp * 1000)) + " AWST";
    }
    async function refresh() {
        if (pending) return;
        pending = true;
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 5000);
        try {
            const response = await fetch("./streamstats", {cache:"no-store", signal:controller.signal});
            if (!response.ok) throw Error("HTTP " + response.status);
            const data = await response.json();
            if (data.status === "unavailable") {
                markUnavailable();
                return;
            }
            if (data.schema !== 1 || !Number.isFinite(data.timestamp) ||
                !["ok", "stale"].includes(data.status) || !data.streams)
                throw Error("Invalid stream stats");
            for (const name of streams) {
                const target = document.getElementById("listeners-" + name);
                const stream = data.streams[name];
                target.textContent = Number.isInteger(stream?.total) ? stream.total : "—";
                target.parentElement.title = stream ?
                    "Direct: " + stream.direct + " · Broadcastify: " + stream.broadcastify : "No count available";
            }
            lastTimestamp = data.timestamp;
            strip.dataset.state = data.status;
            status.textContent = (data.status === "stale" ? "Stale · " : "Updated ") +
                clock.format(new Date(data.timestamp * 1000)) + " AWST";
        } catch (error) {
            markUnavailable();
        } finally {
            clearTimeout(timeout);
            pending = false;
        }
    }
    refresh();
    setInterval(refresh, 15000);
})();
