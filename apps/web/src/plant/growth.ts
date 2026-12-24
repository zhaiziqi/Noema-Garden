/**
 * Growth reveal schedule (visual, not botanical simulation).
 * Seed → Stem → Branches → Leaves → Flowers over ~3–6s.
 * Stages are sequential so structure reads as growing, not fading in.
 */

export type GrowthStages = {
  /** Overall 0..1 */
  t: number;
  stem: number;
  branches: number;
  leaves: number;
  flowers: number;
};

function clamp01(v: number): number {
  if (!Number.isFinite(v)) return 0;
  return Math.min(1, Math.max(0, v));
}

function smoothstep(edge0: number, edge1: number, x: number): number {
  const t = clamp01((x - edge0) / (edge1 - edge0));
  return t * t * (3 - 2 * t);
}

/** Duration in seconds from genome.growthSpeed (0→3.2s, 1→6.2s). */
export function growthDuration(growthSpeed: number): number {
  return 3.2 + clamp01(growthSpeed) * 3;
}

export function evaluateGrowth(elapsedSec: number, durationSec: number): GrowthStages {
  const t = clamp01(elapsedSec / Math.max(0.001, durationSec));

  return {
    t,
    stem: smoothstep(0.0, 0.2, t),
    branches: clamp01((t - 0.2) / 0.3),
    leaves: smoothstep(0.5, 0.78, t),
    flowers: smoothstep(0.66, 0.98, t),
  };
}

/** Branch depth visibility: trunk first, tips later — with length-like ease. */
export function branchReveal(depth: number, maxDepth: number, stages: GrowthStages): number {
  if (depth <= 0) return stages.stem;
  // A child starts at the tip of its parent. That tip must be in place first.
  const progress = stages.branches * Math.max(1, maxDepth) - (depth - 1);
  return smoothstep(0, 1, progress);
}

/** Earlier SQLite dates had UTC values but no zone suffix. */
export function plantTimestamp(iso: string): number {
  const zoned = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso);
  return Date.parse(zoned ? iso : iso + "Z");
}

export function ageSeconds(createdAt: string, now = Date.now()): number {
  const t = plantTimestamp(createdAt);
  if (Number.isNaN(t)) return Number.POSITIVE_INFINITY;
  return Math.max(0, (now - t) / 1000);
}
