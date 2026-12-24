import assert from "node:assert/strict";
import { after, test } from "node:test";
import { Vector3 } from "three";
import { createServer } from "vite";

// Use the real workspace aliases and TypeScript transformer without opening a port.
const vite = await createServer({
  server: { middlewareMode: true, hmr: false, watch: null },
  optimizeDeps: { noDiscovery: true },
});
after(() => vite.close());
const { ageSeconds, growthDuration, evaluateGrowth, branchReveal } =
  await vite.ssrLoadModule("/src/plant/growth.ts");
const { gardenRadius, layoutLabel } = await vite.ssrLoadModule("/src/garden/layout.ts");
const { buildBranchGeometry } = await vite.ssrLoadModule("/src/plant/branchGeometry.ts");
const { generatePlant } = await vite.ssrLoadModule("@noema/plant-engine");
const { createDefaultGenome } = await vite.ssrLoadModule("@noema/genome");

for (const zone of ["UTC", "Asia/Shanghai"]) {
  test(`refresh two seconds after planting in ${zone}`, () => {
    const original = process.env.TZ;
    try {
      process.env.TZ = zone;
      const now = Date.parse("2026-01-02T03:04:07Z");
      for (const iso of ["2026-01-02T03:04:05", "2026-01-02T03:04:05Z", "2026-01-02T11:04:05+08:00"]) {
        assert.equal(ageSeconds(iso, now), 2);
        const duration = growthDuration(0.5);
        const resumed = evaluateGrowth(ageSeconds(iso, now), duration);
        assert.deepEqual(resumed, evaluateGrowth(2, duration));
        assert.ok(resumed.t > 0 && resumed.t < 1);
      }
    } finally {
      if (original === undefined) delete process.env.TZ;
      else process.env.TZ = original;
    }
  });
}

for (const archetype of ["tree", "shrub", "flower"]) {
  test(`${archetype} seed 42 keeps each rendered branch attached throughout growth`, () => {
    const genome = { ...createDefaultGenome(42), archetype };
    const { branches } = generatePlant(genome);
    const maxDepth = Math.max(...branches.map((branch) => branch.depth));
    const duration = growthDuration(genome.growthSpeed);
    assert.ok(maxDepth > 0);
    for (let frame = 0; frame <= 100; frame++) {
      const stages = evaluateGrowth((frame / 100) * duration, duration);
      let parentReveal = 1;
      for (let depth = 0; depth <= maxDepth; depth++) {
        const reveal = branchReveal(depth, maxDepth, stages);
        if (frame === 0) assert.equal(reveal, 0);
        if (reveal > 0) assert.equal(parentReveal, 1);
        if (stages.leaves > 0 || frame === 100) assert.equal(reveal, 1);
        parentReveal = reveal;
      }
    }
    const tips = new Map();
    for (const { id, points, radiusStart, radiusEnd, depth } of branches) {
      const { base, geometry } = buildBranchGeometry(points, radiusStart, radiusEnd);
      const path = geometry.parameters.path;
      const root = path.getPoint(0).multiplyScalar(0.5).add(base);
      if (depth > 0) {
        const parent = tips.get(id.slice(0, id.lastIndexOf("-")));
        assert.ok(parent.distanceTo(root) < 1e-6);
      }
      const mature = branchReveal(depth, maxDepth, evaluateGrowth(duration, duration));
      const end = path.getPoint(1).multiplyScalar(mature).add(base);
      assert.ok(end.distanceTo(new Vector3(...points.at(-1))) < 1e-6);
      tips.set(id, end);
      geometry.dispose();
    }
  });
}

test("garden expands to cover the outermost plant", () => {
  assert.equal(gardenRadius([]), 18);
  assert.equal(gardenRadius([{ position: { x: 12, z: 16 } }]), 23);
});

test("legend reports actual placement, including mixed and legacy records", () => {
  const traits = { layout_mode: "traits" };
  const semantic = { layout_mode: "semantic" };
  assert.equal(layoutLabel([]), "");
  assert.match(layoutLabel([{}]), /原布局/);
  assert.match(layoutLabel([traits, traits]), /按情绪/);
  assert.match(layoutLabel([semantic, semantic]), /^按语义/);
  assert.match(layoutLabel([semantic, semantic, traits]), /混合.*2 株/);
});
