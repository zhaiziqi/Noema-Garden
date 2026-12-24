import { CatmullRomCurve3, TubeGeometry, Vector3 } from "three";

export function buildBranchGeometry(
  points: [number, number, number][],
  radiusStart: number,
  radiusEnd: number,
) {
  const cleaned = points.filter(
    (p) => Number.isFinite(p[0]) && Number.isFinite(p[1]) && Number.isFinite(p[2]),
  );
  if (cleaned.length < 2) return null;

  const unique: typeof cleaned = [cleaned[0]!];
  for (let i = 1; i < cleaned.length; i++) {
    const a = unique[unique.length - 1]!;
    const b = cleaned[i]!;
    if (Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]) > 1e-4) {
      unique.push(b);
    }
  }
  if (unique.length < 2) return null;

  // Scale around the attachment point, not the origin of the whole plant.
  const base = new Vector3(...unique[0]!);
  const curve = new CatmullRomCurve3(
    unique.map((p) => new Vector3(...p).sub(base)),
    false,
    "catmullrom",
    0.28,
  );
  const tubular = Math.max(14, unique.length * 5);
  const radius = Math.max(0.008, (radiusStart + radiusEnd) * 0.5);
  return { base, geometry: new TubeGeometry(curve, tubular, radius, 8, false) };
}
