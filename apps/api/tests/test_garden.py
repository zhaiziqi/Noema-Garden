"""No running API, Ollama, or user database required."""

import itertools
import json
import math
import random
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api import interpret, plants
from app.database import session
from app.garden.embeddings import embed_batch
from app.garden.layout import MIN_DISTANCE, layout_garden, layout_with_modes, parse_embedding
from app.genome.mapping import thought_to_seed, traits_to_genome
from app.models.plant import Plant
from app.models.schemas import DEFAULT_TRAITS, InterpretResponse, PlantGenomeV1, SemanticTraits


class GardenLayoutTests(unittest.TestCase):
    def test_crowded_garden_keeps_spacing_and_existing_positions(self):
        rng = random.Random(42)
        traits = [
            SemanticTraits(**{k: rng.random() for k in SemanticTraits.model_fields})
            for _ in range(100)
        ]
        seeds = [thought_to_seed(f"测试想法{i}") for i in range(100)]
        for name, items in {
            "default": [(s, DEFAULT_TRAITS, None) for s in seeds],
            "varied": [(s, t, None) for s, t in zip(seeds, traits)],
            "same": [(42, DEFAULT_TRAITS, [1, 0])] * 100,
        }.items():
            with self.subTest(name=name):
                small, large = layout_garden(items[:50]), layout_garden(items)
                self.assertEqual(small, large[:50])
                self.assertEqual(large, layout_garden(items))
                for positions in (small, large):
                    nearest = min(math.dist(a, b) for a, b in itertools.combinations(positions, 2))
                    self.assertGreaterEqual(nearest, MIN_DISTANCE)

    def test_incompatible_neighbours_do_not_cancel_semantic_groups(self):
        vectors = [[1, 0], [-1, 0], None, [1, 0, 0], [0, 1], [1, 0.001]]
        items = [(i, DEFAULT_TRAITS, v) for i, v in enumerate(vectors)]
        models = ["a", "a", None, "a", "b", "a"]
        result = layout_with_modes(items, models)
        self.assertEqual(
            [m for _, m in result],
            ["semantic", "semantic", "traits", "traits", "traits", "semantic"],
        )
        points = [p for p, _ in result]
        self.assertLess(math.dist(points[0], points[5]), math.dist(points[0], points[1]))

    def test_paraphrases_are_closer_than_unrelated_pairs(self):
        # Two interleaved topics, ~0.8 cosine within each and ~0.3 between.
        vectors = [[1, 0, 0, 0], [0.3, 0.95, 0, 0], [0.8, 0, 0.6, 0], [0.3, 0.75, 0, 0.59]]
        points = layout_garden([(i, DEFAULT_TRAITS, v) for i, v in enumerate(vectors)])
        within = [math.dist(points[i], points[i + 2]) for i in (0, 1)]
        across = [math.dist(points[a], points[b]) for a in (0, 2) for b in (1, 3)]
        self.assertLess(max(within), min(across))

    def test_embedded_arrays_must_be_finite_nonzero_vectors(self):
        for raw in (None, "bad", "[0,0]", "[true,1]", "[1,NaN]", "[Infinity,0]", "[1]"):
            self.assertIsNone(parse_embedding(raw))
        self.assertEqual(parse_embedding("[0,1]"), [0, 1])


class OllamaTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_endpoint_and_partial_errors(self):
        def respond(request):
            if request.url.path == "/api/embed":
                return httpx.Response(404)
            self.assertEqual(request.url.path, "/api/embeddings")
            if json.loads(request.content)["prompt"] == "ok":
                return httpx.Response(200, json={"embedding": [0, 1]})
            return httpx.Response(500)

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(await embed_batch(["ok", "error"], client, "test"), [[0, 1], None])

    async def test_truncated_batch_never_swaps_thoughts(self):
        def respond(request):
            return httpx.Response(200, json={"embeddings": [[1, 2]]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            self.assertEqual(await embed_batch(["one", "two"], client, "test"), [None, None])


class GardenApiTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
        )
        self.addCleanup(self.engine.dispose)
        session.Base.metadata.create_all(self.engine)

        def db():
            with Session(self.engine, autoflush=False) as conn:
                yield conn

        web = FastAPI()
        web.include_router(plants.router)
        web.include_router(interpret.router)
        web.dependency_overrides[plants.get_db] = db
        self.client = TestClient(web)
        self.addCleanup(self.client.close)

    def plant(self, thought):
        response = self.client.post(
            "/plants", json={"thought": thought, "traits": {}, "seed": 1, "genome": {"seed": 1}},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_missing_genome_is_a_preview_not_a_failed_save(self):
        good = self.plant("still here")
        # A legacy plant with the original database defaults lacks genome.seed.
        with Session(self.engine) as db:
            db.add(Plant(id=42, seed=83, thought="original", neural_raw=9, neural_version="old"))
            db.commit()
        new = self.plant("new")
        rows = self.client.get("/plants").json()
        self.assertEqual([r["id"] for r in rows], [good["id"], 42, new["id"]])
        preview = rows[1]
        self.assertEqual(preview["thought"], "original")
        self.assertEqual(preview["recovered_fields"], ["genome"])
        self.assertEqual(preview["genome"], traits_to_genome(DEFAULT_TRAITS, 83).model_dump())
        self.assertIsNone(preview["neural"])
        self.assertIsNone(preview["aesthetic"])
        self.assertEqual(rows[0]["aesthetic"]["total"], 2)
        self.assertEqual(self.client.get("/plants/42").json(), preview)
        self.assertEqual(self.client.get(f"/plants/{good['id']}").json(), rows[0])
        response = self.client.put("/plants/42/neural", json={"raw": 1, "version": "new"})
        self.assertEqual(response.status_code, 409)
        with Session(self.engine) as db:
            row = db.get(Plant, 42)
            self.assertEqual(row.genome, "{}")
            self.assertIsNone(row.aesthetic_json)
            self.assertEqual(row.neural_raw, 9)
            self.assertEqual(db.query(Plant).count(), 3)

    def test_broken_traits_and_cached_genome_do_not_block_relayout(self):
        for thought in ("bad traits", "both damaged", "healthy"):
            self.plant(thought)
        with Session(self.engine) as db:
            db.get(Plant, 1).traits = "not json"
            broken = db.get(Plant, 2)
            broken.traits = "not json"
            broken.genome = '{"genome_version":99,"seed":1}'
            original_cache = broken.aesthetic_json
            db.commit()
        self.plant("next")
        rows = self.client.post("/plants/relayout").json()
        self.assertEqual(rows, self.client.get("/plants").json())
        self.assertEqual(rows[0]["recovered_fields"], ["traits"])
        self.assertEqual(rows[0]["traits"], DEFAULT_TRAITS.model_dump())
        self.assertEqual(rows[0]["aesthetic"]["total"], 3)
        self.assertEqual(rows[1]["recovered_fields"], ["traits", "genome"])
        self.assertIsNone(rows[1]["aesthetic"])
        self.assertEqual(rows[2]["recovered_fields"], [])
        with Session(self.engine) as db:
            self.assertEqual(db.get(Plant, 1).traits, "not json")
            self.assertEqual(db.get(Plant, 2).aesthetic_json, original_cache)
            self.assertEqual(db.get(Plant, 2).genome, '{"genome_version":99,"seed":1}')

    def test_visual_rank_and_normalization_are_isolated_by_scorer_version(self):
        for i, raw in enumerate((5, 6, 100), start=1):
            self.plant(f"sample {i}")
            self.client.put(f"/plants/{i}/neural", json={
                "raw": raw, "version": "old" if i == 3 else "current",
            }).raise_for_status()
        rows = self.client.get("/plants").json()
        self.assertEqual(
            [(p["neural"]["rank"], p["neural"]["total"], p["neural"]["score"]) for p in rows],
            [(2, 2, 50), (1, 2, 50), (1, 1, 50)],
        )
        self.client.put("/plants/3/neural", json={"raw": 7, "version": "current"}).raise_for_status()
        rows = self.client.get("/plants").json()
        self.assertTrue(all(p["neural"]["total"] == 3 for p in rows))
        self.assertGreater(rows[2]["neural"]["score"], rows[0]["neural"]["score"])

    def test_unknown_layout_survives_reads_and_planting(self):
        self.plant("old layout")
        with Session(self.engine) as db:
            db.get(Plant, 1).layout_mode = "legacy"
            db.commit()
        self.assertIsNone(self.client.get("/plants").json()[0]["layout_mode"])
        self.assertIsNone(self.client.get("/plants/1").json()["layout_mode"])
        self.plant("next")
        with Session(self.engine) as db:
            self.assertEqual(db.get(Plant, 1).layout_mode, "legacy")

    def test_incomplete_form_score_is_recomputed_once(self):
        expected = self.plant("partial score")["aesthetic"]
        with Session(self.engine) as db:
            cached = json.loads(db.get(Plant, 1).aesthetic_json)
        facets = cached["facets"]
        missing_value = {k: v for k, v in facets[0].items() if k != "value"}
        for name, payload in {
            "version only": {"version": cached["version"]},
            "no score": {k: v for k, v in cached.items() if k != "score"},
            "no facets": {"version": cached["version"], "score": 0},
            "partial facets": {**cached, "facets": facets[1:]},
            "missing value": {**cached, "facets": [missing_value, *facets[1:]]},
            "duplicate key": {**cached, "facets": [facets[1], *facets[1:]]},
        }.items():
            with self.subTest(name=name):
                with Session(self.engine) as db:
                    row = db.get(Plant, 1)
                    row.aesthetic_json = json.dumps(payload)
                    row.aesthetic_score = 0
                    db.commit()
                with patch.object(plants, "score_genome", wraps=plants.score_genome) as score:
                    self.assertEqual(self.client.get("/plants").json()[0]["aesthetic"], expected)
                    self.assertEqual(self.client.get("/plants/1").json()["aesthetic"], expected)
                    score.assert_called_once()
                with Session(self.engine) as db:
                    self.assertEqual(db.get(Plant, 1).aesthetic_score, expected["score"])

    def test_complete_zero_form_score_is_cached(self):
        self.plant("zero")
        with Session(self.engine) as db:
            row = db.get(Plant, 1)
            cached = json.loads(row.aesthetic_json)
            cached["score"] = 0
            for facet in cached["facets"]:
                facet["value"] = 0
            row.aesthetic_json = json.dumps(cached)
            row.aesthetic_score = 0
            db.commit()
        with patch.object(plants, "score_genome", wraps=plants.score_genome) as score:
            self.assertEqual(self.client.get("/plants/1").json()["aesthetic"]["score"], 0)
            score.assert_not_called()

    def test_deleted_id_cannot_target_a_new_plant(self):
        first = self.plant("before")
        url = f"/plants/{first['id']}"
        self.assertEqual(self.client.delete(url).status_code, 200)
        # Reopen the same database with no remaining plants.
        with patch.object(session, "engine", self.engine):
            session.init_db()
        new = self.plant("after")
        score = self.client.put(f"{url}/neural", json={"raw": 1, "version": "late"})
        self.assertEqual(score.status_code, 404)
        self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertGreater(new["id"], first["id"])
        self.assertEqual(self.client.get("/plants").json(), [new])

    def test_first_edit_of_legacy_garden_can_delete_highest_id(self):
        # These records predate persistent ID tracking.
        with Session(self.engine) as db:
            db.add(Plant(id=42, thought="legacy"))
            db.commit()
        self.assertEqual(self.client.delete("/plants/42").status_code, 200)
        self.assertGreater(self.plant("new")["id"], 42)

    def test_duplicate_committed_while_model_is_busy_is_rejected(self):
        async def interpret_with_interleaved_insert(thought):
            self.plant(thought)
            return InterpretResponse(
                thought=thought, traits=DEFAULT_TRAITS, genome=PlantGenomeV1(seed=2),
                seed=2, source="fallback",
            )

        with patch.object(plants, "interpret_thought", side_effect=interpret_with_interleaved_insert):
            late = self.client.post("/plants", json={"thought": "  same thought  "})
        self.assertEqual(late.status_code, 409)
        rows = self.client.get("/plants").json()
        self.assertEqual([(p["thought"], p["seed"]) for p in rows], [("same thought", 1)])
        self.assertEqual(self.client.delete(f"/plants/{rows[0]['id']}").status_code, 200)
        self.assertGreater(self.plant("same thought")["id"], rows[0]["id"])

    def test_new_plant_keeps_legacy_layout_and_deletion_gaps(self):
        for thought in ("a", "b", "c"):
            self.plant(thought)
        with Session(self.engine) as db:
            # Simulate a hand-positioned, pre-upgrade plant.
            old = db.get(Plant, 1)
            old.position_x, old.position_z = (9.3, 8.1)
            old.layout_mode = None
            db.commit()

        def positions():
            return {r["id"]: tuple(r["position"].values()) for r in self.client.get("/plants").json()}

        before = positions()
        self.plant("d")
        after = positions()
        self.assertEqual(before, {i: after[i] for i in before})
        self.assertEqual(self.client.delete("/plants/2").status_code, 200)
        self.plant("e")
        final = positions()
        for i in (1, 3, 4):
            self.assertEqual(after[i], final[i])
            self.assertGreaterEqual(math.dist(final[i], final[5]), MIN_DISTANCE)
        self.assertIsNone(self.client.get("/plants/1").json()["layout_mode"])
        self.client.post("/plants/relayout")
        self.assertNotEqual(positions()[1], before[1])

    def test_utc_and_stable_semantic_backfill(self):
        for text_value in ("a", "b", "c"):
            self.plant(text_value)
        with Session(self.engine) as db:
            db.get(Plant, 1).created_at = datetime(2026, 1, 1, 12, 34, 56)
            db.commit()
        self.assertEqual(self.client.get("/plants/1").json()["created_at"], "2026-01-01T12:34:56Z")

        with patch("app.api.plants.resolve_embed_model", return_value="test"), patch(
            "app.api.plants.embed_batch", side_effect=[[[1, 0], None, [0, 1]], [[1, 1]]],
        ) as embed:
            rows = self.client.post("/plants/relayout").json()
            embed.assert_not_awaited()
            self.assertEqual([r["layout_mode"] for r in rows], ["traits"] * 3)
            url = "/plants/relayout?backfill=true"
            rows = self.client.post(url).json()
            self.assertEqual([r["layout_mode"] for r in rows], ["semantic", "traits", "semantic"])
            rows = self.client.post(url).json()
            self.assertEqual(embed.await_args.args[0], ["b"])
            self.assertEqual([r["layout_mode"] for r in rows], ["semantic"] * 3)
            self.assertEqual(rows, self.client.post(url).json())
            self.assertEqual(embed.await_count, 2)
            self.assertEqual(rows, self.client.get("/plants").json())

        with patch("app.api.plants.resolve_embed_model", return_value=None):
            self.assertEqual(rows, self.client.post(url).json())

    def test_embed_only_ollama_falls_back_for_chat_and_keeps_embeddings(self):
        model = "qwen3-embedding:0.6b-q8_0"

        def respond(request):
            if request.url.path == "/api/tags":
                return httpx.Response(200, json={"models": [{"name": model}]})
            self.assertEqual(request.url.path, "/api/embed")
            return httpx.Response(200, json={"embeddings": [[1, 2]]})

        client = httpx.AsyncClient
        transport = httpx.MockTransport(respond)
        with patch("httpx.AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)):
            status = self.client.get("/llm/status").json()
            self.assertIsNone(status["model"])
            self.assertEqual(status["embedding_model"], model)
            result = self.client.post("/interpret", json={"thought": "向阳"}).json()
            self.assertEqual(result["source"], "fallback")
            self.assertEqual(result["embedding"], [1, 2])
            self.assertEqual(result["embedding_model"], model)
            record = self.client.post("/plants", json=result).json()
            with Session(self.engine) as db:
                self.assertEqual(db.get(Plant, record["id"]).embedding_model, model)

    def test_old_database_migrates_twice_without_changing_existing_values(self):
        with self.engine.begin() as db:
            db.execute(text("DROP TABLE plants"))
            db.execute(text("CREATE TABLE plants (id INTEGER PRIMARY KEY, embedding_json TEXT)"))
            db.execute(text("INSERT INTO plants VALUES (1, '[0,1]')"))
        with patch.object(session, "engine", self.engine):
            session.init_db()
            session.init_db()
        columns = {col["name"] for col in inspect(self.engine).get_columns("plants")}
        self.assertTrue({"embedding_model", "layout_mode"} <= columns)
        with self.engine.connect() as db:
            self.assertEqual(db.execute(text("SELECT embedding_json FROM plants")).scalar(), "[0,1]")



class ConcurrentGardenTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.engine = create_engine(
            f"sqlite:///{Path(temp.name) / 'garden.db'}",
            connect_args={"check_same_thread": False, "timeout": 0.5},
        )
        self.addCleanup(self.engine.dispose)
        session.Base.metadata.create_all(self.engine)

        def db():
            with Session(self.engine, autoflush=False) as conn:
                yield conn

        self.web = FastAPI()
        self.web.include_router(plants.router)
        self.web.dependency_overrides[plants.get_db] = db

    def test_simultaneous_writers_recheck_text_and_positions(self):
        # Each request runs with its own event loop and SQLAlchemy session.
        thoughts = ["same", "same", "b", "c"]
        ready = Barrier(len(thoughts), timeout=5)

        async def interpret_at_once(thought):
            ready.wait()
            return InterpretResponse(
                thought=thought, traits=DEFAULT_TRAITS, genome=PlantGenomeV1(seed=1),
                seed=1, source="fallback",
            )

        def submit(thought):
            with TestClient(self.web) as client:
                return client.post("/plants", json={"thought": thought}).status_code

        with patch.object(plants, "interpret_thought", side_effect=interpret_at_once):
            with ThreadPoolExecutor(max_workers=len(thoughts)) as pool:
                self.assertEqual(sorted(pool.map(submit, thoughts)), [200, 200, 200, 409])

        with TestClient(self.web) as client:
            rows = client.get("/plants").json()
        self.assertCountEqual([r["thought"] for r in rows], ["same", "b", "c"])
        self.assertEqual(len({r["id"] for r in rows}), 3)
        points = [tuple(p["position"].values()) for p in rows]
        for a, b in itertools.combinations(points, 2):
            self.assertGreaterEqual(math.dist(a, b), MIN_DISTANCE)

    def test_busy_database_reports_retry_and_rolls_back(self):
        body = {"thought": "x", "traits": {}, "seed": 1, "genome": {"seed": 1}}
        with TestClient(self.web) as client:
            with self.engine.connect() as owner:
                owner.exec_driver_sql("BEGIN IMMEDIATE")
                response = client.post("/plants", json=body)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.headers["Retry-After"], "1")
            self.assertEqual(client.get("/plants").json(), [])
            self.assertEqual(client.post("/plants", json=body).status_code, 200)
