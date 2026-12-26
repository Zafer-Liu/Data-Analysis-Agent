// Candidate A — Continuous single-line Eye logo with smooth Ribbon <-> Thinking Particle morph.
// Zero external dependencies; respects prefers-reduced-motion and light/dark CSS tokens.

const VIEW_SIZE = 120;
const CX = 60;
const CY = 60;
const TAU = Math.PI * 2;
const THINK_CYCLE_SEC = 4.4;

// Smooth looping disperse <-> coalesce cycle while thinking:
// 0.00-0.24 disperse (0->1) -> 0.24-0.56 particle hold (1) -> 0.56-0.82 coalesce (1->0) -> 0.82-1.00 poise (0)
function thinkingMorphAt(phaseSec) {
  const u = ((phaseSec % THINK_CYCLE_SEC) + THINK_CYCLE_SEC) / THINK_CYCLE_SEC;
  const f = u - Math.floor(u);
  if (f < 0.24) return 0.5 - 0.5 * Math.cos((f / 0.24) * Math.PI);
  if (f < 0.56) return 1;
  if (f < 0.82) return 0.5 + 0.5 * Math.cos(((f - 0.56) / 0.26) * Math.PI);
  return 0;
}

// Single source of truth: mathematically crisp vectorization of Candidate A (viewBox 0 0 120 120)
export const PRIMARY_RIBBON_D =
  "M 8.0 60.0 " +
  "C 22.8 40.5, 42.2 31.8, 60.0 31.8 " +
  "C 73.2 31.8, 86.0 36.2, 95.8 44.3 " +
  "C 96.3 44.7, 95.9 45.2, 95.2 44.8 " +
  "C 85.4 39.2, 72.8 35.9, 60.0 35.9 " +
  "C 42.6 35.9, 25.0 43.8, 13.4 60.0 " +
  "C 25.0 76.2, 42.6 84.1, 60.0 84.1 " +
  "C 77.4 84.1, 95.0 76.2, 106.1 60.0 " +
  "C 95.5 49.4, 79.6 44.9, 60.0 44.9 " +
  "C 49.6 44.9, 44.6 51.6, 44.6 60.0 " +
  "C 44.6 68.6, 51.1 75.4, 60.0 75.4 " +
  "C 68.2 75.4, 74.6 69.2, 75.1 60.0 " +
  "C 75.2 58.1, 74.9 56.2, 74.3 54.6 " +
  "L 78.3 53.7 " +
  "C 79.0 55.7, 79.3 57.8, 79.3 60.0 " +
  "C 79.3 71.4, 70.8 79.4, 60.0 79.4 " +
  "C 48.6 79.4, 40.5 70.9, 40.5 60.0 " +
  "C 40.5 49.2, 47.4 40.9, 60.0 40.9 " +
  "C 81.2 40.9, 98.2 46.0, 112.0 60.0 " +
  "C 97.2 79.5, 77.8 88.2, 60.0 88.2 " +
  "C 42.2 88.2, 22.8 79.5, 8.0 60.0 Z";

export const ACCENT_CRESCENT_D =
  "M 57.8 45.4 " +
  "C 47.9 46.2, 42.8 52.6, 42.8 60.5 " +
  "C 42.8 69.7, 50.2 75.7, 60.4 75.7 " +
  "C 64.2 75.7, 67.6 74.6, 70.2 72.6 " +
  "C 67.8 73.5, 64.6 73.8, 61.2 73.5 " +
  "C 52.7 72.7, 46.9 67.4, 46.9 59.8 " +
  "C 46.9 53.1, 51.0 47.5, 57.8 45.4 Z";

// Centerline curves matching Candidate A's continuous calligraphic sweep (for particle anchors)
const TOP_LEFT_CL = [
  [10.7, 60.0],
  [23.9, 42.2],
  [42.4, 33.8],
  [60.0, 33.8],
];
const TOP_RIGHT_CL = [
  [60.0, 33.8],
  [73.0, 33.8],
  [85.7, 37.7],
  [95.5, 44.5],
];
const BOT_LEFT_CL = [
  [10.7, 60.0],
  [23.9, 77.8],
  [42.4, 86.2],
  [60.0, 86.2],
];
const BOT_RIGHT_CL = [
  [60.0, 86.2],
  [77.6, 86.2],
  [96.1, 77.8],
  [109.1, 60.0],
];
const INNER_BROW_CL = [
  [109.1, 60.0],
  [96.8, 47.7],
  [80.4, 42.9],
  [60.0, 42.9],
];

// Full outer contour loop (for continuous directional flow in thinking state)
const FLOW_UPPER_CL = [
  [10.7, 60.0],
  [25.0, 40.2],
  [43.8, 33.8],
  [60.0, 33.8],
];
const FLOW_UPPER_R_CL = [
  [60.0, 33.8],
  [77.5, 33.8],
  [96.0, 42.2],
  [109.1, 60.0],
];

export function getHeroEyeSvg() {
  return [
    `<svg class="brand-eye-svg brand-eye-svg--hero" viewBox="0 0 120 120" fill="none" aria-hidden="true">`,
    `<path class="eye-fill-primary" d="${PRIMARY_RIBBON_D}" />`,
    `<path class="eye-fill-accent" d="${ACCENT_CRESCENT_D}" />`,
    `</svg>`,
  ].join("");
}

export function getCompactEyeSvg() {
  return [
    `<svg class="brand-eye-svg brand-eye-svg--compact" viewBox="0 0 120 120" fill="none" aria-hidden="true">`,
    `<path class="eye-fill-primary" d="${PRIMARY_RIBBON_D}" />`,
    `<path class="eye-fill-accent" d="${ACCENT_CRESCENT_D}" />`,
    `</svg>`,
  ].join("");
}

export function createCompactEyeVNode(h) {
  return h(
    "span",
    {
      class: "brand-eye assistant-avatar-eye",
      "data-brand-eye": "",
      "data-eye-variant": "compact",
      "data-eye-surface": "auto",
      "aria-hidden": "true",
    },
    [
      h(
        "svg",
        {
          class: "brand-eye-svg brand-eye-svg--compact",
          viewBox: "0 0 120 120",
          fill: "none",
          "aria-hidden": "true",
        },
        [
          h("path", { class: "eye-fill-primary", d: PRIMARY_RIBBON_D }),
          h("path", { class: "eye-fill-accent", d: ACCENT_CRESCENT_D }),
        ],
      ),
      h("canvas", { class: "brand-eye-canvas", "aria-hidden": "true" }),
    ],
  );
}

function clamp(v, min, max) {
  return v < min ? min : v > max ? max : v;
}

function cubicPoint(curve, t) {
  const mt = 1 - t;
  const mt2 = mt * mt;
  const t2 = t * t;
  const a = mt2 * mt;
  const b = 3 * mt2 * t;
  const c = 3 * mt * t2;
  const d = t2 * t;
  return {
    x: a * curve[0][0] + b * curve[1][0] + c * curve[2][0] + d * curve[3][0],
    y: a * curve[0][1] + b * curve[1][1] + c * curve[2][1] + d * curve[3][1],
  };
}

// Smooth point around the continuous almond eye flow perimeter u in [0, 1)
function samplePerimeterFlow(u) {
  const p = ((u % 1) + 1) % 1;
  if (p < 0.25) return cubicPoint(FLOW_UPPER_CL, p / 0.25);
  if (p < 0.5) return cubicPoint(FLOW_UPPER_R_CL, (p - 0.25) / 0.25);
  if (p < 0.75) return cubicPoint(BOT_RIGHT_CL, 1 - (p - 0.5) / 0.25);
  return cubicPoint(BOT_LEFT_CL, 1 - (p - 0.75) / 0.25);
}

function seededRand(seed) {
  let s = seed >>> 0;
  return () => {
    s = (s * 1664525 + 1013904223) >>> 0;
    return s / 4294967296;
  };
}

function colorWithAlpha(raw, alpha) {
  const s = String(raw || "").trim();
  const a = clamp(alpha, 0, 1);
  if (!s) return `rgba(0, 47, 167, ${a.toFixed(3)})`;
  if (s.startsWith("#")) {
    let hex = s.slice(1);
    if (hex.length === 3) {
      hex = hex
        .split("")
        .map((ch) => ch + ch)
        .join("");
    }
    if (hex.length >= 6) {
      const r = parseInt(hex.slice(0, 2), 16);
      const g = parseInt(hex.slice(2, 4), 16);
      const b = parseInt(hex.slice(4, 6), 16);
      return `rgba(${r}, ${g}, ${b}, ${a.toFixed(3)})`;
    }
  }
  const m = s.match(/rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/i);
  if (m) return `rgba(${m[1]}, ${m[2]}, ${m[3]}, ${a.toFixed(3)})`;
  return s;
}

function readPalette(surface) {
  const rootStyle = getComputedStyle(document.documentElement);
  const isDarkTheme = document.documentElement.getAttribute("data-theme") === "dark";
  const useDark = surface === "dark" || (surface !== "light" && isDarkTheme);
  if (useDark) {
    const primary = rootStyle.getPropertyValue("--color-sidebar-fg").trim() || "#EEF2FA";
    const accent = rootStyle.getPropertyValue("--color-sidebar-accent").trim() || "#6B9BFF";
    return { primary, accent, useDark: true };
  }
  const primary = rootStyle.getPropertyValue("--color-text").trim() || "#0F172A";
  const accent = rootStyle.getPropertyValue("--color-primary").trim() || "#002FA7";
  return { primary, accent, useDark: false };
}

function buildParticles(variant, sizePx) {
  const isHero = variant === "hero";
  const isTiny = !isHero && sizePx <= 26;
  const rng = seededRand(isHero ? 20261225 : isTiny ? 5101 : 9203);
  const list = [];

  const push = (anchor, layer, role, extra = {}) => {
    list.push({
      ax: anchor.x,
      ay: anchor.y,
      x: anchor.x,
      y: anchor.y,
      layer, // "ribbon" | "iris"
      role, // "primary" | "accent"
      phase: rng() * TAU,
      flowU: extra.flowU ?? rng(),
      flowDir: extra.flowDir ?? 1,
      flowSpeed: extra.flowSpeed ?? 0.068 + rng() * 0.032,
      orbitR: extra.orbitR ?? Math.hypot(anchor.x - CX, anchor.y - CY),
      orbitA: extra.orbitA ?? Math.atan2(anchor.y - CY, anchor.x - CX),
      orbitSpeed: extra.orbitSpeed ?? 0.72 + rng() * 0.36,
      baseRadius:
        extra.r ??
        (isHero ? 0.92 + rng() * 0.7 : isTiny ? 2.2 + rng() * 0.85 : 1.65 + rng() * 0.72),
      alphaBase: extra.alpha ?? 0.7 + rng() * 0.28,
      waveAmp: extra.waveAmp ?? (isHero ? 2.8 + rng() * 2.4 : 2.1 + rng() * 1.6),
    });
  };

  if (isHero) {
    // 1. Upper-left & upper-right calligraphic outer sweep (28)
    for (let i = 0; i < 16; i++) {
      const t = i / 15;
      push(cubicPoint(TOP_LEFT_CL, t), "ribbon", "primary", {
        flowU: t * 0.25,
        r: 0.96 + rng() * 0.68,
        alpha: 0.74 + rng() * 0.22,
      });
    }
    for (let i = 1; i <= 12; i++) {
      const t = i / 12;
      push(cubicPoint(TOP_RIGHT_CL, t), "ribbon", t > 0.75 ? "accent" : "primary", {
        flowU: 0.25 + t * 0.16,
        r: 0.98 - t * 0.3 + rng() * 0.45,
        alpha: 0.76 - t * 0.12 + rng() * 0.2,
      });
    }
    // 2. Continuous lower arch (34)
    for (let i = 1; i <= 17; i++) {
      const t = i / 17;
      push(cubicPoint(BOT_LEFT_CL, t), "ribbon", "primary", {
        flowU: 1 - t * 0.25,
        r: 0.98 + rng() * 0.68,
        alpha: 0.76 + rng() * 0.2,
      });
    }
    for (let i = 1; i <= 17; i++) {
      const t = i / 17;
      push(cubicPoint(BOT_RIGHT_CL, t), "ribbon", "primary", {
        flowU: 0.75 - t * 0.25,
        r: 0.98 + rng() * 0.68,
        alpha: 0.76 + rng() * 0.2,
      });
    }
    // 3. Inner upper brow bridge leading into the iris loop (18)
    for (let i = 1; i <= 18; i++) {
      const t = i / 18;
      const pt = cubicPoint(INNER_BROW_CL, t);
      push(pt, "ribbon", t > 0.62 ? "accent" : "primary", {
        flowU: 0.48 - t * 0.22,
        r: 0.9 + rng() * 0.58,
        alpha: 0.7 + rng() * 0.25,
      });
    }
    // 4. Open iris loop (32, swirling counter-clockwise from 270° around left/bottom/right to 340°)
    const irisStart = (270 * Math.PI) / 180;
    const irisSweep = (-290 * Math.PI) / 180; // CCW through 180°, 90°, 0° to 340°
    for (let i = 0; i < 32; i++) {
      const t = i / 31;
      const a = irisStart + irisSweep * t;
      const r = 17.2;
      push(
        { x: CX + Math.cos(a) * r, y: 60.2 + Math.sin(a) * r },
        "iris",
        t < 0.22 || t > 0.8 ? "accent" : "primary",
        {
          orbitR: r,
          orbitA: a,
          orbitSpeed: 0.88 + rng() * 0.25,
          r: 0.94 + rng() * 0.56,
          alpha: 0.78 + rng() * 0.2,
        },
      );
    }
    // 5. Nestled Klein Blue inner crescent (20)
    const cStart = (256 * Math.PI) / 180;
    const cSweep = (-208 * Math.PI) / 180; // CCW around left-bottom
    for (let i = 0; i < 20; i++) {
      const t = i / 19;
      const a = cStart + cSweep * t;
      const bulge = Math.sin(t * Math.PI);
      const r = 14.8 - bulge * 0.4;
      push({ x: 59.5 + Math.cos(a) * r, y: 59.8 + Math.sin(a) * r }, "iris", "accent", {
        orbitR: 12.2 + bulge * 1.4,
        orbitA: a,
        orbitSpeed: -1.08 - rng() * 0.24,
        r: 0.78 + bulge * 0.55 + rng() * 0.28,
        alpha: 0.84 + rng() * 0.14,
      });
    }
  } else if (isTiny) {
    // Avatar (26 crisp particles scaled for clear legibility at 22–28px while answering)
    for (let i = 0; i < 8; i++) {
      const u = i / 8;
      push(samplePerimeterFlow(u), "ribbon", i === 2 ? "accent" : "primary", {
        flowU: u,
        r: 2.55 + rng() * 0.85,
        alpha: 0.86 + rng() * 0.14,
      });
    }
    for (let i = 0; i < 6; i++) {
      const u = i / 6 + 0.08;
      push(samplePerimeterFlow(u), "ribbon", "primary", {
        flowU: u,
        r: 2.4 + rng() * 0.72,
        alpha: 0.82 + rng() * 0.16,
      });
    }
    for (let i = 0; i < 7; i++) {
      const a = (i / 7) * TAU;
      push({ x: CX + Math.cos(a) * 17.2, y: CY + Math.sin(a) * 17.2 }, "iris", "primary", {
        orbitR: 17.2,
        orbitA: a,
        orbitSpeed: 0.9,
        r: 2.45 + rng() * 0.75,
        alpha: 0.88,
      });
    }
    for (let i = 0; i < 5; i++) {
      const a = ((245 - i * 44) * Math.PI) / 180;
      push({ x: CX + Math.cos(a) * 13.5, y: CY + Math.sin(a) * 13.5 }, "iris", "accent", {
        orbitR: 12.2,
        orbitA: a,
        orbitSpeed: -1.15,
        r: 2.6 + rng() * 0.65,
        alpha: 0.94,
      });
    }
  } else {
    // Sidebar compact (42 particles)
    for (let i = 0; i < 20; i++) {
      const u = i / 20;
      push(samplePerimeterFlow(u), "ribbon", "primary", {
        flowU: u,
        r: 1.7 + rng() * 0.68,
        alpha: 0.8 + rng() * 0.18,
      });
    }
    for (let i = 0; i < 6; i++) {
      const t = (i + 0.5) / 6;
      push(cubicPoint(INNER_BROW_CL, t), "ribbon", t > 0.6 ? "accent" : "primary", {
        flowU: 0.45 - t * 0.2,
        r: 1.55 + rng() * 0.55,
        alpha: 0.78,
      });
    }
    for (let i = 0; i < 10; i++) {
      const a = (i / 10) * TAU;
      push({ x: CX + Math.cos(a) * 17.2, y: CY + Math.sin(a) * 17.2 }, "iris", "primary", {
        orbitR: 17.2,
        orbitA: a,
        orbitSpeed: 0.88,
        r: 1.68 + rng() * 0.58,
        alpha: 0.82,
      });
    }
    for (let i = 0; i < 6; i++) {
      const a = ((255 - i * 38) * Math.PI) / 180;
      push({ x: CX + Math.cos(a) * 13.6, y: CY + Math.sin(a) * 13.6 }, "iris", "accent", {
        orbitR: 12.6,
        orbitA: a,
        orbitSpeed: -1.12,
        r: 1.72 + rng() * 0.55,
        alpha: 0.9,
      });
    }
  }

  return list;
}

class EyeInstance {
  constructor(container, opts = {}) {
    this.el = container;
    this.variant = container.dataset.eyeVariant === "hero" ? "hero" : "compact";
    this.surface = container.dataset.eyeSurface || "auto";
    this.svgEl = container.querySelector(".brand-eye-svg");
    this.canvas = container.querySelector(".brand-eye-canvas");
    if (!this.canvas) {
      this.canvas = document.createElement("canvas");
      this.canvas.className = "brand-eye-canvas";
      this.canvas.setAttribute("aria-hidden", "true");
      container.appendChild(this.canvas);
    }
    this.ctx = this.canvas.getContext("2d");
    this.primaryPath = typeof Path2D !== "undefined" ? new Path2D(PRIMARY_RIBBON_D) : null;
    this.accentPath = typeof Path2D !== "undefined" ? new Path2D(ACCENT_CRESCENT_D) : null;
    this.sizePx = 0;
    this.dpr = 1;
    this.palette = readPalette(this.surface);
    this.particles = [];
    this.morph = opts.initialMorph ?? 0;
    this.targetMorph = opts.targetMorph ?? 0;
    this.isThinking = Boolean(opts.targetMorph);
    this.thinkPhase = 0;
    this.gazeX = 0;
    this.gazeY = 0;
    this.targetGazeX = 0;
    this.targetGazeY = 0;
    this.rafId = 0;
    this.lastTime = 0;
    this.elapsed = 0;
    this.destroyed = false;
    this.onSettledIdle = opts.onSettledIdle || null;

    this.resize();
    if (this.primaryPath && this.accentPath) {
      this.el.classList.add("is-canvas-ready");
      if (this.svgEl) this.svgEl.style.opacity = "0";
    }
    this.draw(0);
    this.ensureLoop();
  }

  resize() {
    const rect = this.el.getBoundingClientRect();
    const fallback = this.variant === "hero" ? 120 : 36;
    const size = Math.max(
      16,
      Math.round(Math.min(rect.width || fallback, rect.height || fallback)),
    );
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    if (size === this.sizePx && dpr === this.dpr && this.particles.length) return;
    this.sizePx = size;
    this.dpr = dpr;
    this.canvas.width = Math.round(size * dpr);
    this.canvas.height = Math.round(size * dpr);
    this.particles = buildParticles(this.variant, size);
  }

  refreshPalette() {
    this.palette = readPalette(this.surface);
    this.draw(this.elapsed);
  }

  setTarget(thinking) {
    const next = Boolean(thinking);
    if (next && !this.isThinking) {
      this.thinkPhase = 0;
    }
    this.isThinking = next;
    this.targetMorph = next ? 1 : 0;
    this.ensureLoop();
  }

  setGaze(nx, ny) {
    // Whisper-subtle gaze shift on the Klein Blue inner crescent only
    this.targetGazeX = clamp(nx, -1, 1) * 1.6;
    this.targetGazeY = clamp(ny, -1, 1) * 1.3;
    this.ensureLoop();
  }

  shouldKeepRunning() {
    if (this.destroyed) return false;
    if (this.isThinking || this.morph > 0.001) return true;
    if (this.variant === "hero") return true;
    return false;
  }

  ensureLoop() {
    if (this.destroyed || this.rafId) return;
    this.lastTime = performance.now();
    this.rafId = requestAnimationFrame((now) => this.tick(now));
  }

  tick(now) {
    this.rafId = 0;
    if (this.destroyed) return;
    const dt = clamp((now - this.lastTime) / 1000, 0.001, 0.05);
    this.lastTime = now;
    this.elapsed += dt;

    // Keep sibling SVG hidden even if Vue re-renders classList during streaming
    if (this.svgEl && this.primaryPath && this.accentPath && this.svgEl.style.opacity !== "0") {
      this.svgEl.style.opacity = "0";
    }

    if (this.isThinking) {
      this.thinkPhase += dt;
      const desired = thinkingMorphAt(this.thinkPhase);
      this.morph += (desired - this.morph) * (1 - Math.exp(-12 * dt));
      if (Math.abs(desired - this.morph) < 0.002) this.morph = desired;
    } else {
      this.morph += (0 - this.morph) * (1 - Math.exp(-3.4 * dt));
      if (this.morph < 0.002) this.morph = 0;
    }

    const gazeRate = 7.0;
    this.gazeX += (this.targetGazeX - this.gazeX) * (1 - Math.exp(-gazeRate * dt));
    this.gazeY += (this.targetGazeY - this.gazeY) * (1 - Math.exp(-gazeRate * dt));

    this.draw(this.elapsed);

    if (this.shouldKeepRunning()) {
      this.rafId = requestAnimationFrame((t) => this.tick(t));
    } else if (this.morph <= 0.001 && this.targetMorph === 0 && this.onSettledIdle) {
      this.onSettledIdle(this);
    }
  }

  drawVectorMark(t, shapeAlpha) {
    if (shapeAlpha <= 0.005 || !this.primaryPath || !this.accentPath) return;
    const { ctx, palette, morph } = this;
    const isHero = this.variant === "hero";
    const breathe = isHero ? 0.94 + 0.06 * Math.sin(t * (TAU / 6.0)) : 1;
    const gx = isHero ? this.gazeX * (1 - morph * 0.6) : 0;
    const gy = isHero ? this.gazeY * (1 - morph * 0.6) : 0;

    ctx.save();
    // Primary continuous calligraphic ribbon
    ctx.globalAlpha = shapeAlpha * breathe;
    ctx.fillStyle = palette.primary;
    ctx.fill(this.primaryPath);

    // Subtle gaze parallax on the nestled Klein Blue crescent (keeps outer ribbon rock-steady)
    ctx.save();
    ctx.translate(gx * 0.6, gy * 0.6);
    ctx.globalAlpha = shapeAlpha;
    ctx.fillStyle = palette.accent;
    ctx.fill(this.accentPath);
    ctx.restore();

    ctx.restore();
  }

  drawParticles(t, particleAlpha) {
    if (particleAlpha <= 0.005) return;
    const { ctx, palette, particles, morph, variant } = this;
    const isHero = variant === "hero";
    const spread = morph * morph * (3 - 2 * morph);
    const gx = isHero ? this.gazeX * 0.35 : 0;
    const gy = isHero ? this.gazeY * 0.35 : 0;

    // 1. Update positions: Ribbon Flow Layer + Iris Crescent Vortex Layer
    for (const p of particles) {
      let tx = p.ax;
      let ty = p.ay;

      if (p.layer === "iris") {
        const angle = p.orbitA + t * p.orbitSpeed;
        const rBreath = p.orbitR + Math.sin(t * 2.0 + p.phase) * (isHero ? 2.5 : 2.0);
        tx = CX + gx + Math.cos(angle) * rBreath;
        ty = CY + gy + Math.sin(angle) * rBreath;
      } else {
        // Particles glide smoothly along Candidate A's continuous almond eye loop
        const u = p.flowU + t * p.flowSpeed * p.flowDir;
        const base = samplePerimeterFlow(u);
        const waveY = Math.sin(t * 1.85 + p.phase) * p.waveAmp;
        const waveX = Math.cos(t * 1.3 + p.phase) * (p.waveAmp * 0.55);
        tx = clamp(base.x + waveX, 6, 114);
        ty = clamp(base.y + waveY, 12, 108);
      }

      p.x = p.ax + (tx - p.ax) * spread;
      p.y = p.ay + (ty - p.ay) * spread;
    }

    // 2. Ultra-thin architectural filaments (<= 2 links per particle, zero neon glow)
    const maxDist = isHero ? 15 : this.sizePx <= 26 ? 21 : 18;
    const maxDistSq = maxDist * maxDist;
    const linkCounts = new Uint8Array(particles.length);

    ctx.save();
    ctx.lineWidth = isHero ? 0.55 : 0.95;
    ctx.lineCap = "round";

    for (let i = 0; i < particles.length; i++) {
      if (linkCounts[i] >= 2) continue;
      const a = particles[i];
      for (let j = i + 1; j < particles.length; j++) {
        if (linkCounts[i] >= 2) break;
        if (linkCounts[j] >= 2) continue;
        const b = particles[j];
        const dx = a.x - b.x;
        const dy = a.y - b.y;
        const dSq = dx * dx + dy * dy;
        if (dSq > 1 && dSq < maxDistSq) {
          const ratio = 1 - Math.sqrt(dSq) / maxDist;
          const alpha = particleAlpha * (0.07 + ratio * 0.14);
          ctx.strokeStyle = colorWithAlpha(palette.accent, alpha);
          ctx.beginPath();
          ctx.moveTo(a.x, a.y);
          ctx.lineTo(b.x, b.y);
          ctx.stroke();
          linkCounts[i]++;
          linkCounts[j]++;
        }
      }
    }

    // 3. Crisp high-DPI dots (no shadowBlur / bloom)
    for (const p of particles) {
      const shimmer = 0.76 + 0.24 * Math.sin(t * 2.2 + p.phase);
      const alpha = particleAlpha * p.alphaBase * shimmer;
      const r = p.baseRadius * (0.9 + 0.16 * Math.sin(t * 1.9 + p.phase));
      const color = p.role === "accent" ? palette.accent : palette.primary;
      ctx.fillStyle = colorWithAlpha(color, alpha);
      ctx.beginPath();
      ctx.arc(p.x, p.y, r, 0, TAU);
      ctx.fill();
    }

    ctx.restore();
  }

  draw(t) {
    const { ctx, sizePx, dpr, morph } = this;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, sizePx, sizePx);
    const scale = sizePx / VIEW_SIZE;
    ctx.scale(scale, scale);

    const shapeAlpha = clamp(1 - morph * 1.35, 0, 1);
    const particleAlpha = clamp(morph * 1.45, 0, 1);
    this.drawVectorMark(t, shapeAlpha);
    this.drawParticles(t, particleAlpha);
  }

  destroy(restoreSvg = true) {
    this.destroyed = true;
    if (this.rafId) {
      cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }
    this.ctx.setTransform(1, 0, 0, 1, 0, 0);
    this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
    if (restoreSvg) {
      this.el.classList.remove("is-canvas-ready");
      if (this.svgEl) this.svgEl.style.opacity = "";
    }
  }
}

const instances = new Map();
let heroEyeEl = null;
let sidebarEyeEl = null;
let initialized = false;
let themeObserver = null;
let reducedMotionQuery = null;

function isReducedMotion() {
  if (!reducedMotionQuery) {
    reducedMotionQuery = window.matchMedia?.("(prefers-reduced-motion: reduce)") || null;
  }
  return !!reducedMotionQuery?.matches;
}

function mountElement(el, opts = {}) {
  if (!el) return null;
  if (isReducedMotion()) {
    el.classList.remove("is-canvas-ready");
    const svg = el.querySelector?.(".brand-eye-svg");
    if (svg) svg.style.opacity = "";
    return null;
  }
  const existing = instances.get(el);
  if (existing) return existing;
  const inst = new EyeInstance(el, opts);
  instances.set(el, inst);
  return inst;
}

function handlePointerMove(event) {
  if (!heroEyeEl || isReducedMotion()) return;
  const welcome = document.getElementById("welcome");
  if (!welcome || welcome.classList.contains("hidden") || welcome.style.display === "none") return;
  const inst = instances.get(heroEyeEl);
  if (!inst) return;
  const rect = heroEyeEl.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const dx = (event.clientX - (rect.left + rect.width / 2)) / 240;
  const dy = (event.clientY - (rect.top + rect.height / 2)) / 200;
  inst.setGaze(dx, dy);
}

function handlePointerLeave() {
  const inst = heroEyeEl ? instances.get(heroEyeEl) : null;
  if (inst) inst.setGaze(0, 0);
}

function handleResize() {
  for (const inst of instances.values()) inst.resize();
}

export const brandEye = {
  init() {
    if (initialized) return;
    initialized = true;
    heroEyeEl = document.getElementById("welcome-brand-eye");
    sidebarEyeEl = document.getElementById("sb-brand-eye");

    if (sidebarEyeEl) {
      mountElement(sidebarEyeEl, { initialMorph: 0, targetMorph: 0 });
    }
    if (heroEyeEl) {
      // Calm pure line-art logo on the Welcome screen (subtle inner-crescent gaze only)
      mountElement(heroEyeEl, { initialMorph: 0, targetMorph: 0 });
    }

    if (!themeObserver && window.MutationObserver) {
      themeObserver = new MutationObserver(() => {
        for (const inst of instances.values()) inst.refreshPalette();
      });
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ["data-theme"],
      });
    }

    window.addEventListener("pointermove", handlePointerMove, { passive: true });
    document.addEventListener("pointerleave", handlePointerLeave, { passive: true });
    window.addEventListener("resize", handleResize, { passive: true });

    reducedMotionQuery?.addEventListener?.("change", () => {
      if (isReducedMotion()) {
        for (const [el, inst] of instances.entries()) {
          inst.destroy(true);
          instances.delete(el);
        }
      } else {
        if (sidebarEyeEl) mountElement(sidebarEyeEl, { initialMorph: 0, targetMorph: 0 });
        if (heroEyeEl) mountElement(heroEyeEl, { initialMorph: 0, targetMorph: 0 });
      }
    });
  },

  setThinking(active, assistantEl = null) {
    const isThinking = Boolean(active);

    if (sidebarEyeEl) {
      sidebarEyeEl.classList.toggle("is-thinking", isThinking);
      const sbInst = mountElement(sidebarEyeEl, { initialMorph: 0, targetMorph: 0 });
      if (sbInst) sbInst.setTarget(isThinking);
    }

    if (assistantEl) {
      assistantEl.classList.toggle("is-thinking", isThinking);
      const avatarEye = assistantEl.querySelector?.(".brand-eye");
      if (avatarEye) {
        avatarEye.classList.toggle("is-thinking", isThinking);
        if (!isReducedMotion()) {
          if (isThinking) {
            const inst = mountElement(avatarEye, {
              initialMorph: 0,
              targetMorph: 1,
              onSettledIdle: (settled) => {
                settled.destroy(true);
                instances.delete(avatarEye);
              },
            });
            if (inst) {
              inst.onSettledIdle = (settled) => {
                settled.destroy(true);
                instances.delete(avatarEye);
              };
              inst.setTarget(true);
            }
          } else {
            const inst = instances.get(avatarEye);
            if (inst) inst.setTarget(false);
          }
        }
      }
    }
  },

  mount(el, opts = {}) {
    return mountElement(el, opts);
  },
};
