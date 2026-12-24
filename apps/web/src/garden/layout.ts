import type { PlantRecord } from "../api/client";

export function gardenRadius(plants: Pick<PlantRecord, "position">[]): number {
  return plants.reduce(
    (radius, { position }) => Math.max(radius, Math.hypot(position.x, position.z) + 3),
    18,
  );
}

export function layoutLabel(plants: Pick<PlantRecord, "layout_mode">[]): string {
  if (!plants.length) return "";
  if (plants.some((p) => !p.layout_mode)) return "保留原布局 · 点击 Rearrange 更新";
  const count = plants.filter((p) => p.layout_mode === "semantic").length;
  if (count < 2) return "按情绪特征排布";
  if (count === plants.length) return "按语义排布 · 意思相近的会靠在一起";
  return `混合排布 · ${count} 株按语义，其余按情绪特征`;
}
