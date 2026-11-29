import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.services.result_csv import FIELDS
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

script = Path(__file__).resolve().parents[3] / "scripts/migrate_from_reliability_platform.py"
spec = importlib.util.spec_from_file_location("legacy_import_script", script)
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def legacy_db():
    url = make_url(os.environ["MFG_TEST_DATABASE_URL"])
    admin = create_engine(url, isolation_level="AUTOCOMMIT")
    name = "test_m9_" + uuid4().hex
    with admin.connect() as c:
        c.exec_driver_sql(f'CREATE DATABASE "{name}"')
    engine = create_engine(url.set(database=name))
    try:
        with engine.begin() as c:
            c.exec_driver_sql("""CREATE SCHEMA integration;
              CREATE TABLE integration.robot_result_source(source_id text PRIMARY KEY,owner_id bigint,created_at timestamptz DEFAULT now());
              CREATE TABLE integration.factory_robot_presence(source_id text,robot_id text,serial_number text,model text,
              station_name text,source_kind text,online boolean,data_fresh boolean,observed_at timestamptz,last_seen_at timestamptz);
              CREATE TABLE integration.robot_result_archive(id bigint PRIMARY KEY,public_id uuid,source_id text,robot_id text,owner_id bigint,
              protocol text,source_kind text,serial_number text,model text,filename text,size_bytes int,sha256 text,verified boolean,
              completed boolean,reason text,columns jsonb,row_count int,status text,revision int,previous_archive_id bigint,created_at timestamptz DEFAULT now());
              CREATE TABLE integration.robot_result_row(id bigint,archive_id bigint,source_id text,record_id text,version int,serial_number text,
              model text,suite text,level text,case_code text,original_check_id text,test_name text,verdict text,cell_values jsonb,row_sha256 text,created_at timestamptz DEFAULT now());
              CREATE TABLE integration.robot_result_review(archive_id bigint,revision int,actor_id bigint,decision text,reason text,created_at timestamptz DEFAULT now());""")
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as c:
            c.exec_driver_sql(f'DROP DATABASE "{name}"')
        admin.dispose()


def test_dry_run_confirm_idempotence_hash_and_source_preservation(
    business_app, legacy_db, tmp_path, monkeypatch
):
    _, app, _ = business_app
    src = tmp_path / "source"
    dst = tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    uid = str(uuid4())
    cells = [
        "fixture-id",
        "PC",
        "SN-001",
        "24轴",
        "SYS",
        "工厂",
        "项目",
        "SYS-001",
        "",
        "基础自检",
        "",
        "",
        "人员",
        "合成回执",
        "标准",
        "通过",
        "simulated",
    ]
    csv_file = io.StringIO(newline="")
    writer = csv.writer(csv_file)
    writer.writerows([FIELDS, cells])
    raw = csv_file.getvalue().encode("utf-8-sig")
    artifact = src / (uid + ".csv")
    artifact.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    with legacy_db.begin() as conn:
        conn.execute(
            text("INSERT INTO integration.robot_result_source(source_id,owner_id) VALUES('PC',42)")
        )
        conn.execute(
            text(
                "INSERT INTO integration.factory_robot_presence VALUES('PC','bot','SN-001','24轴','工位','simulated',false,false,now(),now())"
            )
        )
        conn.execute(
            text("""INSERT INTO integration.robot_result_archive VALUES(1,:id,'PC','bot',42,'reliability_v1','simulated','SN-001','24轴',
          'demo.csv',:n,:sha,true,true,'fixture',CAST(:fields AS jsonb),1,'APPROVED',2,NULL,now())"""),
            dict(id=uid, n=len(raw), sha=digest, fields=json.dumps(FIELDS)),
        )
        conn.execute(
            text("""INSERT INTO integration.robot_result_row VALUES(7,1,'PC','fixture-id',3,'SN-001','24轴','SYS','项目','SYS-001','',
          '基础自检','通过',CAST(:cells AS jsonb),:sha,now())"""),
            dict(
                cells=json.dumps(cells),
                sha=hashlib.sha256(json.dumps(cells, ensure_ascii=False).encode()).hexdigest(),
            ),
        )
        conn.execute(
            text(
                "INSERT INTO integration.robot_result_review VALUES(1,1,64,'APPROVE','合成意见',now())"
            )
        )
    monkeypatch.setenv("MFG_LEGACY_SOURCE_URL", legacy_db.url.render_as_string(hide_password=False))
    args = SimpleNamespace(
        include_simulated=False,
        execute=False,
        source_files=src,
        destination_files=dst,
        report=tmp_path / "exclude.json",
        confirm=None,
    )
    assert migration.run(args)["total"] == 0
    args.include_simulated = True
    args.report = tmp_path / "review.json"
    planned = migration.run(args)
    assert planned["total"] == 1 and planned["hash_mismatches"] == 0
    assert not list(dst.iterdir())
    args.execute = True
    args.confirm = "0" * 64
    with pytest.raises(ValueError, match="确认码"):
        migration.run(args)
    args.confirm = planned["report_sha256"]
    artifact.write_bytes(raw + b"!")
    with pytest.raises(ValueError, match="确认码"):
        migration.run(args)
    bad_args = SimpleNamespace(**vars(args))
    bad_args.report = tmp_path / "bad-file.json"
    bad_args.execute = False
    bad = migration.run(bad_args)
    assert bad["hash_mismatches"] == 1
    bad_args.confirm = bad["report_sha256"]
    bad_args.execute = True
    with pytest.raises(ValueError, match="校验错误"):
        migration.run(bad_args)
    artifact.write_bytes(raw)
    imported = migration.run(args)
    assert (
        imported["verified"] == imported["imported"] == 1
        and imported["units"][0]["model"] == "24轴"
    )
    assert migration.run(args)["skipped"] == 1
    with app.state.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT row_version FROM mfg_result_rows").scalar_one() == 3
        facts = conn.exec_driver_sql("SELECT facts FROM mfg_legacy_records").scalar_one()
        assert facts["review"]["reason"] == "合成意见" and facts["archive"]["public_id"] == uid
    assert artifact.read_bytes() == (dst / "legacy-060" / artifact.name).read_bytes() == raw
    assert len(list(src.iterdir())) == 1
