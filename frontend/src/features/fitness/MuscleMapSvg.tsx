/**
 * Original 16-Muscle Front & Back Anatomical SVG Map.
 *
 * Supports:
 * - `variant="full"`: Interactive 3-mode explorer (Balance, Fatigue, Strength) with side detail card.
 * - `variant="mini"`: Compact ~64px thumbnail highlighting primary & secondary target muscles.
 */

import { useMemo, useState } from "react";
import {
  MUSCLE_LABELS,
  type CanonicalMuscle,
  type FitnessExercise,
  type MuscleMapMode,
  type MuscleMapResponse,
} from "@/api/fitness";
import { cn } from "@/lib/format";

interface MuscleRegion {
  muscle: CanonicalMuscle;
  paths: string[];
}

// ---------------------------------------------------------------------------
// Original Front Figure Paths (viewBox 0 0 180 340, centered at x=90)
// ---------------------------------------------------------------------------
const FRONT_REGIONS: MuscleRegion[] = [
  {
    muscle: "chest",
    paths: [
      "M 63 82 C 68 77 82 77 88 83 L 88 106 C 78 109 66 105 61 97 Z",
      "M 117 82 C 112 77 98 77 92 83 L 92 106 C 102 109 114 105 119 97 Z",
    ],
  },
  {
    muscle: "front_delts",
    paths: [
      "M 52 78 C 56 73 63 75 63 83 L 58 96 C 52 94 49 87 52 78 Z",
      "M 128 78 C 124 73 117 75 117 83 L 122 96 C 128 94 131 87 128 78 Z",
    ],
  },
  {
    muscle: "side_delts",
    paths: [
      "M 43 84 C 44 77 49 75 52 78 L 51 98 C 45 97 42 91 43 84 Z",
      "M 137 84 C 136 77 131 75 128 78 L 129 98 C 135 97 138 91 137 84 Z",
    ],
  },
  {
    muscle: "biceps",
    paths: [
      "M 45 100 L 57 100 L 54 132 L 43 130 C 41 120 42 109 45 100 Z",
      "M 135 100 L 123 100 L 126 132 L 137 130 C 139 120 138 109 135 100 Z",
    ],
  },
  {
    muscle: "forearms",
    paths: [
      "M 42 135 L 53 136 L 46 174 L 36 171 C 36 158 38 145 42 135 Z",
      "M 138 135 L 127 136 L 134 174 L 144 171 C 144 158 142 145 138 135 Z",
    ],
  },
  {
    muscle: "abs",
    paths: [
      "M 76 110 L 88 110 L 88 124 L 77 124 Z",
      "M 92 110 L 104 110 L 103 124 L 92 124 Z",
      "M 77 127 L 88 127 L 88 142 L 78 142 Z",
      "M 92 127 L 103 127 L 102 142 L 92 142 Z",
      "M 78 145 L 88 145 L 88 164 L 81 161 Z",
      "M 92 145 L 102 145 L 99 161 L 92 164 Z",
    ],
  },
  {
    muscle: "obliques",
    paths: [
      "M 64 106 L 74 110 L 76 158 L 65 153 C 62 138 62 120 64 106 Z",
      "M 116 106 L 106 110 L 104 158 L 115 153 C 118 138 118 120 116 106 Z",
    ],
  },
  {
    muscle: "quads",
    paths: [
      "M 64 174 L 86 178 L 83 246 L 67 244 C 61 222 60 196 64 174 Z",
      "M 116 174 L 94 178 L 97 246 L 113 244 C 119 222 120 196 116 174 Z",
    ],
  },
  {
    muscle: "calves",
    paths: [
      "M 67 258 L 81 258 L 78 308 L 69 308 C 65 292 64 274 67 258 Z",
      "M 113 258 L 99 258 L 102 308 L 111 308 C 115 292 116 274 113 258 Z",
    ],
  },
];

// ---------------------------------------------------------------------------
// Original Back Figure Paths (viewBox 0 0 180 340, centered at x=90)
// ---------------------------------------------------------------------------
const BACK_REGIONS: MuscleRegion[] = [
  {
    muscle: "upper_back",
    paths: [
      "M 76 66 L 104 66 L 114 82 L 105 108 L 90 116 L 75 108 L 66 82 Z",
    ],
  },
  {
    muscle: "rear_delts",
    paths: [
      "M 45 81 C 49 75 61 75 65 82 L 61 98 C 52 98 44 92 45 81 Z",
      "M 135 81 C 131 75 119 75 115 82 L 119 98 C 128 98 136 92 135 81 Z",
    ],
  },
  {
    muscle: "lats",
    paths: [
      "M 62 100 L 75 110 L 86 122 L 78 144 L 65 138 C 60 125 59 112 62 100 Z",
      "M 118 100 L 105 110 L 94 122 L 102 144 L 115 138 C 120 125 121 112 118 100 Z",
    ],
  },
  {
    muscle: "lower_back",
    paths: [
      "M 78 136 L 102 136 L 105 164 L 90 168 L 75 164 Z",
    ],
  },
  {
    muscle: "triceps",
    paths: [
      "M 44 100 L 58 100 L 55 134 L 42 132 C 41 120 41 110 44 100 Z",
      "M 136 100 L 122 100 L 125 134 L 138 132 C 139 120 139 110 136 100 Z",
    ],
  },
  {
    muscle: "forearms",
    paths: [
      "M 41 136 L 53 137 L 46 174 L 36 171 Z",
      "M 139 136 L 127 137 L 134 174 L 144 171 Z",
    ],
  },
  {
    muscle: "glutes",
    paths: [
      "M 65 168 L 89 170 L 89 201 C 78 205 66 201 63 189 Z",
      "M 115 168 L 91 170 L 91 201 C 102 205 114 201 117 189 Z",
    ],
  },
  {
    muscle: "hamstrings",
    paths: [
      "M 65 204 L 87 205 L 84 248 L 67 246 C 63 232 63 217 65 204 Z",
      "M 115 204 L 93 205 L 96 248 L 113 246 C 117 232 117 217 115 204 Z",
    ],
  },
  {
    muscle: "calves",
    paths: [
      "M 67 256 L 83 256 L 80 307 L 69 307 C 64 291 64 273 67 256 Z",
      "M 113 256 L 97 256 L 100 307 L 111 307 C 116 291 116 273 113 256 Z",
    ],
  },
];

// Neutral body frame shared by Front and Back views
function BodySilhouette() {
  return (
    <g fill="#161b23" stroke="#2c3544" strokeWidth="1.2">
      {/* Head & neck */}
      <ellipse cx="90" cy="34" rx="15" ry="18" />
      <path d="M 81 51 L 99 51 L 103 65 L 77 65 Z" />
      {/* Torso & pelvis base */}
      <path d="M 60 68 L 120 68 L 125 95 L 117 166 L 120 198 L 60 198 L 63 166 L 55 95 Z" />
      {/* Arms & hands */}
      <path d="M 55 76 L 42 84 L 35 174 L 30 194 L 38 196 L 47 174 L 58 106 Z" />
      <path d="M 125 76 L 138 84 L 145 174 L 150 194 L 142 196 L 133 174 L 122 106 Z" />
      {/* Legs & feet */}
      <path d="M 62 196 L 88 196 L 83 310 L 85 324 L 64 324 L 68 308 Z" />
      <path d="M 118 196 L 92 196 L 97 310 L 95 324 L 116 324 L 112 308 Z" />
    </g>
  );
}

// ---------------------------------------------------------------------------
// Restrained Matte Functional Color Scales (Zero Neon Glows)
// ---------------------------------------------------------------------------

function fillForFullMode(
  muscle: CanonicalMuscle,
  mode: MuscleMapMode,
  data?: MuscleMapResponse,
): string {
  if (!data) return "#242b36";
  if (mode === "balance") {
    const m = data.modes.balance[muscle];
    if (!m || m.effective_sets <= 0) return "#232a35";
    if (m.status === "undertrained") return "#244d56";
    if (m.status === "balanced") return "#29856d";
    return "#34a87d";
  }
  if (mode === "fatigue") {
    const m = data.modes.fatigue[muscle];
    if (!m || m.score < 0.12) return "#232a35";
    if (m.status === "fresh") return "#2d4047";
    if (m.status === "recovering") return "#b87a24";
    return "#b6454e";
  }
  // strength
  const m = data.modes.strength[muscle];
  if (!m || m.trend === "overdue") return "#222934";
  if (m.trend === "maintaining") return "#355a85";
  return "#4b83c4";
}

function statusPillClasses(mode: MuscleMapMode, status: string): string {
  if (mode === "balance") {
    if (status === "undertrained") return "border-amber-500/30 bg-amber-500/10 text-amber-400";
    if (status === "balanced") return "border-emerald-500/30 bg-emerald-500/10 text-emerald-400";
    return "border-teal-500/30 bg-teal-500/10 text-teal-300";
  }
  if (mode === "fatigue") {
    if (status === "fatigued") return "border-rose-500/30 bg-rose-500/10 text-rose-400";
    if (status === "recovering") return "border-amber-500/30 bg-amber-500/10 text-amber-400";
    return "border-ops-line-bright bg-ops-raised text-ink-dim";
  }
  if (status === "improving") return "border-sky-500/30 bg-sky-500/10 text-sky-400";
  if (status === "maintaining") return "border-ops-line-bright bg-ops-raised text-ink-dim";
  return "border-ops-line bg-ops-void text-ink-faint";
}

// ---------------------------------------------------------------------------
// Component Props & Export
// ---------------------------------------------------------------------------

export interface MuscleMapSvgProps {
  variant?: "full" | "mini";
  /** Full mode props */
  data?: MuscleMapResponse;
  mode?: MuscleMapMode;
  onModeChange?: (mode: MuscleMapMode) => void;
  selectedMuscle?: CanonicalMuscle | null;
  onSelectMuscle?: (muscle: CanonicalMuscle) => void;
  catalogExercises?: FitnessExercise[];
  /** Mini mode props */
  primaryMuscles?: CanonicalMuscle[];
  secondaryMuscles?: CanonicalMuscle[];
  className?: string;
}

export function MuscleMapSvg({
  variant = "full",
  data,
  mode: controlledMode,
  onModeChange,
  selectedMuscle: controlledSelected,
  onSelectMuscle,
  catalogExercises = [],
  primaryMuscles = [],
  secondaryMuscles = [],
  className,
}: MuscleMapSvgProps) {
  const [internalMode, setInternalMode] = useState<MuscleMapMode>("balance");
  const [hoveredMuscle, setHoveredMuscle] = useState<CanonicalMuscle | null>(null);
  const [internalSelected, setInternalSelected] = useState<CanonicalMuscle>("chest");

  const mode = controlledMode ?? internalMode;
  const setMode = (next: MuscleMapMode) => {
    setInternalMode(next);
    onModeChange?.(next);
  };

  const activeMuscle = hoveredMuscle ?? controlledSelected ?? internalSelected;

  const primarySet = useMemo(() => new Set(primaryMuscles), [primaryMuscles]);
  const secondarySet = useMemo(() => new Set(secondaryMuscles), [secondaryMuscles]);

  const exercisesForMuscle = useMemo(() => {
    if (variant !== "full" || !activeMuscle || catalogExercises.length === 0) return [];
    return catalogExercises
      .filter((e) => e.primary_muscles.includes(activeMuscle))
      .slice(0, 4);
  }, [variant, activeMuscle, catalogExercises]);

  const getFill = (muscle: CanonicalMuscle): string => {
    if (variant === "mini") {
      if (primarySet.has(muscle)) return "#38bdf8";
      if (secondarySet.has(muscle)) return "#2a5772";
      return "#242b36";
    }
    return fillForFullMode(muscle, mode, data);
  };

  const handleMuscleClick = (muscle: CanonicalMuscle) => {
    setInternalSelected(muscle);
    onSelectMuscle?.(muscle);
  };

  // --- MINI THUMBNAIL VARIANT (~64px tall, zero hover clutter) ---
  if (variant === "mini") {
    return (
      <div
        className={cn(
          "inline-flex items-center gap-1 rounded-xl border border-ops-line/80 bg-ops-void/80 px-1.5 py-1 shrink-0",
          className,
        )}
        aria-label="Targeted muscles preview"
      >
        {[FRONT_REGIONS, BACK_REGIONS].map((regions, figIdx) => (
          <svg
            key={figIdx}
            viewBox="18 12 144 318"
            className="h-14 w-7 select-none"
            role="img"
            aria-hidden="true"
          >
            <BodySilhouette />
            {regions.map((region) => (
              <g key={region.muscle}>
                {region.paths.map((d, idx) => (
                  <path
                    key={idx}
                    d={d}
                    fill={getFill(region.muscle)}
                    stroke="#11161d"
                    strokeWidth="0.9"
                  />
                ))}
              </g>
            ))}
          </svg>
        ))}
      </div>
    );
  }

  // --- FULL INTERACTIVE 3-MODE VARIANT ---
  const bal = data?.modes.balance[activeMuscle];
  const fat = data?.modes.fatigue[activeMuscle];
  const str = data?.modes.strength[activeMuscle];

  const activeStatus =
    mode === "balance"
      ? bal?.status ?? "undertrained"
      : mode === "fatigue"
        ? fat?.status ?? "fresh"
        : str?.trend ?? "overdue";

  return (
    <div
      className={cn(
        "rounded-2xl border border-ops-line bg-ops-panel p-4 md:p-5 space-y-4",
        className,
      )}
    >
      {/* Header + 3-mode switch */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold text-ink">16-Muscle Anatomical Map</h3>
          <p className="text-xs text-ink-faint">
            Click or hover any muscle to inspect balance, recovery, and strength progression.
          </p>
        </div>

        <div className="inline-flex rounded-xl border border-ops-line bg-ops-void p-0.5">
          {(
            [
              ["balance", "Balance"],
              ["fatigue", "Fatigue"],
              ["strength", "Strength"],
            ] as const
          ).map(([key, label]) => (
            <button
              key={key}
              type="button"
              onClick={() => setMode(key)}
              className={cn(
                "rounded-lg px-2.5 py-1 text-xs font-medium transition cursor-pointer",
                mode === key
                  ? "bg-ops-raised text-ink border border-ops-line-bright shadow-2xs"
                  : "text-ink-faint hover:text-ink",
              )}
            >
              {label}
            </button>
          ))}
        </div>
      </div>

      {/* Main Split: Front + Back SVG figures | Detail Inspector */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-5 items-start">
        {/* Dual SVG Canvas */}
        <div className="lg:col-span-7 rounded-xl border border-ops-line/70 bg-ops-void/70 p-4">
          <div className="grid grid-cols-2 gap-3 max-w-md mx-auto">
            {(
              [
                ["Front", FRONT_REGIONS],
                ["Back", BACK_REGIONS],
              ] as const
            ).map(([label, regions]) => (
              <div key={label} className="flex flex-col items-center">
                <span className="text-[10px] font-semibold uppercase tracking-wider text-ink-faint mb-1.5">
                  {label}
                </span>
                <svg
                  viewBox="16 12 148 318"
                  className="w-full max-w-[168px] h-auto select-none"
                  role="img"
                  aria-label={`${label} muscle diagram`}
                >
                  <BodySilhouette />
                  {regions.map((region) => {
                    const isHighlighted = activeMuscle === region.muscle;
                    return (
                      <g
                        key={region.muscle}
                        onMouseEnter={() => setHoveredMuscle(region.muscle)}
                        onMouseLeave={() => setHoveredMuscle(null)}
                        onClick={() => handleMuscleClick(region.muscle)}
                        className="cursor-pointer transition-opacity"
                      >
                        <title>{MUSCLE_LABELS[region.muscle]}</title>
                        {region.paths.map((d, idx) => (
                          <path
                            key={idx}
                            d={d}
                            fill={getFill(region.muscle)}
                            stroke={isHighlighted ? "#e2e8f0" : "#11161d"}
                            strokeWidth={isHighlighted ? 1.8 : 0.9}
                          />
                        ))}
                      </g>
                    );
                  })}
                </svg>
              </div>
            ))}
          </div>

          {/* Mode Legend */}
          <div className="mt-3 pt-2.5 border-t border-ops-line/60 flex flex-wrap items-center justify-center gap-4 text-[11px] text-ink-faint">
            {mode === "balance" && (
              <>
                <LegendSwatch color="#232a35" label="Untrained" />
                <LegendSwatch color="#244d56" label="Undertrained" />
                <LegendSwatch color="#29856d" label="Balanced" />
                <LegendSwatch color="#34a87d" label="High Volume" />
              </>
            )}
            {mode === "fatigue" && (
              <>
                <LegendSwatch color="#232a35" label="Fresh" />
                <LegendSwatch color="#b87a24" label="Recovering" />
                <LegendSwatch color="#b6454e" label="Fatigued" />
              </>
            )}
            {mode === "strength" && (
              <>
                <LegendSwatch color="#222934" label="Overdue" />
                <LegendSwatch color="#355a85" label="Maintaining" />
                <LegendSwatch color="#4b83c4" label="Improving" />
              </>
            )}
          </div>
        </div>

        {/* Side Muscle Inspector Card */}
        <div className="lg:col-span-5 rounded-xl border border-ops-line bg-ops-void/80 p-4 space-y-4">
          <div className="flex items-center justify-between gap-2">
            <div>
              <span className="text-[10px] font-semibold uppercase tracking-wider text-ink-faint">
                Selected Muscle
              </span>
              <h4 className="text-base font-bold text-ink">{MUSCLE_LABELS[activeMuscle]}</h4>
            </div>
            <span
              className={cn(
                "rounded-full border px-2.5 py-0.5 text-[11px] font-semibold capitalize",
                statusPillClasses(mode, activeStatus),
              )}
            >
              {activeStatus.replace("_", " ")}
            </span>
          </div>

          {/* 3-Metric Breakdown */}
          <div className="space-y-3">
            {/* Balance */}
            <div className="space-y-1">
              <div className="flex items-center justify-between text-xs">
                <span className="text-ink-dim">Weekly Effective Sets</span>
                <span className="font-semibold tabular-nums text-ink">
                  {bal ? `${bal.effective_sets.toFixed(1)} / ${bal.target_sets.toFixed(0)} sets` : "0 / 10 sets"}
                </span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-ops-raised overflow-hidden">
                <div
                  className="h-full rounded-full bg-emerald-500/80 transition-all"
                  style={{ width: `${Math.min(100, Math.round((bal?.score ?? 0) * 100))}%` }}
                />
              </div>
            </div>

            {/* Fatigue */}
            <div className="space-y-1">
              <div className="flex items-center justify-between text-xs">
                <span className="text-ink-dim">
                  Fatigue ({fat ? `${fat.half_life_h}h half-life` : "recovery"})
                </span>
                <span className="font-semibold tabular-nums text-ink">
                  {fat ? `${Math.round(fat.score * 100)}%` : "0%"}
                  {fat?.hours_since_last != null ? ` · ${fat.hours_since_last}h ago` : ""}
                </span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-ops-raised overflow-hidden">
                <div
                  className={cn(
                    "h-full rounded-full transition-all",
                    (fat?.score ?? 0) >= 0.65
                      ? "bg-rose-500/80"
                      : (fat?.score ?? 0) >= 0.25
                        ? "bg-amber-500/80"
                        : "bg-slate-500/70",
                  )}
                  style={{ width: `${Math.min(100, Math.round((fat?.score ?? 0) * 100))}%` }}
                />
              </div>
            </div>

            {/* Strength */}
            <div className="grid grid-cols-2 gap-2 pt-1">
              <div className="rounded-lg border border-ops-line/70 bg-ops-panel p-2.5">
                <span className="text-[10px] uppercase tracking-wider text-ink-faint block">Best e1RM</span>
                <span className="text-sm font-semibold tabular-nums text-ink">
                  {str && str.best_e1rm > 0 ? `${str.best_e1rm} kg` : "—"}
                </span>
              </div>
              <div className="rounded-lg border border-ops-line/70 bg-ops-panel p-2.5">
                <span className="text-[10px] uppercase tracking-wider text-ink-faint block">Last Trained</span>
                <span className="text-sm font-semibold tabular-nums text-ink">
                  {str?.days_since_last_trained != null ? `${str.days_since_last_trained}d ago` : "Never"}
                </span>
              </div>
            </div>
          </div>

          {/* Top Exercises targeting this muscle */}
          {exercisesForMuscle.length > 0 && (
            <div className="pt-2 border-t border-ops-line/60 space-y-1.5">
              <span className="text-[10px] font-semibold uppercase tracking-wider text-ink-faint block">
                Top Exercises
              </span>
              <div className="flex flex-wrap gap-1.5">
                {exercisesForMuscle.map((ex) => (
                  <span
                    key={ex.slug}
                    className="rounded-lg border border-ops-line bg-ops-panel px-2 py-0.5 text-[11px] text-ink-dim"
                  >
                    {ex.name}
                  </span>
                ))}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}

function LegendSwatch({ color, label }: { color: string; label: string }) {
  return (
    <span className="inline-flex items-center gap-1.5">
      <span
        className="h-2.5 w-2.5 rounded-xs border border-ops-line-bright/60"
        style={{ backgroundColor: color }}
      />
      <span>{label}</span>
    </span>
  );
}
