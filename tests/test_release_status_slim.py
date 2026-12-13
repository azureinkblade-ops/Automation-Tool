"""list_release_jobs(slim=True) drops payload["completion"] (the status endpoint hang) and nothing else."""
import json
import sqlite3

import automation_db
import release_automation


BIG = {"completed": True, "ledger": "x" * 50_000}


def _seed(tmp_path):
    specs = [("EN", 1, "inner_disciple", "2026-12-01"), ("EN", 2, "inner_disciple", "2026-12-02"),
             ("HP", 3, "royal_road", "2026-12-03")]
    automation_db.enqueue_release_jobs(tmp_path, [{"abbr": a, "chapter": c, "stage": s, "scheduledFor": d, "date": d} for a, c, s, d in specs])
    jobs = automation_db.list_release_jobs(tmp_path)
    first = jobs[0]
    automation_db.update_release_job(tmp_path, first["jobId"], "verified",
                                     payloadUpdates={"completion": BIG, "editUrl": "https://example.test/e"})
    return first["jobId"]


def test_slim_drops_only_completion(tmp_path):
    jid = _seed(tmp_path)
    full = {j["jobId"]: j for j in automation_db.list_release_jobs(tmp_path)}
    slim = {j["jobId"]: j for j in automation_db.list_release_jobs(tmp_path, slim=True)}
    assert full[jid]["completion"] == BIG
    assert "completion" not in slim[jid]
    assert set(full) == set(slim)
    for k, job in slim.items():
        expected = {a: b for a, b in full[k].items() if a != "completion"}
        assert job == expected
    assert slim[jid]["editUrl"] == "https://example.test/e" and slim[jid]["status"] == "verified"


def test_slim_default_is_off_and_filters_still_work(tmp_path):
    jid = _seed(tmp_path)
    assert "completion" in next(j for j in automation_db.list_release_jobs(tmp_path) if j["jobId"] == jid)
    pending = automation_db.list_release_jobs(tmp_path, statuses=["pending"], slim=True, limit=1)
    assert len(pending) == 1 and pending[0]["status"] == "pending"


def test_slim_malformed_payload_behaves_like_full_read(tmp_path):
    """The SQL json_remove is guarded by json_valid, so a bad row fails in loads_json exactly as before."""
    import pytest
    jid = _seed(tmp_path)
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    c.execute("update release_automation_jobs set payload_json='{not json' where job_id=?", (jid,))
    c.commit(); c.close()
    with pytest.raises(ValueError):
        automation_db.list_release_jobs(tmp_path)
    with pytest.raises(ValueError):
        automation_db.list_release_jobs(tmp_path, slim=True)


def test_release_status_uses_slim_and_stays_small(tmp_path, monkeypatch):
    jid = _seed(tmp_path)
    monkeypatch.setattr(release_automation, "ROOT", tmp_path)
    monkeypatch.setattr(release_automation, "_load_release_automation_runtime", lambda: {})
    status = release_automation.release_automation_status()
    assert status["ok"] and status["total"] == 3 and status["counts"]["verified"] == 1
    blob = json.dumps(status)
    assert '"completion"' not in blob and "x" * 1000 not in blob
    last = next(s for s in status["stageProgress"] if s["stage"] == "inner_disciple")["lastVerified"]
    assert last["jobId"] == jid and last["abbr"] == "EN" and last["chapter"] == 1 and last["scheduledFor"]


def _traced(tmp_path, monkeypatch, **kwargs):
    """Run list_release_jobs and return (result, SQL statements that read release_automation_jobs rows)."""
    seen = []
    real_connect = automation_db.connect

    def connect(root):
        conn = real_connect(root)
        conn.set_trace_callback(lambda sql: seen.append(sql))
        return conn

    monkeypatch.setattr(automation_db, "connect", connect)
    result = automation_db.list_release_jobs(tmp_path, **kwargs)
    monkeypatch.setattr(automation_db, "connect", real_connect)
    selects = [" ".join(s.split()) for s in seen if "FROM release_automation_jobs" in s and s.lstrip().upper().startswith("SELECT")]
    return result, selects


def test_slim_matches_full_keys_values_and_types(tmp_path):
    _seed(tmp_path)
    full = automation_db.list_release_jobs(tmp_path, limit=5000)
    slim = automation_db.list_release_jobs(tmp_path, limit=5000, slim=True)
    assert [j["jobId"] for j in slim] == [j["jobId"] for j in full] and len(full) == 3
    for f, s in zip(full, slim):
        expected = {k: v for k, v in f.items() if k != "completion"}
        assert list(s.keys()) == list(expected.keys())
        assert s == expected
        assert {k: type(v) for k, v in s.items()} == {k: type(v) for k, v in expected.items()}


def test_slim_sql_never_selects_raw_payload_json(tmp_path, monkeypatch):
    _seed(tmp_path)
    _, slim_sql = _traced(tmp_path, monkeypatch, slim=True)
    assert len(slim_sql) == 1
    sql = slim_sql[0]
    select_list = sql.split(" FROM ", 1)[0]
    assert "SELECT *" not in select_list and ", *" not in select_list
    assert "json_remove(payload_json" in select_list
    # payload_json only appears inside the json_valid/json_remove expressions, never as a bare selected column.
    # The json_valid-guarded ELSE payload_json only applies to malformed rows (kept so they fail exactly as before).
    bare = (select_list.replace("json_valid(payload_json)", "").replace("json_remove(payload_json, '$.completion')", "")
            .replace("ELSE payload_json END AS payload_slim", ""))
    assert "payload_json" not in bare, select_list
    _, full_sql = _traced(tmp_path, monkeypatch)
    assert len(full_sql) == 1 and full_sql[0].startswith("SELECT *, payload_json AS payload_slim")


def test_slim_column_list_covers_schema_except_payload(tmp_path):
    automation_db.init_db(tmp_path)
    c = sqlite3.connect(str(tmp_path / "automation_state.db"))
    cols = [r[1] for r in c.execute("PRAGMA table_info(release_automation_jobs)")]
    c.close()
    listed = [x.strip() for x in automation_db.RELEASE_JOB_NON_PAYLOAD_COLUMNS.split(",")]
    assert "payload_json" in cols and "payload_json" not in listed
    assert listed == [x for x in cols if x != "payload_json"]
