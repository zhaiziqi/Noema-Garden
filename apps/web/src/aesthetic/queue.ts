import type { GardenPlant } from "../store/gardenStore";

/** A null skip set means there is no visual model in this browser session. */
export function pendingScores(
  plants: GardenPlant[],
  version: string,
  skipped: ReadonlySet<number> | null,
): GardenPlant[] {
  if (!skipped) return [];
  return plants.filter(
    (plant) =>
      !plant.recovered_fields?.includes("genome") &&
      plant.neural?.version !== version &&
      !skipped.has(plant.id),
  );
}
