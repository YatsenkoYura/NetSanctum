const fs = require("node:fs");
const path = require("node:path");

// Source of truth is the filesystem, but the committed CSS must stay
// canonical: git-ignored local modules and files are skipped, so a local
// build produces the same output as CI (which has no ignored trees at
// all). Removing a folder drops it from the scan automatically — no
// per-module exception list. Tests are excluded: they are not shipped
// templates and their assertions may name classes nothing renders.
const ignored = new Set();
if (fs.existsSync(".gitignore")) {
  for (const line of fs.readFileSync(".gitignore", "utf8").split("\n")) {
    const entry = line.trim();
    if (entry.startsWith("app/") && !entry.startsWith("!")) ignored.add(entry.replace(/\/$/, ""));
  }
}
const isIgnored = (p) => {
  const normalized = p.split(path.sep).join("/");
  for (const prefix of ignored) {
    if (normalized === prefix || normalized.startsWith(prefix + "/")) return true;
  }
  return false;
};
const content = [];
(function collect(dir) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (isIgnored(full)) continue;
    if (entry.isDirectory()) {
      if (entry.name !== "__pycache__") collect(full);
    } else if ((full.endsWith(".html") || full.endsWith(".py")) && !full.includes("/tests/")) {
      content.push(full);
    }
  }
})("app");

content.push("static/browser-runtime.js", "static/notifications.js", "static/search-palette.js");

// A colour as space-separated RGB channels in a --ns-* variable, so Tailwind's
// opacity modifiers (bg-zinc-900/55) keep working.
const channel = (name) => `rgb(var(--ns-${name}) / <alpha-value>)`;
const STEPS = [50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 950];
const scale = (name) => Object.fromEntries(STEPS.map((step) => [step, channel(`${name}-${step}`)]));

/** @type {import('tailwindcss').Config} */
module.exports = {
  content,
  safelist: [
    // Git-ignored local modules are not scanned yet still lean on these
    // label sizes from the shared stylesheet. Tracked templates use the
    // themed text-ui-* scale instead; these are kept until those move too.
    "text-[7px]",
    "text-[8px]",
    "text-[9px]",
    "text-[10px]",
    "text-[11px]",
    "hidden",
    "flex",
    "opacity-45",
    "sm:col-span-2",
    "lg:col-span-2",
    "border-red-500",
    "border-teal-400",
    "text-red-400",
    "text-red-500",
    "text-teal-400",
    "text-zinc-600",
    "hover:text-zinc-400",
    "border-zinc-800",
    "hover:border-zinc-700",
    "bg-zinc-900/55",
    "bg-black",
    "bg-emerald-950/40",
    "text-emerald-400",
    "border-emerald-800/80",
    "bg-amber-950/40",
    "text-amber-400",
    "border-amber-800/80",
    "border-amber-400",
    "bg-red-950/40",
    "border-red-800/80",
    "border-red-400",
    "bg-yellow-950/40",
    "text-yellow-400",
    "border-yellow-800/80",
    "border-purple-400",
    "text-purple-400",
    "border-blue-400",
    "text-blue-400",
    "border-green-400",
    "text-green-400",
    "bg-emerald-400",
    "bg-amber-400",
    "bg-red-500",
    "bg-rose-500",
    "text-emerald-500",
    "border-rose-400",
    "hover:bg-rose-400",
    "hover:text-black",
    "text-rose-400"
  ],
  // `uppercase` is re-declared below so a theme can switch it off.
  corePlugins: { textTransform: false },
  theme: {
    extend: {
      // Global themes. Every palette the interface is drawn in reads a CSS
      // variable, so a theme (static/themes/*.css, selected by data-theme on
      // <html>) restyles every template without touching its classes. The
      // brutal theme assigns exactly Tailwind's own values: with it active the
      // compiled output renders as it did before themes existed. Status colours
      // (red, emerald, amber, ...) stay fixed on purpose — they carry meaning.
      colors: {
        black: channel("black"),
        white: channel("white"),
        zinc: scale("zinc"),
        teal: scale("teal"),
        panel: channel("zinc-950"),
        surface: channel("zinc-900"),
        muted: channel("zinc-400"),
        accent: channel("teal-400"),
        line: channel("zinc-800")
      },
      fontFamily: {
        sans: "var(--ns-font-sans)",
        // What the interface sets in mono — labels, counters, badges. A theme
        // may set it in a proportional face.
        mono: "var(--ns-font-mono)",
        // What must stay monospaced in every theme: hashes, code, paths.
        code: "var(--ns-font-code)"
      },
      // The small sizes the interface uses for labels and metadata. A theme
      // that drops mono caps needs them larger to stay readable.
      fontSize: {
        "ui-7": "var(--ns-text-7)",
        "ui-8": "var(--ns-text-8)",
        "ui-9": "var(--ns-text-9)",
        "ui-10": "var(--ns-text-10)",
        "ui-11": "var(--ns-text-11)"
      },
      fontWeight: {
        black: "var(--ns-weight-black)"
      },
      letterSpacing: {
        wide: "var(--ns-tracking-wide)",
        wider: "var(--ns-tracking-wider)",
        widest: "var(--ns-tracking-widest)"
      },
      borderWidth: {
        2: "var(--ns-border-2)"
      },
      borderRadius: {
        none: "var(--ns-radius-none)"
      }
    }
  },
  plugins: [
    ({ addUtilities }) => {
      addUtilities({
        ".uppercase": { "text-transform": "var(--ns-uppercase)" },
        ".lowercase": { "text-transform": "lowercase" },
        ".capitalize": { "text-transform": "capitalize" },
        ".normal-case": { "text-transform": "none" }
      });
    }
  ]
};
