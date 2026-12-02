# OmniCard API — Project Memory

Python 3.12+ FastAPI service exposing collectibles intelligence as REST (OpenAPI 3.1) **and** a native MCP server
(`FastMCP.from_fastapi(app)` mounted at `/mcp`). Postgres 16 + pgvector, Redis 7.

## Commands
```bash
docker compose up -d                                   # Postgres (pgvector) + Redis
uv venv && uv pip install -e ".[dev]"                  # or: python -m venv .venv && pip install -e ".[dev]"
cp .env.example .env
python -m app.workers.seed_catalog --reset             # create schema + seed catalog/sales/certs/dev keys
uvicorn app.main:app --reload                          # http://localhost:8000/docs  |  MCP: /mcp
pytest -v                                              # SQLite + in-memory fallbacks; no Docker needed
python -m app.workers.sync_market all                  # eBay + Scryfall comp sync
```

## Architectural invariants
- **Every new REST route in `app/main.py` MUST have an explicit `operation_id`, `tags`, a `summary`, a
  `response_model`, and `Field(description=...)` / `Query(description=...)` on every model field and param.**
  `FastMCP.from_fastapi(app)` turns operation_id into the MCP tool name and these descriptions into the tool
  schema an LLM sees. `tests/test_api.py::test_openapi_schema_is_valid_and_mcp_ready` enforces uniqueness + tags;
  add the new operation_id to `EXPECTED_OPS` there.
- Routes must be declared **above** the MCP block at the bottom of `app/main.py` (the OpenAPI spec is captured
  when `from_fastapi` runs).
- FMV logic lives only in `app/services/pricing.py::calculate_fmv` (IQR fence for n>=4, 30-day half-life decay).
- Grade keys are the fixed set in `app/models.py::GRADES`; use `RAW_NM` / `SEALED` for ungraded.
- Anything that writes `MarketSale` must invalidate `valuation:{item_id}:*` via `kv.delete_prefix`.
- External services must degrade gracefully: Redis -> in-memory, OpenAI -> regex parser, SigLIP -> deterministic
  fallback embedding, live seed APIs -> curated items. Tests run fully offline.
- Seeded sales history is synthetic (`attributes.sales_history = "synthetic_seed"`); never present it as real comps.
