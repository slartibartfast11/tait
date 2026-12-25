"use strict";

// Optional browser-independent test: node --test tests/test_theme.js
const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../taitd/panel_assets/theme.js"), "utf8");
const key = "tait-console-theme";

function openPage(storage) {
    const root = { dataset: {} };
    const events = {};
    const button = {
        textContent: "",
        setAttribute(name, value) { this[name] = value; },
        addEventListener(name, callback) { events[name] = callback; }
    };
    let ready = false;
    const document = {
        documentElement: root,
        getElementById() { return ready ? button : null; },
        addEventListener(name, callback) { events[name] = callback; }
    };
    const window = { addEventListener(name, callback) { events[name] = callback; } };
    vm.runInNewContext(script, { document, window, localStorage: storage });
    const initialTheme = root.dataset.theme;
    ready = true;
    events.DOMContentLoaded();
    return { root, button, initialTheme, click: events.click, storageChanged: events.storage };
}

test("dark is the default; light preference survives navigation and reload", () => {
    const values = new Map();
    const storage = {
        getItem: name => values.get(name),
        setItem: (name, value) => values.set(name, value)
    };
    const first = openPage(storage);
    assert.equal(first.initialTheme, "dark");
    assert.equal(first.button["aria-label"], "Switch to light mode");
    first.click();
    assert.equal(first.root.dataset.theme, "light");
    assert.equal(values.get(key), "light");
    const second = openPage(storage);
    assert.equal(second.initialTheme, "light");
    assert.equal(second.button.textContent, "Dark mode");
    second.click();
    assert.equal(values.get(key), "dark");
    first.storageChanged({ key, newValue: "dark" });
    assert.equal(first.root.dataset.theme, "dark");
});

test("invalid or blocked storage does not prevent theme switching", () => {
    const invalid = openPage({ getItem: () => "unexpected" });
    assert.equal(invalid.initialTheme, "dark");
    const blocked = openPage({
        getItem() { throw Error("blocked"); },
        setItem() { throw Error("blocked"); }
    });
    assert.equal(blocked.initialTheme, "dark");
    blocked.click();
    assert.equal(blocked.root.dataset.theme, "light");
});
