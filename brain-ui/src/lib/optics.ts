import * as THREE from "three";

// Authentic Blackbody Stellar Classification Palette (Cluster / Spectral Mode)
export const SPECTRAL_PALETTE: string[] = [
  "#cfe3ff", // Class O/B — Glacial Blue-White
  "#f2f5fa", // Class A   — Pure Starlight
  "#fff3dc", // Class F   — Warm Ivory
  "#f3d79e", // Class G   — Solar Champagne
  "#e0ae78", // Class K   — Muted Ochre
  "#cf9486", // Class M   — Dusty Terracotta-Rose
];

// Restrained Blackbody Node-Type Mode Palette
export const TYPE_SPECTRAL_COLORS: Record<string, string> = {
  self: "#ffffff",
  project: "#bfdfff",
  domain: "#d7e4c0",
  feature: "#c9ddf2",
  pillar: "#dfd4be",
  topic: "#cfd8e3",
  concept: "#f5ddb0",
  tech: "#9ec5e8",
  knowledge: "#d4dae3",
  decision: "#d4dae3",
  fact: "#d4dae3",
  identity: "#e8d5c4",
  preference: "#e8d5c4",
  habit_pattern: "#e8d5c4",
  person: "#f5efe6",
  // Layer 2 execution — desaturated titanium-amber
  goal: "#c9a87c",
  priority: "#c9a87c",
  task: "#9aa8b8",
  checkpoint: "#9aa8b8",
  handoff: "#9aa8b8",
  blocker: "#c96f6f",
};

export const SUPERSEDED_COLOR = "#6b6470";
export const SLEEPING_COLOR = "#8492a6";
export const SECRET_COLOR = "#c96f6f";

export function getSpectralClusterColor(communityId: number): string {
  const idx = Math.max(0, (communityId || 1) - 1) % SPECTRAL_PALETTE.length;
  return SPECTRAL_PALETTE[idx];
}

export function hexToRgb(hex: string): [number, number, number] {
  const clean = hex.replace("#", "");
  const num = parseInt(clean.length === 3 ? clean.split("").map((c) => c + c).join("") : clean, 16);
  return [(num >> 16) & 255, (num >> 8) & 255, num & 255];
}

// Cache 256x256 procedural Airy-disk star textures per spectral hex
const starTextureCache = new Map<string, THREE.CanvasTexture>();

export function getOpticalStarTexture(hex: string): THREE.CanvasTexture {
  const cached = starTextureCache.get(hex);
  if (cached) return cached;

  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    const img = ctx.createImageData(size, size);
    const data = img.data;
    const [sr, sg, sb] = hexToRgb(hex);
    const half = size / 2;

    for (let y = 0; y < size; y++) {
      const dy = (y - half + 0.5) / half;
      for (let x = 0; x < size; x++) {
        const dx = (x - half + 0.5) / half;
        const r = Math.sqrt(dx * dx + dy * dy);
        const idx = (y * size + x) * 4;

        if (r >= 0.96) {
          data[idx] = 0;
          data[idx + 1] = 0;
          data[idx + 2] = 0;
          data[idx + 3] = 0;
          continue;
        }

        // Physical exponential + inverse-square optical falloff, tapered cleanly to 0 before edge
        const edgeFade = r > 0.72 ? Math.max(0, 1 - (r - 0.72) / 0.24) : 1;
        const intensity =
          (Math.exp(-r * 6.5) * 0.65 + (1 / (1 + 42 * r * r)) * 0.25) * edgeFade;

        // Incandescent white pinpoint center (r < 0.08) blending into spectral color (0.08..0.22)
        let cr = sr;
        let cg = sg;
        let cb = sb;
        if (r < 0.08) {
          cr = 255;
          cg = 255;
          cb = 255;
        } else if (r < 0.22) {
          const t = (r - 0.08) / 0.14;
          cr = Math.round(255 * (1 - t) + sr * t);
          cg = Math.round(255 * (1 - t) + sg * t);
          cb = Math.round(255 * (1 - t) + sb * t);
        }

        const alpha = Math.min(1, Math.max(0, r < 0.07 ? 1 : intensity * 1.15));
        data[idx] = cr;
        data[idx + 1] = cg;
        data[idx + 2] = cb;
        data[idx + 3] = Math.round(alpha * 255);
      }
    }
    ctx.putImageData(img, 0, 0);
  }

  const tex = new THREE.CanvasTexture(canvas);
  tex.needsUpdate = true;
  starTextureCache.set(hex, tex);
  return tex;
}

// Cache static 4-point JWST/Hubble optical diffraction spikes (for self & major project hubs ONLY)
const diffractionTextureCache = new Map<string, THREE.CanvasTexture>();

export function getDiffractionSpikeTexture(hex: string): THREE.CanvasTexture {
  const cached = diffractionTextureCache.get(hex);
  if (cached) return cached;

  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    const c = size / 2;
    const drawRay = (x1: number, y1: number, x2: number, y2: number) => {
      const grad = ctx.createLinearGradient(x1, y1, x2, y2);
      grad.addColorStop(0, "rgba(255,255,255,0.85)");
      grad.addColorStop(0.28, `${hex}88`);
      grad.addColorStop(1, "rgba(0,0,0,0)");
      ctx.strokeStyle = grad;
      ctx.lineWidth = 1.1;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
    };
    drawRay(c, c, c, 6);
    drawRay(c, c, c, size - 6);
    drawRay(c, c, 6, c);
    drawRay(c, c, size - 6, c);
  }

  const tex = new THREE.CanvasTexture(canvas);
  tex.needsUpdate = true;
  diffractionTextureCache.set(hex, tex);
  return tex;
}

// Static optical target reticle ([ ] four delicate corner brackets) for the selected star
let cachedReticleTexture: THREE.CanvasTexture | null = null;

export function getTargetReticleTexture(): THREE.CanvasTexture {
  if (cachedReticleTexture) return cachedReticleTexture;
  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (ctx) {
    ctx.strokeStyle = "rgba(236, 242, 250, 0.82)";
    ctx.lineWidth = 2.2;
    const pad = 42;
    const len = 34;
    const corners: Array<[number, number, number, number]> = [
      [pad, pad, 1, 1],
      [size - pad, pad, -1, 1],
      [pad, size - pad, 1, -1],
      [size - pad, size - pad, -1, -1],
    ];
    for (const [x, y, dx, dy] of corners) {
      ctx.beginPath();
      ctx.moveTo(x, y + dy * len);
      ctx.lineTo(x, y);
      ctx.lineTo(x + dx * len, y);
      ctx.stroke();
    }
  }
  const tex = new THREE.CanvasTexture(canvas);
  tex.needsUpdate = true;
  cachedReticleTexture = tex;
  return tex;
}

// High-DPI (4x) cartographic text sprite — soft radial shadow, zero rectangular boxes
export function makeCartographicLabel(
  text: string,
  options: {
    color?: string;
    mono?: boolean;
    uppercase?: boolean;
    scale?: number;
    opacity?: number;
    letterSpacing?: boolean;
  } = {}
): THREE.Sprite {
  const {
    color = "#eceef2",
    mono = false,
    uppercase = false,
    scale = 7.5,
    opacity = 0.9,
    letterSpacing = false,
  } = options;

  let label = text.length > 36 ? `${text.slice(0, 34)}…` : text;
  if (uppercase) label = label.toUpperCase();
  if (letterSpacing) label = label.split("").join("\u200A");

  const canvas = document.createElement("canvas");
  canvas.width = 1024;
  canvas.height = 128;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    ctx.font = mono
      ? '500 34px "IBM Plex Mono", "JetBrains Mono", ui-monospace, monospace'
      : '500 38px "Inter", "IBM Plex Sans", system-ui, sans-serif';
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";

    // Soft radial optical backdrop shadow (no hard box)
    ctx.shadowColor = "rgba(2, 3, 6, 0.96)";
    ctx.shadowBlur = 18;
    ctx.shadowOffsetX = 0;
    ctx.shadowOffsetY = 0;
    ctx.fillStyle = color;
    ctx.fillText(label, 512, 64);
    // Second crisp pass for razor-sharp glyphs
    ctx.shadowBlur = 4;
    ctx.fillText(label, 512, 64);
  }

  const tex = new THREE.CanvasTexture(canvas);
  tex.minFilter = THREE.LinearFilter;
  const mat = new THREE.SpriteMaterial({
    map: tex,
    transparent: true,
    depthWrite: false,
    opacity,
  });
  const sprite = new THREE.Sprite(mat);
  sprite.scale.set(scale * 5.2, scale * 0.65, 1);
  return sprite;
}

// Realistic 6,000-star deep-field skybox with galactic plane concentration & power-law magnitudes
export function createGalacticStarfield(): THREE.Points {
  const count = 6000;
  const positions = new Float32Array(count * 3);
  const colors = new Float32Array(count * 3);

  // Realistic B/A/G/K star tints
  const starTints = [
    new THREE.Color("#cfe3ff"),
    new THREE.Color("#f2f5fa"),
    new THREE.Color("#fff3dc"),
    new THREE.Color("#f3d79e"),
    new THREE.Color("#e0ae78"),
  ];

  // Tilted galactic plane rotation (~32 deg around X, ~18 deg around Z)
  const tilt = new THREE.Euler(0.56, 0.0, 0.31);
  const v = new THREE.Vector3();

  // Deterministic PRNG so the skybox is calm and reproducible
  let seed = 42197;
  const rand = () => {
    seed = (seed * 1664525 + 1013904223) >>> 0;
    return seed / 4294967296;
  };
  const randGauss = () => {
    const u1 = Math.max(1e-6, rand());
    const u2 = rand();
    return Math.sqrt(-2 * Math.log(u1)) * Math.cos(2 * Math.PI * u2);
  };

  for (let i = 0; i < count; i++) {
    const r = 900 + rand() * 1600;
    const isGalactic = i < count * 0.55;

    if (isGalactic) {
      const lon = rand() * Math.PI * 2;
      const lat = Math.max(-1.2, Math.min(1.2, randGauss() * 0.19));
      v.set(
        r * Math.cos(lat) * Math.cos(lon),
        r * Math.sin(lat),
        r * Math.cos(lat) * Math.sin(lon)
      );
      v.applyEuler(tilt);
    } else {
      const theta = rand() * Math.PI * 2;
      const phi = Math.acos(2 * rand() - 1);
      v.set(
        r * Math.sin(phi) * Math.cos(theta),
        r * Math.sin(phi) * Math.sin(theta),
        r * Math.cos(phi)
      );
    }

    positions[i * 3] = v.x;
    positions[i * 3 + 1] = v.y;
    positions[i * 3 + 2] = v.z;

    // Power-law apparent magnitude: 88% ultra-dim dust, 10% mid-field, 2% crisp brighter stars
    const magRoll = rand();
    const brightness =
      magRoll < 0.88
        ? 0.1 + rand() * 0.14
        : magRoll < 0.98
        ? 0.28 + rand() * 0.17
        : 0.55 + rand() * 0.17;

    const tint = starTints[Math.floor(rand() * starTints.length)];
    colors[i * 3] = tint.r * brightness;
    colors[i * 3 + 1] = tint.g * brightness;
    colors[i * 3 + 2] = tint.b * brightness;
  }

  const geom = new THREE.BufferGeometry();
  geom.setAttribute("position", new THREE.BufferAttribute(positions, 3));
  geom.setAttribute("color", new THREE.BufferAttribute(colors, 3));

  const mat = new THREE.PointsMaterial({
    size: 1.85,
    sizeAttenuation: true,
    vertexColors: true,
    transparent: true,
    opacity: 0.92,
    depthWrite: false,
  });

  const points = new THREE.Points(geom, mat);
  points.frustumCulled = false;
  return points;
}

// Optical-bench hairline coordinate axes for Semantic XYZ mode
export function createOpticalBenchAxes(): THREE.Group {
  const group = new THREE.Group();
  const extent = 200;
  const axes: Array<[THREE.Vector3, THREE.Vector3, string]> = [
    [new THREE.Vector3(-extent, 0, 0), new THREE.Vector3(extent, 0, 0), "X"],
    [new THREE.Vector3(0, -extent, 0), new THREE.Vector3(0, extent, 0), "Y"],
    [new THREE.Vector3(0, 0, -extent), new THREE.Vector3(0, 0, extent), "Z"],
  ];

  const lineMat = new THREE.LineBasicMaterial({
    color: "#ffffff",
    transparent: true,
    opacity: 0.12,
  });

  for (const [start, end, name] of axes) {
    const geom = new THREE.BufferGeometry().setFromPoints([start, end]);
    group.add(new THREE.Line(geom, lineMat));
    const tick = makeCartographicLabel(name, {
      color: "#8b93a3",
      mono: true,
      scale: 4.5,
      opacity: 0.55,
    });
    tick.position.copy(end.clone().multiplyScalar(1.06));
    group.add(tick);
  }

  return group;
}

export function toRoman(num: number): string {
  const pairs: Array<[number, string]> = [
    [10, "X"],
    [9, "IX"],
    [5, "V"],
    [4, "IV"],
    [1, "I"],
  ];
  let n = Math.max(1, Math.min(20, num));
  let out = "";
  for (const [val, sym] of pairs) {
    while (n >= val) {
      out += sym;
      n -= val;
    }
  }
  return out;
}

// ------------------------------------------------------------------
// Phase 7.1: Solar-System 3-Tier Celestial Optics (Sun -> Projects -> Satellites)
// ------------------------------------------------------------------

export const PROJECT_STELLAR_PALETTE: string[] = [
  "#8cc8ff", // Radiant Glacial Blue (IRIS)
  "#7de2d1", // Luminous Emerald-Teal
  "#c8a8ff", // Spectral Lavender
  "#f2a699", // Pale Rose-Coral
  "#a6d8f5", // Cool Silver-Cyan
  "#f2d398", // Warm Ivory-Amber
];

export function getProjectStellarColor(projectKey: string): string {
  const key = (projectKey || "").toLowerCase();
  if (key === "project:iris") return PROJECT_STELLAR_PALETTE[0];
  let h = 2166136261;
  for (let i = 0; i < key.length; i++) {
    h ^= key.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  // Keep index 0 reserved for project:iris so sibling projects always contrast distinctly
  const idx = 1 + ((h >>> 0) % (PROJECT_STELLAR_PALETTE.length - 1));
  return PROJECT_STELLAR_PALETTE[idx];
}

export function tintTowardWhite(hex: string, factor = 0.35): string {
  const [r, g, b] = hexToRgb(hex);
  const nr = Math.round(r + (255 - r) * factor);
  const ng = Math.round(g + (255 - g) * factor);
  const nb = Math.round(b + (255 - b) * factor);
  return `#${((1 << 24) + (nr << 16) + (ng << 8) + nb).toString(16).slice(1)}`;
}

// Static procedural granulated solar photosphere texture for Kirtan (Tier 0 Sun)
let cachedSunSurfaceTexture: THREE.CanvasTexture | null = null;

export function getSolarPhotosphereTexture(): THREE.CanvasTexture {
  if (cachedSunSurfaceTexture) return cachedSunSurfaceTexture;
  const width = 256;
  const height = 128;
  const canvas = document.createElement("canvas");
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext("2d");

  if (ctx) {
    const img = ctx.createImageData(width, height);
    const data = img.data;
    for (let y = 0; y < height; y++) {
      const v = y / height;
      const latFactor = Math.sin(v * Math.PI); // subtle limb darkening near poles
      for (let x = 0; x < width; x++) {
        const u = x / width;
        // Multi-octave deterministic solar granulation
        const n1 = Math.sin(u * Math.PI * 14 + Math.cos(v * Math.PI * 9) * 1.4);
        const n2 = Math.cos(u * Math.PI * 28 - v * Math.PI * 18) * 0.5;
        const n3 = Math.sin((u + v) * Math.PI * 46) * 0.25;
        const gran = Math.max(0, Math.min(1, 0.52 + (n1 + n2 + n3) * 0.2));
        const heat = Math.max(0, Math.min(1, gran * (0.72 + 0.28 * latFactor)));

        // Blend warm amber limb (#e69b3a) -> golden photosphere (#ffd27d) -> incandescent (#fffdf5)
        const r = Math.round(230 + (255 - 230) * heat);
        const g = Math.round(155 + (250 - 155) * heat);
        const b = Math.round(58 + (235 - 58) * Math.pow(heat, 1.8));
        const idx = (y * width + x) * 4;
        data[idx] = r;
        data[idx + 1] = g;
        data[idx + 2] = b;
        data[idx + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);
  }

  const tex = new THREE.CanvasTexture(canvas);
  tex.wrapS = THREE.RepeatWrapping;
  tex.wrapT = THREE.ClampToEdgeWrapping;
  tex.needsUpdate = true;
  cachedSunSurfaceTexture = tex;
  return tex;
}

// Soft golden-amber solar corona sprite fading cleanly to alpha = 0
let cachedSunCoronaTexture: THREE.CanvasTexture | null = null;

export function getSolarCoronaTexture(): THREE.CanvasTexture {
  if (cachedSunCoronaTexture) return cachedSunCoronaTexture;
  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (ctx) {
    const c = size / 2;
    const grad = ctx.createRadialGradient(c, c, c * 0.16, c, c, c * 0.96);
    grad.addColorStop(0.0, "rgba(255, 253, 245, 0.95)");
    grad.addColorStop(0.22, "rgba(255, 210, 125, 0.68)");
    grad.addColorStop(0.52, "rgba(230, 155, 58, 0.22)");
    grad.addColorStop(0.8, "rgba(210, 125, 38, 0.05)");
    grad.addColorStop(1.0, "rgba(0, 0, 0, 0.0)");
    ctx.fillStyle = grad;
    ctx.fillRect(0, 0, size, size);
  }
  const tex = new THREE.CanvasTexture(canvas);
  tex.needsUpdate = true;
  cachedSunCoronaTexture = tex;
  return tex;
}

export function hexToRgba(hex: string, alpha: number): string {
  const [r, g, b] = hexToRgb(hex);
  return `rgba(${r}, ${g}, ${b}, ${alpha})`;
}

// Static dashed orbital ring texture for tentative / unfinalized stars
const dashedRingCache = new Map<string, THREE.CanvasTexture>();

export function getDashedRingTexture(hex = "#d6c49a"): THREE.CanvasTexture {
  const cached = dashedRingCache.get(hex);
  if (cached) return cached;
  const size = 256;
  const canvas = document.createElement("canvas");
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  if (ctx) {
    const c = size / 2;
    const r = c - 14;
    ctx.strokeStyle = hex;
    ctx.lineWidth = 3.2;
    ctx.setLineDash([12, 10]);
    ctx.beginPath();
    ctx.arc(c, c, r, 0, Math.PI * 2);
    ctx.stroke();
  }
  const tex = new THREE.CanvasTexture(canvas);
  tex.needsUpdate = true;
  dashedRingCache.set(hex, tex);
  return tex;
}

