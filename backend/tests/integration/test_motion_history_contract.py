"""Use the real API, synthetic samples, and two isolated PC workspaces."""

import importlib.util
from contextlib import closing
from threading import Lock

import pytest

if importlib.util.find_spec("rp1_monitor.motion_history") is None:
    pytest.skip("Requires the motion history PC source and tests", allow_module_level=True)

from rp1_monitor import ledger_evidence as evidence
from rp1_monitor import ledger_sync as ledger
from rp1_monitor import motion_history as history
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.ledger_download import BatchReader
from test_backup import Client, as_station, read
from test_motion_report_template import imported

SN, ROBOT = "SIM-REPORT", "SIM-PRINT"


class Reader(Client):
    system = "MFG"
    _ca_file = None

    def __init__(self, http):
        super().__init__(http)
        self.requests = []
        self._request_lock = Lock()
        self.corrupt_summary = False

    def call(self, method, path):
        assert method == "GET"
        self.requests.append(path)
        data = super().call(method, path)
        if self.corrupt_summary and "summary_ids=" in path:
            data["events"][0]["summary"]["entry"]["row"]["notes"] = "修改过的摘要"
        return data

    def check_cancel(self):
        pass


class BatchClient(Reader):
    def backup_reader(self, route):
        def get(path, expected):
            self.requests.append(path)
            reply = self.client.get(path)
            assert reply.status_code == 200 and len(reply.content) == expected
            return reply.content

        reader = BatchReader(self, route)
        reader._request = get
        return reader


@pytest.mark.parametrize("transport", [Reader, BatchClient])
def test_originals_from_verified_platform_without_a_robot_or_upload(
    business_app, tmp_path, transport
):
    http, app, login = business_app
    login("MFG_OPERATOR")
    http.headers["X-RP1-Client-Version"] = "0.4.6+20261228.1"
    as_station(app, http, "PC-01")
    api = Client(http)
    assert http.post(
        ledger.BASE + SN + "/identity", json={"robot_id": ROBOT, "archive_id": "arc"}
    ).is_success
    with closing(FactoryStore(tmp_path / "first")) as source:
        source.set_model_dof(SN, 24)
        for i, kind in enumerate(["standing", "standing", "walking", "stunt"]):
            imported(
                source,
                tmp_path,
                kind,
                source_kind="ros2",
                summary=True,
                axis_count=24,
                start_offset=60 * i,
            )
        row = next(r for r in source.report_rows(SN) if r["row_key"] == "SYS-009")
        source.save_report_edits(
            SN,
            [
                dict(
                    row_key="SYS-009",
                    source_token=row["source_token"],
                    fields=dict(verdict="通过"),
                    standing_review=dict(reviewer="隔离复核员", reason="依据工位日志复核"),
                )
            ],
        )
        ledger.ensure(source)
        ledger.record_local(source, SN)
        state = ledger.sync_backend(source, api, SN)
        backed = evidence.sync(source, api, SN, state, "tester")
        assert backed["complete"] and backed["counts"]["segment"] == 4, backed
        originals = {m["segment_id"]: m["sha256"] for m in source.list_segments(SN)}
    login("MFG_OPERATOR")
    as_station(app, http, "PC-02")
    before = read(http, SN)
    reader = transport(http)
    with closing(FactoryStore(tmp_path / "target")) as target:
        target.set_model_dof(SN, 24)
        reader.corrupt_summary = True
        preview = history.refresh(target, SN, client=reader)
        assert len(preview.visible("standing")) == 2, preview.issues
        assert preview.platform_count == 4 and preview.before == 0
        assert preview.review_issue and not preview.platform_standing
        assert not history.standing_evidence(target, SN, None, preview)
        assert not target.list_segments(SN)
        reader.corrupt_summary = False
        restored = history.refresh(target, SN, client=reader, sync=True)
        assert not restored.failed and restored.restored == {"platform": 4, "robot": 0}, restored
        assert {m["segment_id"]: m["sha256"] for m in target.list_segments(SN)} == originals
        assert all(i.local and i.duration for i in history.local_index(target, SN).items.values())
        assert not ledger.local_events(target, SN, SN + "#1")
        after = read(http, SN)
        assert before["basis_digest"] == after["basis_digest"] and not after["submissions"]
        pattern = "/backup/files/" if transport is Reader else "/backup/batch?"
        assert any(pattern in p for p in reader.requests)
        assert not any("presence" in p for p in reader.requests)
        target_row = next(r for r in target.report_rows(SN) if r["row_key"] == "SYS-009")
        assert target_row["verdict"] != "通过"
        shown = history.standing_evidence(target, SN, target_row, restored)
        assert shown and shown["verdict"] == "通过" and shown["reviewer"] == "隔离复核员", shown
        assert len(shown["linked"]) == 2 and "平台" in shown["origin"]
        # A later ledger sync must not turn read-only recovery into a new retest.
        ledger.sync_backend(target, api, SN, upload=False)
        generated = ledger.record_local(target, SN, client=api, seen_ids=set())
        assert not generated, [(e["row_key"], e["verdict"]) for e in generated]
        target.save_report_edits(
            SN,
            [
                dict(
                    row_key="SYS-009",
                    source_token=target_row["source_token"],
                    fields=dict(verdict="不通过"),
                    standing_review=dict(reviewer="本机复核员", reason="本站复核未通过"),
                )
            ],
        )
        local = next(r for r in target.report_rows(SN) if r["row_key"] == "SYS-009")
        assert history.standing_evidence(target, SN, local, restored)["verdict"] == "不通过"
        changed = ledger.record_local(target, SN, client=api)
        assert [(e["row_key"], e["verdict"]) for e in changed] == [("SYS-009", "不通过")]


def test_partial_upload_is_queryable_but_never_attested_as_complete(business_app, tmp_path):
    http, app, login = business_app
    login("MFG_OPERATOR")
    http.headers["X-RP1-Client-Version"] = "0.4.6+20261228.1"
    as_station(app, http, "PC-01")
    api = Client(http)
    assert http.post(
        ledger.BASE + SN + "/identity", json=dict(robot_id=ROBOT, archive_id="test")
    ).is_success
    with closing(FactoryStore(tmp_path / "station")) as desk:
        desk.set_model_dof(SN, 24)
        imported(desk, tmp_path, "standing", summary=True, source_kind="ros2", axis_count=24)
        ledger.ensure(desk)
        ledger.record_local(desk, SN)
        state = ledger.sync_backend(desk, api, SN)
        partial = evidence.sync(
            desk, api, SN, state, "tester", observer_issues=["无线记录需复核" + "待" * 300]
        )
        assert (
            partial["fingerprint"] and not partial["complete"] and len(partial["missing"][0]) == 256
        )
        assert ledger.submission_issue(state, partial)
        with app.state.engine.connect() as conn:
            assert not conn.exec_driver_sql(
                "SELECT count(*) FROM mfg_ledger_backup_confirmations"
            ).scalar()
        with closing(FactoryStore(tmp_path / "second")) as second:
            second.set_model_dof(SN, 24)
            restored = history.refresh(second, SN, client=Reader(http), sync=True)
            assert restored.restored["platform"] == 1 and not restored.failed
        again = evidence.sync(desk, api, SN, state, "tester")
        assert again["complete"] and not again["uploaded"] and again["reused"]
        with app.state.engine.connect() as conn:
            assert (
                conn.exec_driver_sql(
                    "SELECT count(*) FROM mfg_ledger_backup_confirmations"
                ).scalar()
                == 1
            )
        assert not read(http, SN)["submissions"]
