# Noema Garden

Local digital garden: thoughts become semantic traits, then a reproducible Plant Genome, then a procedural 3D plant.

```text
Thought → Semantic Traits → Genome → Procedural Plant → Garden
```

## Current milestone

**Milestone 6 — Garden** is ready.

Open [http://127.0.0.1:5173/](http://127.0.0.1:5173/), plant a thought, watch it grow into the garden, refresh to restore, click a plant to read the original thought.

Requires [Ollama](https://ollama.com) + a Qwen model for real traits; without it the API falls back to default traits + thought seed so plants still generate.

```bash
# After installing Ollama:
ollama pull qwen2.5:3b
# or when available:
ollama pull qwen3.5:4b
```

## Garden layout

The chat model extracts emotional traits. An optional second model places
similar thoughts near each other. For example, run `ollama pull qwen3-embedding:0.6b-q8_0`
and set `NOEMA_OLLAMA_EMBED_MODEL=qwen3-embedding:0.6b-q8_0` before starting
the API. Set `NOEMA_OLLAMA_MODEL` for chat and `NOEMA_OLLAMA_URL` for the
Ollama host (default `http://127.0.0.1:11434`). `GET /api/llm/status` shows
the two detected model names.

- A semantic group requires two valid vectors with the same model and dimension.
  Other plants use emotional traits. The garden legend reports which mode was
  used, including mixed gardens and older records without layout metadata.
- Adding a thought preserves all existing positions. A crowded garden expands
  to keep at least 2.8 units between newly placed plants.
- **Rearrange** sends thoughts with missing, invalid or outdated vectors to the
  configured Ollama host, then recomputes all positions. Failed items keep their
  previous vectors. Click again to retry. Loading the page never triggers this.
  The API equivalent is `POST /api/plants/relayout?backfill=true`. Omit the
  query parameter to rearrange using only stored data.

## Planting in multiple tabs

- You can cancel while the model reads your thought. Once saving begins, let it
  finish. Simultaneous submissions of the same trimmed thought produce one
  plant. A busy database returns HTTP 503 so you can retry.
- Deleting a plant refreshes the remaining ranks. A late deletion or score
  from another tab cannot affect the next plant. The API tracks the highest
  plant ID in one extra SQLite row, starting with the existing garden. Older
  plant records and positions stay intact. Refresh other tabs to see changes.

## Older records and visual scores

- If stored trait or genome JSON cannot be read, you can still open the garden
  and read the original thought. Select the plant for details. Unreadable traits
  use neutral values. An unreadable genome gets a temporary preview based on
  the saved seed and available traits. The original JSON stays untouched.
  The API lists the affected fields in `recovered_fields`.
- A temporary shape is excluded from rankings and visual scoring. Once the
  original shape is readable, refresh the garden to use it again.
- Older, unknown layout names appear as unspecified. For readable shapes,
  the garden recalculates incomplete form scores before ranking them.
- Visual ranks compare plants scored by the same model and camera setup.
  When either changes, the browser hides outdated scores while refreshing
  them. A failed visual score is skipped for this page session. Reload the
  page to retry after restoring the model files or the connection.

## Requirements

- Node.js 20+
- Python 3.11+

## Setup

```bash
npm install

python -m venv .venv
# macOS and Linux
source .venv/bin/activate
# On Windows PowerShell use .\.venv\Scripts\Activate.ps1 instead
python -m pip install -r apps/api/requirements.txt
```

## Run

Terminal 1 — API:

```bash
python -m uvicorn app.main:app --app-dir apps/api --host 127.0.0.1 --port 8000
```

Terminal 2 — Web (ensure Node is on PATH):

```bash
npm run dev:web
```

- Garden home: http://127.0.0.1:5173/
- Genome Playground: http://127.0.0.1:5173/dev/genome

## Regression checks

From the repository root with the virtual environment active, run the following.
The tests use isolated in-memory and temporary SQLite databases with mocked
Ollama responses.

```bash
(cd apps/api && python -m unittest discover -s tests -v)
npm test -w @noema/web
npm run build -w @noema/web
```

## Layout

```text
apps/web                 React + R3F client
apps/api                 FastAPI + SQLite
packages/genome          PlantGenomeV1, mapping, seeded RNG
packages/plant-engine    Procedural generation (no React)
research/aesthetics      Aesthetic Lab (later)
docs/
data/                    SQLite (runtime)
```
