// Sandboxed charts have an opaque origin. They can report only their own height.
(() => {
  if (!document.currentScript.hasAttribute("data-chart-frame")) {
    window.addEventListener("message", event => {
      if (event.origin !== "null" || event.data?.type !== "baa:chart-height") return;
      const height = event.data.height;
      if (!Number.isFinite(height) || height <= 0) return;
      for (const frame of document.querySelectorAll(".chart-frame iframe[sandbox]")) {
        if (event.source && frame.contentWindow === event.source) {
          frame.style.height = `${Math.min(2400, Math.max(420, Math.ceil(height)))}px`;
          break;
        }
      }
    });
    return;
  }

  // Generated HTML historically hid overflow and relied on parent-side resizing.
  const dashboard = new URLSearchParams(location.search).get("view") === "dashboard";
  function fit() {
    document.documentElement.style.setProperty("overflow", "auto", "important");
    document.body.style.setProperty("overflow", "visible", "important");
    const plots = document.querySelectorAll(".plotly-graph-div");
    for (const plot of plots) {
      const wrap = plot.closest(".chart-wrap");
      const container = plot.parentElement;
      if (dashboard && plots.length === 1 && wrap &&
          container.style.width === "100%" && container.style.height === "100%" &&
          plot.style.width === "100%" && plot.style.height === "100%") {
        wrap.style.setProperty("margin", "0", "important");
        wrap.style.padding = "0";
        wrap.querySelectorAll(":scope > h1, :scope > .subtitle").forEach(el => { el.hidden = true; });
        plot.style.setProperty("height", "100vh", "important");
        plot.style.setProperty("min-height", "240px", "important");
      } else if (plot.getBoundingClientRect().height < 240) {
        plot.style.minHeight = "360px";
      }
      if (window.Plotly?.Plots?.resize && plot.classList.contains("js-plotly-plot")) {
        window.Plotly.Plots.resize(plot).catch(() => {});
      }
    }
    if (!dashboard && parent !== window) {
      parent.postMessage({ type: "baa:chart-height", height: document.body.scrollHeight }, location.origin);
    }
  }
  window.addEventListener("load", () => {
    requestAnimationFrame(fit);
    setTimeout(fit, 250);
  });
})();
