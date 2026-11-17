# sentrel

Multi-tenant cold-chain facilities monitoring API. Tenants own sites; sites contain zones.
Built with FastAPI and Postgres row-level security.

Development: `docker compose up -d db`, then `uv run pytest`.
