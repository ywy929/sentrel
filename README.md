# sentrel

Multi-tenant cold-chain facilities monitoring API. Tenants own sites; sites contain zones.
Built with FastAPI and Postgres row-level security.

Development: `docker compose up -d db`, `uv run alembic upgrade head` (runs as the owner role
from `SENTREL_MIGRATION_DATABASE_URL`), then `uv run pytest` (tests start their own Postgres
container).
