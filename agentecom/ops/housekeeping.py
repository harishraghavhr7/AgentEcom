"""
Daily Outbox & Idempotency Housekeeping CLI (Phase 5).

Usage:
    python -m agentecom.ops.housekeeping --outbox-days 7 --processed-days 30
    python -m agentecom.ops.housekeeping --dry-run
"""

import argparse
import asyncio
import json

from agentecom.core.outbox import run_outbox_housekeeping


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Purge aged PUBLISHED outbox_events and processed_events.")
    parser.add_argument("--outbox-days", type=int, default=None, help="Retention days for PUBLISHED outbox rows.")
    parser.add_argument("--processed-days", type=int, default=None, help="Retention days for processed_events rows.")
    parser.add_argument("--dry-run", action="store_true", help="Report counts without deleting rows.")
    args = parser.parse_args()

    stats = await run_outbox_housekeeping(
        outbox_retention_days=args.outbox_days,
        processed_retention_days=args.processed_days,
        dry_run=args.dry_run,
    )
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    asyncio.run(_main())
