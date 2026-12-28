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
const { useGardenStore } = await vite.ssrLoadModule("/src/store/gardenStore.ts");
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

function savedPlant(id, total) {
  return {
    id, seed: id, thought: "thought " + id, genome: createDefaultGenome(id),
    position: { x: id * 3, z: 0 }, created_at: "2026-01-01T00:00:00Z",
    aesthetic: { score: 70, rank: id, total }, neural: { score: 50, raw: 1, rank: id, total },
  };
}

test("a delayed score refresh cannot bring a removed plant back", async (t) => {
  const original = [savedPlant(1, 2), savedPlant(2, 2)];
  const survivor = savedPlant(1, 1);
  let release;
  const pending = new Promise((resolve) => { release = resolve; });
  let reads = 0;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options?.method === "DELETE") return Response.json({ status: "deleted" });
    reads++;
    if (reads === 2) return pending;
    return Response.json(reads === 1 ? original : [survivor]);
  });
  useGardenStore.setState(useGardenStore.getInitialState(), true);
  const garden = useGardenStore.getState();
  await garden.loadGarden();
  garden.selectPlant(2);
  const stale = garden.refreshGarden();
  assert.equal(await garden.removePlant(2), true);
  release(Response.json(original));
  await stale;
  const { plants, selectedId } = useGardenStore.getState();
  assert.equal(selectedId, null);
  assert.deepEqual(plants.map((p) => p.id), [1]);
  assert.equal(plants[0].aesthetic.total, 1);
  assert.equal(plants[0].neural.total, 1);
});

test("removing an already deleted plant refreshes the stale tab", async (t) => {
  let stale = true;
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (options?.method === "DELETE") {
      stale = false;
      return Response.json({ detail: "plant not found" }, { status: 404 });
    }
    return Response.json([savedPlant(stale ? 1 : 2, 1)]);
  });
  useGardenStore.setState(useGardenStore.getInitialState(), true);
  const garden = useGardenStore.getState();
  await garden.loadGarden();
  garden.selectPlant(1);
  assert.equal(await garden.removePlant(1), true);
  const { plants, selectedId } = useGardenStore.getState();
  assert.equal(selectedId, null);
  assert.deepEqual(plants.map((p) => p.id), [2]);
});

test("a pending save cannot be cancelled or interleaved with a deletion", async (t) => {
  const plant = savedPlant(1, 1);
  let accept;
  const saving = new Promise((resolve) => { accept = resolve; });
  let started;
  const placing = new Promise((resolve) => { started = resolve; });
  t.mock.method(globalThis, "fetch", async (url, options) => {
    if (url === "/api/interpret") return Response.json(plant);
    if (options?.method === "POST") {
      started();
      return saving;
    }
    return Response.json([plant]);
  });
  useGardenStore.setState(useGardenStore.getInitialState(), true);
  const garden = useGardenStore.getState();
  const pending = garden.plantAThought(plant.thought);
  await placing;
  garden.cancelPlanting();
  assert.equal(useGardenStore.getState().plantPhase, "placing");
  assert.equal(await garden.removePlant(1), false);
  accept(Response.json(plant));
  assert.equal((await pending).id, 1);
  assert.equal(useGardenStore.getState().plantPhase, "idle");
  assert.equal(useGardenStore.getState().plants.length, 1);
});

test("refresh picks up a new visual scorer even if its numeric score is unchanged", async (t) => {
  const plant = savedPlant(1, 1);
  plant.neural.version = "old";
  t.mock.method(globalThis, "fetch", async () => Response.json([plant]));
  useGardenStore.setState(useGardenStore.getInitialState(), true);
  const garden = useGardenStore.getState();
  await garden.loadGarden();
  plant.neural.version = "current";
  await garden.refreshGarden();
  assert.equal(useGardenStore.getState().plants[0].neural.version, "current");
});

test("refresh replaces a recovered preview when the original shape becomes readable", async (t) => {
  const plant = { ...savedPlant(1, 1), recovered_fields: ["genome"] };
  t.mock.method(globalThis, "fetch", async () => Response.json([plant]));
  useGardenStore.setState(useGardenStore.getInitialState(), true);
  const garden = useGardenStore.getState();
  await garden.loadGarden();
  plant.recovered_fields = [];
  plant.genome.height = 0.123;
  await garden.refreshGarden();
  const restored = useGardenStore.getState().plants[0];
  assert.deepEqual(restored.recovered_fields, []);
  assert.equal(restored.genome.height, 0.123);
});

test("visual scoring skips previews, current scores and failed requests", async () => {
  const { pendingScores } = await vite.ssrLoadModule("/src/aesthetic/queue.ts");
  const current = savedPlant(1, 5);
  current.neural.version = "current";
  const old = savedPlant(2, 5);
  old.neural.version = "previous";
  const preview = { ...savedPlant(3, 5), neural: null, recovered_fields: ["genome"] };
  const failed = { ...savedPlant(4, 5), neural: null };
  const validShape = { ...savedPlant(5, 5), neural: null, recovered_fields: ["traits"] };
  const plants = [current, old, preview, failed, validShape];
  const skipped = new Set([4]);
  assert.deepEqual(pendingScores(plants, "current", skipped).map((p) => p.id), [2, 5]);
  assert.deepEqual(pendingScores(plants, "current", null), []);
});
