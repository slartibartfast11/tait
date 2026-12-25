"use strict";

// Run before loading the stylesheet so a saved light preference does not
// briefly paint the page in the default dark theme.
(() => {
    const storageKey = "tait-console-theme";
    const root = document.documentElement;

    function applyTheme(theme) {
        const selected = theme === "light" ? "light" : "dark";
        root.dataset.theme = selected;
        const button = document.getElementById("themeToggle");
        if (button) {
            const next = selected === "dark" ? "light" : "dark";
            button.textContent = next === "light" ? "Light mode" : "Dark mode";
            button.setAttribute("aria-label", "Switch to " + next + " mode");
        }
    }

    let savedTheme;
    try {
        savedTheme = localStorage.getItem(storageKey);
    } catch {
        // Storage may be disabled; the page still works in dark mode.
    }
    applyTheme(savedTheme);

    document.addEventListener("DOMContentLoaded", () => {
        const button = document.getElementById("themeToggle");
        applyTheme(root.dataset.theme);
        button.addEventListener("click", () => {
            const next = root.dataset.theme === "dark" ? "light" : "dark";
            applyTheme(next);
            try {
                localStorage.setItem(storageKey, next);
            } catch {
                // Keep the current choice even if it cannot be persisted.
            }
        });
    });
    window.addEventListener("storage", event => {
        if (event.key === storageKey || event.key === null) {
            applyTheme(event.newValue);
        }
    });
})();
