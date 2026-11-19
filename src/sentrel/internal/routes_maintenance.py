"""``POST /internal/maintenance/partitions``: the scheduler's one job in phase 3."""

from datetime import UTC, datetime

from fastapi import APIRouter, Depends

from sentrel.internal.auth import require_caller
from sentrel.schemas import CamelModel
from sentrel.telemetry import partitions

router = APIRouter(
    prefix="/internal/maintenance",
    include_in_schema=False,
    dependencies=[Depends(require_caller("scheduler"))],
)

_TABLES: tuple[partitions.PartitionedTable, ...] = ("telemetry", "receptions")


class MaintenanceResult(CamelModel):
    ensured: list[str]
    dropped: list[str]


@router.post("/partitions", response_model=MaintenanceResult)
async def maintain_partitions() -> MaintenanceResult:
    """Ensure the current and next month of both tables (ignoring this process's cache), then
    drop the reception months that have left the retention window."""
    today = datetime.now(UTC).date()
    months = partitions.current_and_next_month(today)
    ensured: list[str] = []
    for table in _TABLES:
        await partitions.ensure_months(months, table, force=True)
        ensured += [f"{table}:{m:%Y-%m}" for m in sorted(months)]
    dropped = await partitions.drop_expired_receptions(today)
    return MaintenanceResult(ensured=ensured, dropped=dropped)
