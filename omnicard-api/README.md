# OmniCard — Collectibles Intelligence API

**ACoolCOLLECTOR** pricing brain for TCG (One Piece, Pokémon, MTG, Yu-Gi-Oh!, Lorcana), sports cards (incl. NASCAR)
and sealed product. One codebase, two interfaces:

| Interface | URL | Consumer |
|---|---|---|
| REST / OpenAPI 3.1 | `/v1/*`, `/openapi.json`, `/docs` | apps, Break Vault tooling, dashboards |
| Native MCP server (streamable HTTP) | `/mcp` | Claude Desktop / Claude Code / Cursor / agents |
| LLM discovery | `/llms.txt` | autonomous agents |

## Quick start
```bash
docker compose up -d
uv venv && uv pip install -e ".[dev]"
cp .env.example .env
python -m app.workers.seed_catalog --reset
uvicorn app.main:app --reload
```
Use header `X-API-Key: dev-sandbox-key` in development (or omit it).

## Endpoints → MCP tools
| Method & path | MCP tool | What it does |
|---|---|---|
| `GET /healthz` | `get_health` | DB / Redis / vision / LLM status |
| `GET /llms.txt` | `get_llms_txt` | Agent-readable index |
| `GET /v1/collectibles/search` | `search_collectibles` | `q`, `category`, `set_name`, `year`, `card_number`, `limit`, `offset` |
| `POST /v1/collectibles/match` | `match_raw_title` | Raw listing title → canonical item + grade; rejects lots/repacks |
| `GET /v1/collectibles/{id}/valuation` | `get_item_valuation` | IQR-cleaned FMV, grade breakdown, recent comps (Redis-cached) |
| `POST /v1/collectibles/valuation/batch` | `batch_valuate_items` | ≤100 holdings → itemized + total portfolio value |
| `GET /v1/certs/{grader}/{cert}` | `lookup_graded_cert` | Slab grade, pop report, linked card, FMV at grade |
| `POST /v1/vision/identify` | `identify_card_image` | Photo → SigLIP embedding → pgvector HNSW cosine top-K |
| `GET /v1/market/movers` | `get_market_movers` | Top gainers/losers, 7d or 30d windows |
| `POST /v1/admin/ingest/sale` | `ingest_market_sale` | Push a sale, invalidate cached valuations (admin/enterprise) |

## Valuation engine
`fmv = Σ wᵢ·pᵢ / Σ wᵢ`, `wᵢ = exp(−0.693 · daysAgoᵢ / 30)` after removing comps outside
`[Q1 − 1.5·IQR, Q3 + 1.5·IQR]` (when n ≥ 4). Confidence: **high** ≥10 comps with one in the last 30d, **medium** ≥4,
**low** otherwise. `trend_30d_pct` = median(last 30d) vs median(prior 30d).

## Plug into Claude Desktop / Cursor / Claude Code
```json
{
  "mcpServers": {
    "omnicard": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": { "X-API-Key": "dev-sandbox-key" }
    }
  }
}
```
Claude Code CLI: `claude mcp add --transport http omnicard http://localhost:8000/mcp --header "X-API-Key: dev-sandbox-key"`

## Data & honesty notes
- **Catalog**: curated One Piece / sports / sealed / fallback TCG items, plus up to 25 Pokémon TCG API and 25 Scryfall
  cards when those hosts are reachable.
- **Sales history from the seeder is synthetic** (seeded random walk + injected shill bids/lowballs to exercise the IQR
  filter). Real comps come from `app.workers.sync_market` (eBay Marketplace Insights — requires eBay approval — and
  Scryfall daily prices) or `POST /v1/admin/ingest/sale`. eBay *active* listings are logged, never stored as sales.
- **Vision**: SigLIP (`google/siglip-base-patch16-224`) is lazy-loaded. If weights can't be downloaded, a deterministic
  16×16×3 = 768-dim pixel embedding is used (exact/near-duplicate photo matching only). Re-run the seeder after SigLIP
  becomes available so stored embeddings and query embeddings come from the same model.
- **Title parsing**: OpenAI structured outputs (`OPENAI_MODEL`, default `gpt-4o-mini`) when `OPENAI_API_KEY` is set,
  deterministic regex parser otherwise.
- Demo keys (`dev-sandbox-key`, `omni-pro-demo-key`) are only seeded when `ENVIRONMENT != production`.
- Ports: compose defaults to 5432/6379; set `OMNICARD_PG_PORT` / `OMNICARD_REDIS_PORT` if the root ACoolCOLLECTOR
  stack already uses them (and update `DATABASE_URL` / `REDIS_URL`).
