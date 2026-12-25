"""Read-only preview. Run python -m app.preview_ledger --sn SN --cycle 1 [--events]."""

import argparse
import json

from sqlalchemy import create_engine

from app.config import settings
from app.services import ledger_core as core
from app.services import robot_ledger as ledger
from app.services.business_db import many


def preview(cycle, events, context, *, detail=False):
    cid = cycle["cycle_id"]
    states = core.project(events, cid, **context)
    catalog = core.catalog_for(ledger.PROJECT_ROWS, cycle["model"])
    counts, lines, overall = ledger.counts(catalog, states, core.readiness(catalog, states))
    old = {r["row_key"]: r for r in cycle.get("rows") or []}
    changes = {
        line["row_key"]: [old.get(line["row_key"], {}).get("original"), line["original"]]
        for line in lines
        if old.get(line["row_key"], {}).get("original") != line["original"]
    }
    result = dict(
        cycle_id=cid,
        event_count=len(events),
        basis_digest=core.basis_digest(events, cid),
        before={k: cycle.get(k) for k in ("passed", "conflicts", "pending")},
        after=counts,
        changed=changes,
        overall=overall,
        verified_reviews=context["reviewed"],
        selection_digest=core.selection_digest(states),
    )
    if detail:
        result["effective"] = {
            k: dict(
                head=r["head"], verdict=r["verdict"], warning=r["warning"], frontier=r["frontier"]
            )
            for k, r in states.items()
        }
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    pick = parser.add_mutually_exclusive_group(required=True)
    pick.add_argument("--sn")
    pick.add_argument("--all", action="store_true")
    parser.add_argument("--cycle", type=int)
    parser.add_argument("--events", action="store_true")
    args = parser.parse_args()
    with create_engine(settings().database_url.get_secret_value()).connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        for cycle in many(
            conn,
            """SELECT c.cycle_id,c.sn,c.n,coalesce(p.model,c.model) AS model,
          p.rows,p.passed,p.pending,p.conflicts FROM mfg_ledger_cycles c
          LEFT JOIN mfg_ledger_progress p USING(cycle_id)
          WHERE (CAST(:sn AS text) IS NULL OR c.sn=:sn) AND (CAST(:n AS int) IS NULL OR c.n=:n)
          ORDER BY c.cycle_id""",
            sn=args.sn,
            n=args.cycle,
        ):
            events = ledger.events_for(conn, cycle["cycle_id"])
            result = preview(
                cycle, events, ledger.projection_context(conn, cycle, events), detail=args.events
            )
            print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        conn.rollback()


if __name__ == "__main__":
    main()
