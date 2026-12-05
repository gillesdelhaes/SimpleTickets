"""
Repair first-response deadlines left on an old SLA policy (see
services.sla.repair_first_response_deadlines). Runs once automatically at
startup; this runs it by hand, e.g. after restoring an older backup.

    docker compose exec api python -m app.repair_sla --dry-run
    docker compose exec api python -m app.repair_sla
"""
import argparse
import asyncio

from app.database import AsyncSessionLocal
from app.services.sla import repair_first_response_deadlines


async def main(dry_run: bool) -> None:
    async with AsyncSessionLocal() as session:
        changed = await repair_first_response_deadlines(session, dry_run=dry_run)
        for c in changed:
            print(f"{c['ticket']}: first-response deadline {c['old']} -> {c['new']}")
        if dry_run:
            print(f"{len(changed)} ticket(s) would be repaired (dry run, nothing saved)")
        else:
            await session.commit()
            print(f"{len(changed)} ticket(s) repaired")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="show what would change, save nothing")
    asyncio.run(main(parser.parse_args().dry_run))
