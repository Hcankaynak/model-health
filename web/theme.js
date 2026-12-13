// Loaded before the page is drawn, so a saved theme never flashes in the wrong colours.
// Until someone chooses, the page follows the computer's own setting.
(() => {
  const STORE = "model-health.theme";
  const ICONS = {
    light: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 3v1.5M12 19.5V21M3 12h1.5M19.5 12H21M5.6 5.6l1.1 1.1M17.3 17.3l1.1 1.1M5.6 18.4l1.1-1.1M17.3 6.7l1.1-1.1"/></svg>',
    dark: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M20 14.2A8.2 8.2 0 0 1 9.8 4a8.2 8.2 0 1 0 10.2 10.2z"/></svg>',
  };
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  const current = () => root.dataset.theme ?? (system.matches ? "dark" : "light");
  const apply = (theme) => {
    if (theme === "dark" || theme === "light") root.dataset.theme = theme;
  };
  apply(localStorage.getItem(STORE));

  addEventListener("DOMContentLoaded", () => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "theme";
    const label = () => {
      const other = current() === "dark" ? "light" : "dark";
      button.innerHTML = ICONS[other];
      button.title = `Switch to ${other} theme`;
      button.setAttribute("aria-label", button.title);
    };
    button.onclick = () => {
      apply(current() === "dark" ? "light" : "dark");
      localStorage.setItem(STORE, root.dataset.theme);
      label();
    };
    system.addEventListener("change", label);
    // Keep other open tabs in step.
    addEventListener("storage", (event) => {
      if (event.key === STORE) {
        apply(event.newValue);
        label();
      }
    });
    label();
    document.querySelector("header").append(button);
  });
})();
