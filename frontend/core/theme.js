const STORAGE_KEY = "baa_theme";

const SUN_ICON =
  '<svg viewBox="0 0 24 24" aria-hidden="true">' +
  '<circle cx="12" cy="12" r="4"/>' +
  '<path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>' +
  "</svg>";

const MOON_ICON =
  '<svg viewBox="0 0 24 24" aria-hidden="true">' +
  '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>' +
  "</svg>";

export function getTheme() {
  return localStorage.getItem(STORAGE_KEY) === "dark" ? "dark" : "light";
}

export function applyTheme(theme, { animate = false } = {}) {
  const html = document.documentElement;
  if (theme === "dark") html.setAttribute("data-theme", "dark");
  else html.removeAttribute("data-theme");

  const button = document.getElementById("theme-toggle");
  if (!button) return;

  const label =
    theme === "dark"
      ? globalThis.t
        ? globalThis.t("theme.to_light")
        : "Light mode"
      : globalThis.t
        ? globalThis.t("theme.to_dark")
        : "Dark mode";

  button.innerHTML = theme === "dark" ? SUN_ICON : MOON_ICON;
  button.title = label;
  button.setAttribute("aria-label", label);

  if (animate) {
    button.classList.remove("is-switching");
    // Restart icon swap animation on repeated toggles.
    void button.offsetWidth;
    button.classList.add("is-switching");
    clearTimeout(button.__themeSwapTimer);
    button.__themeSwapTimer = setTimeout(() => {
      button.classList.remove("is-switching");
    }, 380);
  }
}

export function setTheme(theme) {
  localStorage.setItem(STORAGE_KEY, theme);
  applyTheme(theme, { animate: true });
}

export function toggleTheme() {
  setTheme(getTheme() === "dark" ? "light" : "dark");
}

export const theme = Object.freeze({
  getTheme,
  setTheme,
  toggleTheme,
  applyTheme,
});

applyTheme(getTheme());
document.addEventListener("langchange", () => applyTheme(getTheme()));
