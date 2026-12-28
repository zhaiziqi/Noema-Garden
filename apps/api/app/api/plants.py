from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import timezone
from typing import Generator, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.aesthetic.scorer import FACET_WEIGHTS, SCORER_VERSION, score_genome
from app.database.session import SessionLocal
from app.garden.embeddings import embed_batch, resolve_embed_model
from app.garden.layout import dump_embedding, layout_with_modes, parse_embedding
from app.garden.species import species_name
from app.genome.mapping import traits_to_genome
from app.llm.interpreter import interpret_thought
from app.models.plant import Plant, PlantSequence
from app.models.schemas import (
    DEFAULT_TRAITS,
    AestheticScore,
    InterpretResponse,
    NeuralAesthetic,
    NeuralScoreRequest,
    PlantGenomeV1,
    PlantPosition,
    PlantRecord,
    PlantThoughtRequest,
    SemanticTraits,
)

router = APIRouter(tags=["plants"])


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _row_source(row: Plant) -> Literal["ollama", "fallback"] | None:
    raw = getattr(row, "source", None)
    if raw in ("ollama", "fallback"):
        return raw  # type: ignore[return-value]
    return None


def _layout_mode(row: Plant) -> Literal["traits", "semantic"] | None:
    mode = row.layout_mode
    return mode if mode in ("traits", "semantic") else None


def _traits(row: Plant) -> SemanticTraits | None:
    try:
        return SemanticTraits.model_validate_json(row.traits)
    except ValidationError:
        return None


def _genome(row: Plant) -> PlantGenomeV1 | None:
    try:
        return PlantGenomeV1.model_validate_json(row.genome)
    except ValidationError:
        return None


def _row_to_record(
    row: Plant,
    *,
    message: str | None = None,
    aesthetic: AestheticScore | None = None,
    neural: NeuralAesthetic | None = None,
) -> PlantRecord:
    traits = _traits(row)
    genome = _genome(row)
    recovered: list[Literal["traits", "genome"]] = []
    if traits is None:
        traits = DEFAULT_TRAITS
        recovered.append("traits")
    if genome is None:
        genome = traits_to_genome(traits, row.seed)
        recovered.append("genome")
    return PlantRecord(
        recovered_fields=recovered,
        id=row.id,
        thought=row.thought,
        traits=traits,
        genome=genome,
        seed=row.seed,
        species=row.species,
        position=PlantPosition(x=row.position_x, z=row.position_z),
        # SQLite stores naive UTC, including records created before UTC was explicit.
        created_at=(
            row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc)
        ),
        layout_mode=_layout_mode(row),
        source=_row_source(row),
        model=getattr(row, "model", None),
        message=message,
        aesthetic=aesthetic,
        neural=neural,
    )


def _cached_aesthetic(row: Plant) -> AestheticScore | None:
    """Reuse only a complete score from the current scorer."""
    raw = getattr(row, "aesthetic_json", None)
    if not raw:
        return None
    try:
        parsed = AestheticScore.model_validate_json(raw)
    except ValidationError:
        return None
    if parsed.version != SCORER_VERSION or len(parsed.facets) != len(FACET_WEIGHTS):
        return None
    if {facet.key for facet in parsed.facets} != FACET_WEIGHTS.keys():
        return None
    return parsed


def _score_all(
    db: Session,
) -> tuple[list[Plant], dict[int, AestheticScore], dict[int, NeuralAesthetic]]:
    """Keep previews visible, but exclude their temporary shapes from scoring."""
    rows = db.query(Plant).order_by(Plant.created_at.asc(), Plant.id.asc()).all()
    scores: dict[int, AestheticScore] = {}
    stale = False
    for row in rows:
        genome = _genome(row)
        if genome is None:
            continue
        scored = _cached_aesthetic(row)
        if scored is None:
            scored = score_genome(genome)
            row.aesthetic_score = scored.score
            # Rank depends on the garden, so it is never persisted.
            row.aesthetic_json = scored.model_dump_json(
                exclude={"rank", "total", "percentile"},
            )
            stale = True
        scores[row.id] = scored
    if stale:
        db.commit()

    total = len(scores)
    ordered = sorted(scores.items(), key=lambda kv: (-kv[1].score, kv[0]))
    for index, (plant_id, scored) in enumerate(ordered):
        scored.rank = index + 1
        scored.total = total
        scored.percentile = round(100.0 * (total - index) / total, 1)
    return rows, scores, _neural_all([row for row in rows if row.id in scores])


def _neural_all(rows: list[Plant]) -> dict[int, NeuralAesthetic]:
    """A change to either the model or capture rig starts a new comparison group."""
    groups: dict[str, list[tuple[int, float]]] = defaultdict(list)
    for row in rows:
        raw = row.neural_raw
        if isinstance(raw, (int, float)) and -100 <= raw <= 100:
            groups[row.neural_version or "unknown"].append((row.id, raw))

    out: dict[int, NeuralAesthetic] = {}
    for version, scored in groups.items():
        out.update(_rank_neural(version, scored))
    return out


def _rank_neural(version: str, scored: list[tuple[int, float]]) -> dict[int, NeuralAesthetic]:
    total = len(scored)
    raws = [raw for _, raw in scored]
    mean = sum(raws) / total
    variance = sum((raw - mean) ** 2 for raw in raws) / total
    stdev = math.sqrt(variance)

    out: dict[int, NeuralAesthetic] = {}
    for plant_id, raw in scored:
        if total < 3 or stdev < 1e-6:
            display = 50.0
        else:
            display = 50.0 + 15.0 * (raw - mean) / stdev
        out[plant_id] = NeuralAesthetic(
            raw=round(raw, 4),
            version=version,
            score=round(max(1.0, min(99.0, display)), 1),
        )

    ordered = sorted(scored, key=lambda item: (-item[1], item[0]))
    for index, (plant_id, _) in enumerate(ordered):
        entry = out[plant_id]
        entry.rank = index + 1
        entry.total = total
        entry.percentile = round(100.0 * (total - index) / total, 1)
    return out


def _begin_edit(db: Session) -> PlantSequence:
    """Serialize edits before checking duplicates or reading occupied positions.

    SQLite's first write takes the writer lock. Seed the counter from existing
    IDs even if the first edit after upgrading removes the last plant.
    """
    highest = select(func.coalesce(func.max(Plant.id), 0)).scalar_subquery()
    stmt = insert(PlantSequence).values(id=1, last_id=highest)
    try:
        db.execute(stmt.on_conflict_do_update(
            index_elements=[PlantSequence.id],
            set_={"last_id": func.max(PlantSequence.last_id, stmt.excluded.last_id)},
        ))
    except OperationalError as exc:
        code = getattr(exc.orig, "sqlite_errorcode", 0)
        if code & 255 not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        db.rollback()
        raise HTTPException(
            status_code=503, detail="The garden is busy. Try again.", headers={"Retry-After": "1"},
        ) from exc
    return db.get_one(PlantSequence, 1)


def _check_duplicate(db: Session, thought: str) -> None:
    if db.query(Plant.id).filter(Plant.thought == thought).first() is not None:
        raise HTTPException(
            status_code=409, detail="This thought is already planted in your garden.",
        )


# Plant ID -> original thought, model, serialised vector.
EmbeddingUpdates = dict[int, tuple[str, str, str]]


def _place_plants(
    db: Session,
    new_plant: Plant | None = None,
    updates: EmbeddingUpdates | None = None,
) -> None:
    sequence = _begin_edit(db)
    if new_plant is not None:
        _check_duplicate(db, new_plant.thought)
        sequence.last_id += 1
        new_plant.id = sequence.last_id

    rows = db.query(Plant).order_by(Plant.created_at.asc(), Plant.id.asc()).all()
    if updates:
        for row in rows:
            update = updates.get(row.id)
            if update and row.thought == update[0]:
                row.embedding_model, row.embedding_json = update[1], update[2]

    fixed = []
    if new_plant is not None:
        # A hole left by deletion or a legacy layout is part of the saved garden.
        fixed = [(row.position_x, row.position_z) for row in rows]
        rows.append(new_plant)
        db.add(new_plant)
    items: list[tuple[int, SemanticTraits, list[float] | None]] = []
    for row in rows:
        traits = _traits(row) or DEFAULT_TRAITS
        emb = parse_embedding(getattr(row, "embedding_json", None))
        items.append((row.seed, traits, emb))
    positions = layout_with_modes(items, [row.embedding_model for row in rows], fixed=fixed)
    for row, ((x, z), mode) in zip(rows, positions, strict=True):
        if new_plant is None or row is new_plant:
            row.position_x = x
            row.position_z = z
            row.layout_mode = mode
        elif _layout_mode(row) is not None:
            # A previous singleton may now anchor a semantic group.
            row.layout_mode = mode
    db.commit()


@router.get("/plants", response_model=list[PlantRecord])
def list_plants(db: Session = Depends(get_db)) -> list[PlantRecord]:
    rows, scores, neural = _score_all(db)
    return [
        _row_to_record(row, aesthetic=scores.get(row.id), neural=neural.get(row.id))
        for row in rows
    ]


@router.post("/plants/relayout", response_model=list[PlantRecord])
async def relayout_plants(
    backfill: bool = False,
    db: Session = Depends(get_db),
) -> list[PlantRecord]:
    """Only a manual opt-in can send previously stored thoughts to Ollama."""
    updates = await _backfill_embeddings(db) if backfill else None
    _place_plants(db, updates=updates)
    return list_plants(db)


async def _backfill_embeddings(db: Session) -> EmbeddingUpdates:
    async with httpx.AsyncClient(timeout=3.0) as client:
        model = await resolve_embed_model(client)
        if not model:
            return {}

        # Old arrays have no model identity. Refresh them only on success.
        rows = db.query(Plant.id, Plant.thought, Plant.embedding_model, Plant.embedding_json).all()
        pending = [
            (row.id, row.thought)
            for row in rows
            if row.embedding_model != model or parse_embedding(row.embedding_json) is None
        ]
        # Do not keep a database transaction open during inference.
        db.commit()
        updates: EmbeddingUpdates = {}
        for offset in range(0, len(pending), 16):
            chunk = pending[offset:offset + 16]
            vectors = await embed_batch([text for _, text in chunk], client, model)
            for (plant_id, thought), vector in zip(chunk, vectors, strict=True):
                raw = dump_embedding(vector)
                if raw:
                    updates[plant_id] = (thought, model, raw)
        return updates


@router.get("/plants/{plant_id}", response_model=PlantRecord)
def get_plant(plant_id: int, db: Session = Depends(get_db)) -> PlantRecord:
    row = db.get(Plant, plant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="plant not found")
    _, scores, neural = _score_all(db)
    return _row_to_record(row, aesthetic=scores.get(row.id), neural=neural.get(row.id))


@router.put("/plants/{plant_id}/neural", response_model=PlantRecord)
def set_neural_score(
    plant_id: int,
    body: NeuralScoreRequest,
    db: Session = Depends(get_db),
) -> PlantRecord:
    """Store a raw CLIP+LAION score computed in the browser."""
    _begin_edit(db)
    row = db.get(Plant, plant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="plant not found")
    if _genome(row) is None:
        raise HTTPException(status_code=409, detail="Temporary plant previews cannot be scored")
    row.neural_raw = body.raw
    row.neural_version = body.version
    db.commit()
    db.refresh(row)

    _, scores, neural = _score_all(db)
    return _row_to_record(row, aesthetic=scores.get(row.id), neural=neural.get(row.id))


@router.post("/plants", response_model=PlantRecord)
async def plant_thought(
    body: PlantThoughtRequest,
    db: Session = Depends(get_db),
) -> PlantRecord:
    """Interpret a thought (or accept precomputed), place it around existing plants."""
    thought = body.thought.strip()
    if not thought:
        raise HTTPException(status_code=400, detail="thought is empty")

    if body.traits is not None and body.genome is not None and body.seed is not None:
        interpreted = InterpretResponse(
            thought=thought,
            traits=body.traits,
            genome=body.genome,
            seed=body.seed,
            source=body.source or "fallback",
            model=body.model,
            message=body.message,
            embedding=body.embedding,
            embedding_model=body.embedding_model,
        )
    else:
        # Avoid expensive inference for a known duplicate. Recheck under the
        # write lock in _place_plants after the model has returned.
        _check_duplicate(db, thought)
        db.commit()
        interpreted = await interpret_thought(thought)
        if body.embedding is not None and interpreted.embedding is None:
            interpreted.embedding = body.embedding
            interpreted.embedding_model = body.embedding_model

    name = species_name(interpreted.seed, interpreted.traits)
    emb_json = dump_embedding(interpreted.embedding)
    scored = score_genome(interpreted.genome)

    row = Plant(
        thought=interpreted.thought,
        traits=interpreted.traits.model_dump_json(),
        genome=interpreted.genome.model_dump_json(),
        seed=interpreted.seed,
        species=name,
        position_x=0.0,
        position_z=0.0,
        source=interpreted.source,
        model=interpreted.model,
        embedding_json=emb_json,
        embedding_model=interpreted.embedding_model if emb_json else None,
        aesthetic_score=scored.score,
        aesthetic_json=scored.model_dump_json(exclude={"rank", "total", "percentile"}),
    )
    _place_plants(db, row)
    _, scores, neural = _score_all(db)
    return _row_to_record(
        row,
        message=interpreted.message,
        aesthetic=scores.get(row.id),
        neural=neural.get(row.id),
    )


@router.delete("/plants/{plant_id}")
def delete_plant(plant_id: int, db: Session = Depends(get_db)) -> dict[str, str]:
    _begin_edit(db)
    row = db.get(Plant, plant_id)
    if row is None:
        raise HTTPException(status_code=404, detail="plant not found")
    db.delete(row)
    db.commit()
    return {"status": "deleted"}
