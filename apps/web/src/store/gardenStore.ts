import { create } from "zustand";
import { clampGenome, type PlantGenomeV1 } from "@noema/genome";
import {
  deletePlant,
  fetchPlants,
  interpretThought,
  plantThought,
  relayoutPlants,
  type NeuralAesthetic,
  type PlantRecord,
} from "../api/client";
import { ageSeconds, growthDuration } from "../plant/growth";
import { layoutLabel } from "../garden/layout";

export type PlantPhase = "idle" | "reading" | "placing";

export type GardenPlant = PlantRecord & {
  /** Resume or play growth; paired with initialElapsedSec. */
  animateGrowth: boolean;
  /** Seconds already elapsed since created_at (wall clock). */
  initialElapsedSec: number;
};

type GardenStore = {
  plants: GardenPlant[];
  selectedId: number | null;
  loading: boolean;
  planting: boolean;
  plantPhase: PlantPhase;
  removing: boolean;
  error: string | null;
  statusLine: string | null;
  hydrated: boolean;
  loadGarden: () => Promise<void>;
  plantAThought: (thought: string) => Promise<GardenPlant | null>;
  cancelPlanting: () => void;
  removePlant: (id: number) => Promise<boolean>;
  rearrangeGarden: () => Promise<void>;
  selectPlant: (id: number | null) => void;
  clearStatus: () => void;
  setPlantNeural: (id: number, neural: NeuralAesthetic | null) => void;
  refreshGarden: () => Promise<void>;
};

let plantAbort: AbortController | null = null;

function normalize(
  record: PlantRecord,
  options?: { fresh?: boolean },
): GardenPlant {
  const genome = clampGenome(record.genome as PlantGenomeV1);
  const duration = growthDuration(genome.growthSpeed);
  if (options?.fresh) {
    return {
      ...record,
      genome,
      animateGrowth: true,
      initialElapsedSec: 0,
    };
  }
  const age = ageSeconds(record.created_at);
  if (age < duration) {
    return {
      ...record,
      genome,
      animateGrowth: true,
      initialElapsedSec: age,
    };
  }
  return {
    ...record,
    genome,
    animateGrowth: false,
    initialElapsedSec: duration,
  };
}

function mergeGardenRows(
  existing: GardenPlant[],
  rows: PlantRecord[],
  options?: { freshId?: number },
): GardenPlant[] {
  const byId = new Map(existing.map((p) => [p.id, p]));
  return rows.map((row) => {
    if (options?.freshId != null && row.id === options.freshId) {
      return normalize(row, { fresh: true });
    }
    const prev = byId.get(row.id);
    if (!prev || prev.recovered_fields?.join() !== row.recovered_fields?.join()) {
      return normalize(row);
    }
    // Keep genome + growth clocks; only patch fields that move when the
    // garden changes — position from relayout, rank from a new neighbour.
    const samePos =
      prev.position.x === row.position.x && prev.position.z === row.position.z;
    const sameRank =
      prev.aesthetic?.score === row.aesthetic?.score &&
      prev.aesthetic?.rank === row.aesthetic?.rank &&
      prev.aesthetic?.total === row.aesthetic?.total;
    const sameNeural =
      prev.neural?.version === row.neural?.version &&
      prev.neural?.raw === row.neural?.raw &&
      prev.neural?.score === row.neural?.score &&
      prev.neural?.rank === row.neural?.rank &&
      prev.neural?.total === row.neural?.total;
    if (samePos && sameRank && sameNeural && prev.layout_mode === row.layout_mode) return prev;
    return {
      ...prev,
      position: row.position,
      layout_mode: row.layout_mode,
      aesthetic: row.aesthetic,
      neural: row.neural,
    };
  });
}

export const useGardenStore = create<GardenStore>((set, get) => ({
  plants: [],
  selectedId: null,
  loading: false,
  planting: false,
  plantPhase: "idle",
  removing: false,
  error: null,
  statusLine: null,
  hydrated: false,

  loadGarden: async () => {
    if (get().loading || get().planting || get().removing) return;
    set({ loading: true, error: null });
    try {
      const rows = await fetchPlants();
      set({
        plants: rows.map((row) => normalize(row)),
        loading: false,
        hydrated: true,
      });
    } catch (err) {
      set({
        loading: false,
        hydrated: true,
        error: err instanceof Error ? err.message : "Failed to load garden",
      });
    }
  },

  plantAThought: async (thought: string) => {
    const text = thought.trim();
    if (!text || get().planting || get().loading || get().removing) return null;

    plantAbort?.abort();
    const controller = new AbortController();
    plantAbort = controller;

    set({
      planting: true,
      plantPhase: "reading",
      error: null,
      statusLine: "正在读懂这句话…",
    });
    const started = performance.now();

    try {
      const interpreted = await interpretThought(text, controller.signal);
      if (controller.signal.aborted) return null;

      set({ plantPhase: "placing", statusLine: "在园里找位置…" });
      const record = await plantThought(
        {
          thought: interpreted.thought,
          traits: interpreted.traits,
          genome: interpreted.genome,
          seed: interpreted.seed,
          source: interpreted.source,
          model: interpreted.model,
          embedding: interpreted.embedding ?? null,
          embedding_model: interpreted.embedding_model,
          message: interpreted.message,
        },
        controller.signal,
      );
      if (controller.signal.aborted) return null;

      // Update layout labels and ranks while keeping existing growth clocks.
      let rows: PlantRecord[];
      try {
        rows = await fetchPlants();
      } catch {
        rows = [...get().plants.filter((p) => p.id !== record.id), record];
      }

      const planted = normalize(record, { fresh: true });
      const elapsed = ((performance.now() - started) / 1000).toFixed(1);
      const merged = mergeGardenRows(get().plants, rows, { freshId: record.id });
      // Publish the new list before another edit can start.
      set({
        plants: merged,
        planting: false,
        plantPhase: "idle",
        selectedId: planted.id,
        statusLine:
          record.source === "ollama"
            ? `已读懂${record.model ? ` · ${record.model}` : ""} · ${elapsed}s`
            : `未提取到情绪，已用默认性状 · ${elapsed}s`,
      });
      if (plantAbort === controller) plantAbort = null;
      return planted;
    } catch (err) {
      if (plantAbort !== controller) return null;
      if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) {
        set({
          planting: false,
          plantPhase: "idle",
          statusLine: null,
          error: null,
        });
        if (plantAbort === controller) plantAbort = null;
        return null;
      }
      set({
        planting: false,
        plantPhase: "idle",
        error: err instanceof Error ? err.message : "Failed to plant thought",
        statusLine: null,
      });
      if (plantAbort === controller) plantAbort = null;
      return null;
    }
  },

  cancelPlanting: () => {
    // An accepted POST can commit even if the client stops listening.
    if (get().plantPhase !== "reading") return;
    plantAbort?.abort();
    plantAbort = null;
    set({
      planting: false,
      plantPhase: "idle",
      statusLine: null,
      error: null,
    });
  },

  removePlant: async (id: number) => {
    if (get().removing || get().loading || get().planting) return false;
    set({ removing: true, error: null });
    try {
      await deletePlant(id);
      set((state) => ({
        plants: state.plants.filter((p) => p.id !== id),
        selectedId: state.selectedId === id ? null : state.selectedId,
        removing: false,
        statusLine: null,
      }));
      // Delete already succeeded. If the rank refresh fails, keep the removal.
      await get().refreshGarden();
      return true;
    } catch (err) {
      set({
        removing: false,
        error: err instanceof Error ? err.message : "Failed to remove plant",
      });
      return false;
    }
  },

  rearrangeGarden: async () => {
    if (get().loading || get().planting || get().removing) return;
    set({ loading: true, error: null, statusLine: "正在补算语义并重新排布…" });
    try {
      const rows = await relayoutPlants();
      set({
        plants: mergeGardenRows(get().plants, rows),
        loading: false,
        statusLine: `重排完成 · ${layoutLabel(rows)}`,
      });
    } catch (err) {
      set({
        loading: false,
        statusLine: null,
        error: err instanceof Error ? err.message : "Failed to rearrange garden",
      });
    }
  },

  selectPlant: (id) => set({ selectedId: id }),
  clearStatus: () => set({ statusLine: null, error: null }),

  setPlantNeural: (id, neural) => {
    set((state) => ({
      plants: state.plants.map((p) => (p.id === id ? { ...p, neural } : p)),
    }));
  },

  // Neural normalisation is garden-wide, so ranks only settle once every plant
  // has been scored. Called when the scoring queue drains.
  refreshGarden: async () => {
    const before = get().plants;
    if (get().loading || get().planting || get().removing) return;
    try {
      const rows = await fetchPlants();
      // The list may have changed while an older score refresh was in flight.
      const current = get();
      if (current.plants !== before || current.loading || current.planting || current.removing) return;
      set({
        plants: mergeGardenRows(before, rows),
        selectedId: rows.some((p) => p.id === current.selectedId) ? current.selectedId : null,
      });
    } catch {
      /* keep what we have; scores refresh on the next load */
    }
  },
}));
