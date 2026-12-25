"""Explicit operator decisions on a displayed set of immutable ledger events."""

from collections import Counter

from app.core.audit import audit
from app.core.errors import AppError
from app.services import ledger_core as core
from app.services.business_db import lock, many, query


def decided_heads(conn, cid, events, states):
    """Only a server-audited decision can settle a differing local edit."""
    candidates = {
        e["row_key"]: e["event_id"]
        for e in events
        if e["kind"] == "manual"
        and len(e["parents"]) >= 2
        and states.get(e["row_key"], {}).get("head") == e["event_id"]
    }
    if not candidates:
        return {}
    records = many(
        conn,
        """SELECT detail->'appended' AS ids FROM mfg_audit
                 WHERE action='ledger.decide' AND target=:cid""",
        cid=cid,
    )
    return {
        key: value
        for key, value in candidates.items()
        if any(r["ids"].get(key) == value for r in records)
    }


def offer(events, states, model, robot):
    from app.services.robot_ledger import summary_row

    if not robot or (model and not any(s["status"] == "冲突" for s in states.values())):
        return None
    by_id = {e["event_id"]: e for e in events}
    counts = Counter(f"{d}轴" for e in events if (d := summary_row(e).get("model_dof")) in (24, 28))
    choices = {}
    axes = set()
    for key, state in core.effective_for_report(states).items():
        if key == "SYS-001/deploy-version":
            continue
        if state["status"] == "冲突":
            ids = state["frontier"]
            if not 2 <= len(ids) <= core.MAX_PARENTS:
                return None
            times = {core.actual_time(by_id[i]) for i in ids}
            if None in times or len(times) != 1:
                return None
            if key in core.BOARD_GROUP:
                # The parent conclusion can be reviewed only within one intact batch.
                if (
                    key != "SYS-001"
                    or not state.get("board_batch")
                    or not all(
                        states.get(child, {}).get("board_batch") == state["board_batch"]
                        and states[child]["status"] == "有效"
                        and states[child]["verdict"] == "通过"
                        for child in core.BOARD_ROWS
                    )
                ):
                    return None
            choices[key] = sorted(ids)
        elif state.get("head"):
            ids = [state["head"]]
        else:
            continue
        for i in ids:
            event = by_id[i]
            row = summary_row(event)
            dof = row.get("model_dof")
            if (
                dof not in (24, 28)
                or row.get("robot_id") != robot
                or row.get("sample_id") != event["sn"]
                or row.get("row_key") != key
                or row.get("verdict") != event["verdict"]
                or core._invalid_identity(event, robot)
                or (key in choices and not (event["evidence"] or row.get("actual_result")))
            ):
                return None
            axes.add(f"{dof}轴")
    if len(axes) != 1 or (model and model not in axes) or (not model and len(counts) != 2):
        return None
    return dict(
        model=axes.pop(),
        needs_model=not model,
        counts=dict(counts),
        choices=choices,
        selection_digest=core.selection_digest(states),
    )


def decide(conn, sn, cid, body, user, station):
    from app.services import ledger_archive, sn_links
    from app.services import robot_ledger as ledger

    lock(conn, "ledger:" + sn)
    sn_links.guard(conn, sn)
    cycle = ledger.cycle_row(conn, cid, for_update=True)
    ident = ledger.identity(conn, sn)
    if (
        not cycle
        or cycle["state"] == "CLOSED"
        or ledger.latest_cycle(conn, sn)["cycle_id"] != cid
        or not ident
        or core.identity_digest(ident) != body.identity_digest
    ):
        raise AppError("ledger_identity_stale", "轮次或机器人已变化，请重新同步核对", 409)
    events = ledger.events_for(conn, cid)
    context = ledger.projection_context(conn, cycle, events)
    states = core.project(events, cid, **context)
    model = ledger.model_of(conn, cycle, events)
    offered = offer(events, states, model, context["robot"])
    if (
        not offered
        or body.basis_digest != core.basis_digest(events, cid)
        or body.selection_digest != offered["selection_digest"]
        or body.model != offered["model"]
        or body.choices.keys() != offered["choices"].keys()
        or any(i not in offered["choices"][k] for k, i in body.choices.items())
    ):
        raise AppError("ledger_basis_stale", "候选记录或机型已变化，请重新同步并选择", 409)
    by_id = {e["event_id"]: e for e in events}
    appended = []
    for key, selected in sorted(body.choices.items()):
        chosen = by_id[selected]
        ids = offered["choices"][key]
        appended.append(
            core.make_event(
                sn=sn,
                cycle_id=cid,
                row_key=key,
                kind="manual",
                operator=str(user["id"]),
                origin=station,
                parents=ids,
                verdict=chosen["verdict"],
                evidence=chosen["evidence"],
                summary=chosen["summary"],
                hlc=[max(by_id[i]["hlc"][0] for i in ids), 0, station],
            )
        )
    projected = core.project(events + appended, cid, **context)
    if any(projected[e["row_key"]]["head"] != e["event_id"] for e in appended) or (
        "SYS-001" in body.choices and core.board_issue(projected)
    ):
        raise AppError("ledger_basis_stale", "无法核实所选批次，请核对自检原件和子项", 409)
    rows = ledger_archive.checked_rows(
        core.effective_for_report(projected), events + appended, sn, body.model
    )
    robot, source, _, _ = ledger_archive.verified_snapshots(
        conn, cycle, body.model_dump(), ident, body.model, rows
    )
    ledger_archive.check_archive_scope(conn, sn, body.model, events + appended, rows, robot, source)
    if ledger.model_of(conn, cycle, events) != model:
        raise AppError("ledger_basis_stale", "核对期间计划机型已变化，请重新同步", 409)
    if offered["needs_model"]:
        query(
            conn,
            "UPDATE mfg_ledger_cycles SET model=:model WHERE cycle_id=:cid AND model IS NULL",
            model=body.model,
            cid=cid,
        )
    if appended:
        ledger.ingest(conn, sn, appended, user, station, body.identity_digest)
    else:
        ledger.refresh_progress(conn, ledger.cycle_row(conn, cid), events)
    ids = {e["row_key"]: e["event_id"] for e in appended}
    audit(
        conn,
        "ledger.decide",
        cid,
        actor=user["id"],
        detail={
            **body.model_dump(),
            "station": station,
            "prior_model": model,
            "candidates": offered["choices"],
            "appended": ids,
        },
    )
    return dict(sn=sn, cycle_id=cid, model=body.model, appended=ids)
