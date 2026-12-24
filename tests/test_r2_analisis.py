"""Round-2 audit of the analysis lane: each test pins one defect that was reproduced first."""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, update

import app.analysis as analysis_module
import app.db
from app import auth
from app.analysis import load_tables, mark_analysis, retention_sweep
from app.db import SessionLocal
from app.explore import owner_share_info
from app.models import Analysis, AnalysisFile, AnalysisShare, Dataset, User
from tests.test_analysis_settings import _create_authenticated_user, _upload_and_commit_sample
from tests.test_delete_list_inputs import _install_fake_engine
from tests.test_mark_primary import _create_analysis, _create_dataset, _create_user, _login, _primary_at

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _analyze(client: TestClient, dataset_id: int, **kwargs):
    return client.post(f"/datasets/{dataset_id}/analyze", follow_redirects=False, **kwargs)


def _newest() -> Analysis:
    with SessionLocal() as db:
        row = db.scalars(select(Analysis).order_by(Analysis.id.desc())).first()
        assert row is not None
        db.expunge(row)
        return row


def _seed(client: TestClient, **values) -> tuple[int, int]:
    user_id = _login(client, "r2@example.test")
    dataset_id = _create_dataset(user_id)
    analysis_id = _create_analysis(user_id, dataset_id, status=values.pop("status", "done"))
    with SessionLocal() as db:
        row = db.get(Analysis, analysis_id)
        for name, value in values.items():
            setattr(row, name, value)
        db.commit()
    return dataset_id, analysis_id


def _statements(run) -> list[str]:
    seen: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    engine = app.db.get_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        run()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return seen


# --- delete lists -----------------------------------------------------------------------------


def test_delete_list_saved_with_a_bom_runs_and_removes_the_right_rows(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    uploaded = "\ufeff3\r\n7\r\n".encode("utf-8")

    _analyze(client, dataset_id, files={"pdfile": ("hapus.txt", uploaded)})

    run = _newest()
    assert run.status == "done", run.error
    with SessionLocal() as db:
        rows = load_tables(db.get(Analysis, run.id))["person_table.csv"]
        stored = db.scalars(
            select(AnalysisFile).where(
                AnalysisFile.analysis_id == run.id, AnalysisFile.filename == "input_pdfile.TXT"
            )
        ).one()
        assert gzip.decompress(stored.content_gzip) == uploaded
    status_at = rows[1].index("STATUS")
    assert sorted(row[0] for row in rows[2:] if row[status_at] == "deleted") == ["3", "7"]


@pytest.mark.parametrize(
    "field, content, expected",
    [
        ("pdfile", b"3,7\n", "bukan bilangan bulat"),
        ("pdfile", b"9999\n", "di luar rentang 1 sampai 300"),
        ("idfile", b"41\n", "di luar rentang 1 sampai 40"),
    ],
)
def test_unusable_delete_list_is_refused_in_indonesian_before_a_run(
    client: TestClient, field, content, expected
):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)

    resp = _analyze(client, dataset_id, files={field: ("hapus.csv", content)})

    assert resp.status_code == 422
    assert expected in resp.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Analysis.id))) == 0


def test_number_inside_a_delete_list_comment_does_not_drop_an_anchor(client: TestClient):
    """The engine skips # lines, so an item named only in a comment keeps its anchor."""
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)

    _analyze(
        client,
        dataset_id,
        files={"idfile": ("hapus.txt", b"# 1 dipertahankan\n5\n"), "anchors": ("j.txt", b"1 0.5\n")},
    )

    run = _newest()
    assert run.status == "done", run.error
    with SessionLocal() as db:
        items = load_tables(db.get(Analysis, run.id))["item_table_15.1.csv"]
    assert items[2][3] == "0.50" and items[2][-1] == "kept"
    assert json.loads(run.params_json)["anchors"]["used"] == 1


def test_failed_run_with_a_delete_list_is_not_retried_without_it(client: TestClient):
    entry = {"name": "hapus.txt", "sha256": "a" * 64, "rows": 2, "bytes": 4}
    dataset_id, analysis_id = _seed(
        client, status="failed", error="x", params_json=json.dumps({"pdfile": entry})
    )

    html = client.get(f"/analyses/{analysis_id}").text

    assert f'action="/datasets/{dataset_id}/analyze"' not in html
    assert f'href="/datasets/{dataset_id}/analysis-settings"' in html


# --- settings form ----------------------------------------------------------------------------


def test_rejected_settings_keep_mode_digits_and_inherited_anchors(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    _analyze(client, dataset_id, files={"anchors": ("jangkar.txt", b"1 0.5\n")})
    anchored = _newest().id

    form = {"misfit": "9", "mode": "exact", "digits": "4", "inherit_anchors": str(anchored)}
    resp = _analyze(client, dataset_id, data=form)

    assert resp.status_code == 422
    assert re.search(r'<option value="exact"\s+selected', resp.text)
    assert re.search(r'<option value="4"\s+selected', resp.text)
    assert re.search(rf'name="inherit_anchors" value="{anchored}"\s+checked', resp.text)

    del form["inherit_anchors"]
    unticked = _analyze(client, dataset_id, data=form)
    assert re.search(rf'name="inherit_anchors" value="{anchored}"\s*>', unticked.text)


def test_settings_page_does_not_unpack_the_response_matrix(client: TestClient, monkeypatch):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)

    def refuse(*args, **kwargs):
        raise AssertionError("the settings page must not decompress the matrix")

    monkeypatch.setattr("app.analyze.effective_person_labels", refuse)
    assert client.get(f"/datasets/{dataset_id}/analysis-settings").status_code == 200


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_enter_inside_the_picker_does_not_submit_the_settings_form():
    """The dialog lives inside the form, so an unhandled Enter starts the analysis."""
    script = """
    const fs = require('fs');
    const on = {};
    const el = () => ({
      hidden: false, value: '', action: 'http://x/datasets/1/analyze',
      addEventListener() {}, querySelector: () => el(), querySelectorAll: () => [],
    });
    const dialog = Object.assign(el(), { addEventListener: (name, fn) => { on[name] = fn; } });
    global.document = {
      addEventListener: (name, fn) => fn(),
      getElementById: (id) => (id === 'picker-dialog' ? dialog : el()),
      querySelector: (s) => (s === 'form.upload-form' ? el() : null),
      querySelectorAll: () => [],
    };
    eval(fs.readFileSync(process.argv[1], 'utf8'));
    const press = (tagName, type) => {
      let stopped = false;
      on.keydown({ key: 'Enter', target: { tagName, type }, preventDefault() { stopped = true; } });
      return stopped;
    };
    console.log(JSON.stringify([press('INPUT', 'search'), press('INPUT', 'number'),
                                press('BUTTON', 'button'), press('INPUT', 'file')]));
    """
    out = subprocess.run(
        ["node", "-e", script, str(STATIC / "settings-picker.js")],
        capture_output=True, text=True, timeout=30,
    )
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == [True, True, False, False]


# --- running the engine -----------------------------------------------------------------------


def test_binary_con_without_a_key_gives_the_same_result_as_no_con(client: TestClient):
    """CODES = 01 describes the uploaded tokens, but an unkeyed matrix is stored re-lettered."""
    _create_authenticated_user(client)
    csv = b"id,q1,q2,q3\nP1,1,0,1\nP2,0,1,1\nP3,1,1,0\nP4,0,0,1\nP5,1,0,0\n"
    tables = []
    for con in (None, b"&INST\nCODES = 01\nMISSCORE = -1\n&END\n"):
        files = {"data": ("a.csv", csv, "text/csv")}
        if con:
            files["con"] = ("a.con", con, "text/plain")
        up = client.post("/datasets", files=files, follow_redirects=False)
        assert up.status_code == 303
        dataset_id = int(up.headers["location"].split("/")[-1].split("?")[0])
        commit = client.post(
            f"/datasets/{dataset_id}/commit",
            data={"t0": "1", "m0": "correct", "t1": "0", "m1": "incorrect"},
            follow_redirects=False,
        )
        assert commit.status_code == 303
        _analyze(client, dataset_id)
        run = _newest()
        assert run.status == "done", run.error
        with SessionLocal() as db:
            tables.append(load_tables(db.get(Analysis, run.id)))
    assert tables[0] == tables[1]


def test_internal_errors_never_reach_the_page(client: TestClient, monkeypatch):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    secret = "/tmp/raschlab_x/data.prn at ep-neon.example"

    def crash(*args, **kwargs):
        raise RuntimeError(secret)

    monkeypatch.setattr(analysis_module, "run_analyze", crash)
    _analyze(client, dataset_id)
    engine_crash = _newest()

    _install_fake_engine(monkeypatch)
    monkeypatch.setattr(analysis_module, "AnalysisFile", crash)
    _analyze(client, dataset_id)
    storage_crash = _newest()

    assert storage_crash.id != engine_crash.id
    for run in (engine_crash, storage_crash):
        assert run.status == "failed"
        assert run.error and secret not in run.error
        assert secret not in client.get(f"/analyses/{run.id}").text


def test_failed_run_is_not_announced_as_started(client: TestClient):
    _, analysis_id = _seed(client, status="failed", error="x")
    html = client.get(f"/analyses/{analysis_id}?msg=analyzed").text
    assert "Analisis Gagal" in html
    assert "Analisis berhasil dimulai" not in html


# --- results list -----------------------------------------------------------------------------


def test_results_list_shows_wib_on_a_utc_server(client: TestClient, monkeypatch):
    # 2026-12-23 18:30 UTC is already 24 December in Jakarta.
    _seed(client, finished_at=1798050600)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        html = client.get("/analyses").text
    finally:
        monkeypatch.undo()
        time.tzset()
    assert "2026-12-24 01:30 WIB" in html
    assert "2026-12-23 18:30" not in html


def test_account_and_share_dates_use_wib_on_a_utc_server(client: TestClient, monkeypatch):
    _seed(client, created_at=1798050600)
    analysis = _newest()
    with SessionLocal() as db:
        db.get(User, analysis.user_id).created_at = 1798050600
        db.add(
            AnalysisShare(
                analysis_id=analysis.id, user_id=analysis.user_id, token_hash="t", password_hash="p",
                created_at=1798050600, expires_at=4102441200,  # 2099-12-31 23:00 UTC
            )
        )
        db.commit()
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        html = client.get("/account").text
        with SessionLocal() as db:
            share = owner_share_info(db, analysis.id)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert html.count("2026-12-24") == 2
    assert "2026-12-23" not in html
    assert share == {"expires_label": "2100-01-01 06:00 WIB"}


def test_result_pages_do_not_fetch_the_dataset_blobs(client: TestClient):
    """One list row used to pull the whole upload and matrix out of Postgres."""
    dataset_id, analysis_id = _seed(client, status="running")
    _create_analysis(_newest().user_id, dataset_id)

    def visit():
        for url in ("/analyses", f"/analyses/{analysis_id}", f"/datasets/{dataset_id}/analysis-settings"):
            assert client.get(url).status_code == 200

    fetched = [s for s in _statements(visit) if "raw_gzip" in s or "matrix_gzip" in s]
    assert fetched == []


# --- retention --------------------------------------------------------------------------------


def _expiring(now: int, filename: str = "ujian.csv") -> int:
    user_id = _create_user("kedaluwarsa@example.test")
    analysis_id = _create_analysis(user_id, _create_dataset(user_id, filename))
    with SessionLocal() as db:
        db.get(Analysis, analysis_id).expires_at = now + 5 * 86400
        db.commit()
    return analysis_id


def test_two_overlapping_sweeps_send_one_notice(monkeypatch):
    """Two instances wake up together: the second sweep runs while the first is sending."""
    now = 1_700_000_000
    analysis_id = _expiring(now)
    sent = []

    def send(**kwargs):
        sent.append(kwargs["to"])
        if len(sent) == 1:
            with SessionLocal() as other:
                retention_sweep(other, now=now)

    monkeypatch.setattr(auth, "send_email", send)
    with SessionLocal() as db:
        assert retention_sweep(db, now=now)["notified"] == 1
        assert db.get(Analysis, analysis_id).notice_sent_at == now
    assert sent == ["kedaluwarsa@example.test"]


def test_notice_escapes_the_uploaded_filename(sent_emails):
    now = 1_700_000_000
    _expiring(now, "nilai<kelas 7>.csv")
    with SessionLocal() as db:
        retention_sweep(db, now=now)
    assert "nilai&lt;kelas 7&gt;.csv" in sent_emails[0][2]


# --- the version-in-use mark ------------------------------------------------------------------


def test_marking_from_a_stale_session_still_leaves_exactly_one_mark():
    user_id = _create_user()
    dataset_id = _create_dataset(user_id)
    first = _create_analysis(user_id, dataset_id, primary_at=1_600_000_000)
    second = _create_analysis(user_id, dataset_id)

    with SessionLocal() as slow:
        stale = slow.get(Analysis, first)
        assert stale.primary_at is not None
        with SessionLocal() as fast:
            mark_analysis(fast, fast.get(Analysis, second), True)
        mark_analysis(slow, stale, True)

    assert _primary_at(first) is not None
    assert _primary_at(second) is None


# --- second reader ----------------------------------------------------------------------------

KEYED = b"id,q1,q2,q3\nP1,A,B,A\nP2,D,A,A\nP3,A,D,B\nP4,C,A,D\nP5,A,A,C\nP6,B,C,A\n"


def _run_csv(client: TestClient, csv: bytes, con: bytes | None, **commit) -> list[tuple[str, str]]:
    """Upload, commit and analyse; returns (TOTAL SCORE, TOTAL COUNT) per item."""
    files = {"data": ("a.csv", csv, "text/csv")}
    if con:
        files["con"] = ("a.con", con, "text/plain")
    upload = client.post("/datasets", files=files, follow_redirects=False)
    dataset_id = int(re.search(r"/datasets/(\d+)", upload.headers["location"])[1])
    assert client.post(f"/datasets/{dataset_id}/commit", data=commit, follow_redirects=False).status_code == 303
    _analyze(client, dataset_id)
    with SessionLocal() as db:
        run = db.scalars(select(Analysis).order_by(Analysis.id.desc())).first()
        assert (run.dataset_id, run.status, run.error) == (dataset_id, "done", None)
        return [(row[1], row[2]) for row in load_tables(run)["item_table_15.1.csv"][2:]]


@pytest.mark.parametrize("codes", [b"", b"CODES = ABCDE\n"], ids=["no CODES", "CODES"])
def test_a_real_key_of_only_a_keeps_misscore(client, codes):
    """Same data, key and MISSCORE; the only difference is where the key was written."""
    _create_authenticated_user(client)
    in_file = _run_csv(client, KEYED, b"&INST\nKEY1 = AAA\n" + codes + b"MISSCORE = D\n&END\n", key="AAA")
    typed = _run_csv(client, KEYED, b"&INST\n" + codes + b"MISSCORE = D\n&END\n", key="AAA")
    assert typed == in_file


def test_without_a_key_misscore_is_ignored_even_when_codes_look_the_same(client):
    _create_authenticated_user(client)
    csv = b"id,q1,q2,q3\nP1,B,A,B\nP2,A,B,B\nP3,B,B,A\nP4,A,A,B\nP5,B,A,A\n"
    classes = {"t0": "B", "m0": "correct", "t1": "A", "m1": "incorrect"}
    plain = _run_csv(client, csv, None, **classes)
    assert _run_csv(client, csv, b"&INST\nCODES = AB\nMISSCORE = A\n&END\n", **classes) == plain


def test_refused_settings_name_the_files_to_choose_again(client):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    _analyze(client, dataset_id, files={"anchors": ("lama.txt", b"1 0.5\n")})
    page = _analyze(
        client,
        dataset_id,
        data={"misfit": "9", "inherit_anchors": str(_newest().id)},
        files={"anchors": ("baru.txt", b"1 2.5\n"), "pdfile": ("hapus.txt", b"3\n")},
    )
    assert page.status_code == 422
    assert "Pilih ulang berkas yang tadi diunggah: hapus.txt, baru.txt." in page.text
    assert not re.search(r'name="inherit_anchors"[^>]* checked', page.text)


def test_delete_list_of_only_comments_is_refused(client):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    resp = _analyze(client, dataset_id, files={"pdfile": ("hapus.txt", b"#3\n#7\n")})
    assert resp.status_code == 422
    assert "tidak memuat nomor" in resp.text


def test_anchor_source_beyond_the_id_column_is_ignored(client):
    """SQLite accepts the number; Postgres answered it with a server error."""
    dataset_id = _create_dataset(_login(client, "besar@example.test"))
    resp = _analyze(client, dataset_id, data={"misfit": "9", "inherit_anchors": "99999999999"})
    assert resp.status_code == 422


def test_result_pages_and_downloads_do_not_load_the_stored_files(client):
    _create_authenticated_user(client)
    dataset_id = _upload_and_commit_sample(client)
    loads: list[str] = []

    def record(conn, cursor, statement, *_):
        if statement.lstrip().upper().startswith("SELECT"):
            loads.extend(re.findall(r"datasets\.(raw_gzip|matrix_gzip)", statement))

    engine = app.db.get_engine()
    event.listen(engine, "before_cursor_execute", record)
    _analyze(client, dataset_id)
    run = _newest()
    assert (run.status, loads) == ("done", ["matrix_gzip"])  # the run itself reads the matrix once
    loads.clear()
    for path in ("explore", "explore?view=partisipan", "export?table=butir"):
        assert client.get(f"/analyses/{run.id}/{path}").status_code == 200
    assert loads == []


def test_notice_is_sent_again_after_an_instance_died_while_sending(monkeypatch):
    now = 1_700_000_000
    _expiring(now)

    def killed(**_):
        raise KeyboardInterrupt

    monkeypatch.setattr(auth, "send_email", killed)
    with SessionLocal() as db, pytest.raises(KeyboardInterrupt):
        retention_sweep(db, now=now)

    sent = []
    monkeypatch.setattr(auth, "send_email", lambda **kwargs: sent.append(kwargs["to"]))
    for later, expected in ((60, 0), (6 * 3600, 1), (12 * 3600, 1)):
        with SessionLocal() as db:
            retention_sweep(db, now=now + later)
        assert len(sent) == expected


@pytest.mark.parametrize("discarded", [0, 1], ids=["the one being sent", "the next one"])
def test_file_discarded_during_a_failed_notice_does_not_stop_the_sweep(monkeypatch, discarded):
    now = 1_700_000_000
    ids = []
    for i in range(3):
        user_id = _create_user(f"r{i}@example.test")
        ids.append(_create_analysis(user_id, _create_dataset(user_id)))
    with SessionLocal() as db:
        db.execute(update(Analysis).values(expires_at=now + 5 * 86400))
        db.commit()
    tried = []

    def send(**kwargs):
        tried.append(kwargs["to"])
        if len(tried) == 1:
            with SessionLocal() as other:
                other.execute(delete(Analysis).where(Analysis.id == ids[discarded]))
                other.commit()
            raise RuntimeError("resend 500")

    monkeypatch.setattr(auth, "send_email", send)
    with SessionLocal() as db:
        retention_sweep(db, now=now)
    assert tried[-1] == "r2@example.test"


def _together(*jobs) -> None:
    barrier, errors = threading.Barrier(len(jobs)), []

    def run(job):
        try:
            job(barrier)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(job,)) for job in jobs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert errors == []


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="needs a server that runs two writers at once")
def test_two_instances_at_once_on_postgres(monkeypatch):
    now = 1_700_000_000
    user_id = _create_user("banyak@example.test")
    dataset_id = _create_dataset(user_id)
    ids = [_create_analysis(user_id, dataset_id) for _ in range(12)]
    with SessionLocal() as db:
        db.execute(update(Analysis).values(expires_at=now + 5 * 86400))
        db.commit()
    sent = []
    monkeypatch.setattr(auth, "send_email", lambda **kwargs: sent.append(kwargs["to"]))

    def sweep(barrier):
        with SessionLocal() as db:
            barrier.wait(30)
            retention_sweep(db, now=now)

    _together(sweep, sweep)
    assert len(sent) == len(ids)

    def marker(target):
        def job(barrier):
            for _ in range(20):
                with SessionLocal() as db:
                    row = db.get(Analysis, target)
                    barrier.wait(30)
                    mark_analysis(db, row, True)

        return job

    _together(marker(ids[0]), marker(ids[-1]))
    with SessionLocal() as db:
        assert db.scalar(select(func.count(Analysis.id)).where(Analysis.primary_at.isnot(None))) == 1
