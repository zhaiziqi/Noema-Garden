from __future__ import annotations

import httpx

from app.garden.embeddings import embed_text, resolve_embed_model
from app.genome.mapping import thought_to_seed, traits_to_genome
from app.llm.ollama_client import ask_traits, ollama_available, resolve_model
from app.models.schemas import DEFAULT_TRAITS, InterpretResponse, SemanticTraits


async def interpret_thought(thought: str) -> InterpretResponse:
    """
    Thought → Semantic Traits (Ollama) → Genome (deterministic code).

    On LLM failure: retry once, then DEFAULT_TRAITS.
    Seed always derived from thought so plants stay unique even on fallback.
    Embedding is best-effort and never blocks planting.
    """
    cleaned = thought.strip()
    seed = thought_to_seed(cleaned)

    async with httpx.AsyncClient() as client:
        if not await ollama_available(client):
            genome = traits_to_genome(DEFAULT_TRAITS, seed)
            return InterpretResponse(
                thought=cleaned,
                traits=DEFAULT_TRAITS,
                genome=genome,
                seed=seed,
                source="fallback",
                model=None,
                message="Ollama offline — meaning not read; default traits used.",
                embedding=None,
            )

        model = await resolve_model(client)
        traits: SemanticTraits | None = None
        if model:
            for _attempt in range(2):
                try:
                    traits = await ask_traits(cleaned, model, client)
                    break
                except Exception:
                    # A chat failure must not prevent embedding or planting.
                    continue

        embedding_model = await resolve_embed_model(client)
        embedding = (
            await embed_text(cleaned, client, model=embedding_model)
            if embedding_model else None
        )
        return InterpretResponse(
            thought=cleaned,
            traits=traits or DEFAULT_TRAITS,
            genome=traits_to_genome(traits or DEFAULT_TRAITS, seed),
            seed=seed,
            source="ollama" if traits else "fallback",
            model=model,
            message=None if traits else "No chat result — default traits used.",
            embedding=embedding,
            embedding_model=embedding_model if embedding else None,
        )
