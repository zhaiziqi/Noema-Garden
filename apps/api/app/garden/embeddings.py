"""Optional local Ollama vectors. Failed items remain eligible for later retries."""

from __future__ import annotations

import os

import httpx

from app.garden.layout import valid_embedding
from app.llm.ollama_client import OLLAMA_BASE, is_embed_model

PREFERRED_EMBED_MODELS = (
    os.environ.get("NOEMA_OLLAMA_EMBED_MODEL"),
    "bge-m3",
    "nomic-embed-text",
    "mxbai-embed-large",
    "all-minilm",
)


async def resolve_embed_model(client: httpx.AsyncClient) -> str | None:
    try:
        r = await client.get(f"{OLLAMA_BASE}/api/tags")
        r.raise_for_status()
        names = sorted(m.get("name", "") for m in r.json().get("models", []))
        for preferred in PREFERRED_EMBED_MODELS:
            if not preferred:
                continue
            if preferred in names:
                return preferred
            for name in names:
                if name.startswith(preferred + ":"):
                    return name
        return next((name for name in names if is_embed_model(name)), None)
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return None


async def embed_batch(
    texts: list[str],
    client: httpx.AsyncClient,
    model: str,
) -> list[list[float] | None]:
    """One result per input. Never associate a truncated response with the wrong thought."""
    missing = [None] * len(texts)
    try:
        r = await client.post(
            f"{OLLAMA_BASE}/api/embed",
            json={"model": model, "input": texts},
            timeout=30.0,
        )
        if r.status_code not in (404, 405):
            r.raise_for_status()
            values = r.json().get("embeddings")
            if isinstance(values, list) and len(values) == len(texts):
                return [valid_embedding(vec) for vec in values]
            return missing
    except (httpx.HTTPError, ValueError, AttributeError):
        return missing

    # Older Ollama servers only expose the single-prompt endpoint.
    results = []
    for text in texts:
        try:
            r = await client.post(
                f"{OLLAMA_BASE}/api/embeddings",
                json={"model": model, "prompt": text},
                timeout=30.0,
            )
            r.raise_for_status()
            results.append(valid_embedding(r.json().get("embedding")))
        except (httpx.HTTPError, ValueError, AttributeError):
            results.append(None)
    return results


async def embed_text(
    text: str, client: httpx.AsyncClient, *, model: str | None = None
) -> list[float] | None:
    cleaned = text.strip()
    if not cleaned:
        return None
    model = model or await resolve_embed_model(client)
    return (await embed_batch([cleaned], client, model))[0] if model else None
