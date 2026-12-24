"""Tests for the two-page PDF summary (/analyses/{id}/ringkasan.pdf)."""

from __future__ import annotations

import csv
import io
import json
import math
import random
import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

import app.analysis
import app.summary_pdf as summary_pdf
from app.analysis import OUTPUT_FILES, load_tables
from app.db import SessionLocal
from app.models import Analysis, AnalysisFile, Dataset
from app.storage import compress
from app.summary_pdf import SummaryError, build_summary, is_keyed, render_pdf, summary_filename
from tests.test_analysis_routes import FIXTURES_DIR, _create_authenticated_user, _upload_and_commit_sample

DEMO = "sample_demo_30.csv"


def _analyze(client: TestClient, dataset_id: int, **form) -> int:
    resp = client.post(f"/datasets/{dataset_id}/analyze", data=form, follow_redirects=False)
    assert resp.status_code == 303, resp.text
    analysis_id = int(resp.headers["location"].split("/")[-1].split("?")[0])
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        assert analysis.status == "done", analysis.error
    return analysis_id


def _run(client: TestClient, name: str, content: bytes, commit: dict | None = None, **form) -> int:
    resp = client.post("/datasets", files={"data": (name, content, "text/csv")}, follow_redirects=False)
    assert resp.status_code == 303, resp.text
    dataset_id = int(resp.headers["location"].split("/")[-1].split("?")[0])
    if commit is None:
        # A file with a key row: the page prefills the key, every letter is scored against it.
        page = client.get(f"/datasets/{dataset_id}").text
        commit = {"key": re.search(r'name="key" value="([^"]*)"', page).group(1), "t0": "", "m0": "missing"}
    resp = client.post(f"/datasets/{dataset_id}/commit", data=commit, follow_redirects=False)
    assert resp.status_code == 303, resp.text
    return _analyze(client, dataset_id, **form)


def _demo(client: TestClient, **form) -> int:
    return _run(client, DEMO, (FIXTURES_DIR / DEMO).read_bytes(), **{"misfit": "1.20", **form})


def _stored(analysis_id: int) -> tuple[dict, bool]:
    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        return load_tables(analysis), is_keyed(db.get(Dataset, analysis.dataset_id))


def _downloaded(client: TestClient, monkeypatch, analysis_id: int) -> tuple[dict, bytes]:
    """What the route hands to the layout, and the PDF it returns."""
    seen: list[dict] = []
    monkeypatch.setattr(summary_pdf, "render_pdf", lambda s: seen.append(s) or render_pdf(s))
    resp = client.get(f"/analyses/{analysis_id}/ringkasan.pdf")
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/pdf"
    assert resp.content.startswith(b"%PDF-")
    return seen[0], resp.content


def _pages(summary: dict) -> int:
    return int(re.search(rb"/Type/Pages/Count (\d+)", render_pdf(summary)).group(1))


def _expected() -> dict:
    """The report script's own content for the demo data, under the names used here."""
    e = json.loads((FIXTURES_DIR / "summary_demo_expected.json").read_text(encoding="utf-8"))
    return dict(
        title=e["judul"], size=e["ukuran"], lead=e["inti"], rule=e["aturan"], notes=e["catatan"],
        table=[dict(name=b["nama"], right=b["benar"], infit=b["infit"], corr=b["kor"], expected=b["harap"],
                    seen=b["lihat"], check=b["cek"]) for b in e["tabel"]],
        distractors=dict(
            rare=e["pengecoh"]["lemah"],
            panels=[dict(name=p["nama"], options=[
                dict(code=o["kode"], key=o["kunci"], share=o["porsi"], pct=o["teks"], corr=o["kor"])
                for o in p["opsi"]]) for p in e["pengecoh"]["panel"]],
        ),
        map=[dict(at=r["u"], n=r["n"], share=r["porsi"], more=r["lebih"],
                  items=[dict(name=b["nama"], review=b["tinjau"]) for b in r["butir"]]) for r in e["peta"]],
        map_step="0,25",
        reading=e["baca_peta"], reliability=e["andal"], method=e["hitungnya"], threshold=e["ambang"],
        # The one sentence the app adds: here blanks can also come from the upload page.
        limits=[e["batas_data"][0] + " Jawaban yang ditandai Data Hilang terhitung sebagai sel kosong. "
                "Persentase per butir dihitung dari peserta yang menjawab butir itu."],
    )


def test_demo_equals_the_report_script(client, monkeypatch):
    _create_authenticated_user(client)
    analysis_id = _demo(client)
    monkeypatch.setattr(app.analysis, "run_analyze", lambda **_: pytest.fail("the engine ran again"))
    summary, pdf = _downloaded(client, monkeypatch, analysis_id)
    assert summary == {**_expected(), "title": "sample_demo_30"}
    assert b"/Type/Pages/Count 2" in pdf


def test_download_headers_and_button(client, monkeypatch):
    _create_authenticated_user(client)
    analysis_id = _demo(client)
    resp = client.get(f"/analyses/{analysis_id}/ringkasan.pdf")
    assert resp.headers["content-disposition"] == (
        f'attachment; filename="sample-demo-30-ringkasan-{analysis_id}.pdf"')
    assert resp.headers["cache-control"] == "no-store"
    assert b"raschlab" not in resp.content.lower()
    assert f'href="/analyses/{analysis_id}/ringkasan.pdf"' in client.get(f"/analyses/{analysis_id}/explore").text


def test_without_key_has_no_distractor_claims(client, monkeypatch):
    """Scored data is stored re-lettered; those letters must never reach the reader as options."""
    _create_authenticated_user(client)
    analysis_id = _analyze(client, _upload_and_commit_sample(client))
    summary, _ = _downloaded(client, monkeypatch, analysis_id)
    assert summary["distractors"] is None
    assert "pengecoh" not in json.dumps(summary, ensure_ascii=False)
    assert summary["size"] == "40 butir, 300 peserta"


def _without(rows: list[list[str]], names: set[str]) -> list[list[str]]:
    keep = [i for i, name in enumerate(rows[1]) if name not in names]
    return [[row[i] for i in keep] for row in rows]


def test_tables_of_the_first_engine_give_the_same_summary(client, monkeypatch):
    """Engines before 8acd8c9 wrote no STATUS or SUBSUBTES and left unmeasured persons out."""
    text = (FIXTURES_DIR / DEMO).read_text(encoding="utf-8").splitlines()
    header, rows = text[0], text[1:]
    key = next(r for r in rows if r.lower().startswith("kunci")).split(",")
    n = len(key) - 1
    rows += ["PENUH," + ",".join(key[1:]), "KOSONG" + "," * n]
    _create_authenticated_user(client)
    analysis_id = _run(client, "lama.csv", "\n".join([header, *rows]).encode(), misfit="1.20")
    now, _ = _downloaded(client, monkeypatch, analysis_id)
    assert any("1 peserta benar di semua butir" in p and "1 peserta tidak menjawab" in p for p in now["reading"])

    with SessionLocal() as db:
        analysis = db.get(Analysis, analysis_id)
        tables = load_tables(analysis)
        status = tables["person_table.csv"][1].index("STATUS")
        old = {
            "item_table_15.1.csv": _without(tables["item_table_15.1.csv"], {"SUBSUBTES", "STATUS"}),
            "person_table.csv": _without(
                tables["person_table.csv"][:2]
                + [r for r in tables["person_table.csv"][2:] if r[status] == "kept"],
                {"CANDIDATE", "REASON", "STATUS"}),
        }
        for stored in db.scalars(select(AnalysisFile).where(AnalysisFile.analysis_id == analysis_id)).all():
            if stored.filename in old:
                out = io.StringIO()
                csv.writer(out).writerows(old[stored.filename])
                stored.content_gzip = compress(out.getvalue().encode())
            elif stored.filename in ("subsubtes_summary.csv", "tabulasi_item.csv", "tabulasi_summary.csv"):
                db.delete(stored)
        db.commit()
    before, _ = _downloaded(client, monkeypatch, analysis_id)
    assert before == now


def _answers(n_persons: int = 200, options: list[str] = ["ABCD"] * 20, ability: float = 0.0, seed: int = 2,
             blank: float = 0.0) -> tuple[list[str], list[list[str]]]:
    """A healthy test: key and answers, every distractor equally likely."""
    rng = random.Random(seed)
    key = [rng.choice(o) for o in options]
    rows = []
    for _ in range(n_persons):
        theta = rng.gauss(ability, 1.2)
        rows.append([
            "" if rng.random() < blank
            else k if rng.random() < 1 / (1 + math.exp(-(theta + 1.5 - 3 * i / len(key))))
            else rng.choice([o for o in opts if o != k])
            for i, (k, opts) in enumerate(zip(key, options))])
    return key, rows


def _letters(client: TestClient, key: list[str], rows: list[list[str]], name: str = "B{:02d}", **form) -> int:
    lines = [["id", *(name.format(i + 1) for i in range(len(key)))], ["kunci", *key]]
    lines += [[f"P{n}", *row] for n, row in enumerate(rows)]
    return _run(client, "huruf.csv", "\n".join(",".join(x) for x in lines).encode(), **{"misfit": "1.20", **form})


def _summary(analysis_id: int, **kwargs) -> dict:
    tables, keyed = _stored(analysis_id)
    return build_summary(tables, **{"title": "x", "threshold": 1.2, "keyed": keyed, **kwargs})


def test_one_stray_letter_is_not_a_distractor(client):
    _create_authenticated_user(client)
    key, rows = _answers()
    clean = _summary(_letters(client, key, rows))
    rows[5][3] = "E"
    stray = _summary(_letters(client, key, rows))
    assert "E" not in re.findall(r"\b[A-Z]\b", stray["distractors"]["rare"])
    assert clean["distractors"]["rare"].split(":")[0] == stray["distractors"]["rare"].split(":")[0]
    assert "Jawaban di luar opsi A sampai D: 1 sel, dihitung salah." in stray["limits"]


def test_five_option_items_among_four_option_items(client):
    _create_authenticated_user(client)
    summary = _summary(_letters(client, *_answers(options=["ABCD"] * 20 + ["ABCDE"] * 5)))
    four_option_items = [f"B{i:02d}" for i in range(1, 21)]
    rare = dict(re.findall(r"(B\d\d) \(([A-E, ]+)\)", summary["distractors"]["rare"]))
    assert not any("E" in rare.get(name, "") for name in four_option_items)
    assert not any("di luar opsi" in text for text in summary["limits"])


def test_lowercase_variants_are_strays_not_options():
    rows = [dict(code="A", key=True, n=60, corr=.4), dict(code="a", key=False, n=20, corr=.1),
            dict(code="B", key=False, n=20, corr=-.3)]
    options, codes, stray = summary_pdf._split_options({1: rows}, 1)
    assert ([o["code"] for o in options[1]], codes, stray) == (["A", "B"], ["A", "B"], 20)


def test_anchor_misfit_points_at_the_anchor(client, monkeypatch):
    _create_authenticated_user(client)
    key, rows = _answers()
    analysis_id = _letters(client, key, rows, anchor_pos=["5", "6"], anchor_value=["2.0", "-1.0"])
    summary, _ = _downloaded(client, monkeypatch, analysis_id)
    rows = {row["name"]: row for row in summary["table"]}
    assert rows and rows.keys() & {"B05", "B06"}
    for name in rows.keys() & {"B05", "B06"}:
        assert rows[name]["check"].startswith("Cek nilai jangkarnya dulu.")
    assert "skala dikunci pada 2 butir jangkar" in summary["method"]
    assert any(text.startswith("Kesulitan 2 butir dikunci dari jangkar") for text in summary["limits"])


def test_one_decimal_makes_no_claim_about_who_lies_beyond_an_item(client):
    _create_authenticated_user(client)
    key, rows = _answers()
    assert "peserta di bawah yang termudah" in " ".join(_summary(_letters(client, key, rows))["reading"])
    coarse = " ".join(_summary(_letters(client, key, rows, digits="1"))["reading"])
    assert "yang termudah. Kemampuan" not in coarse and "tambahkan butir" not in coarse


@pytest.mark.parametrize("ability", [0.0, 2.5])
def test_long_real_tests_fit_two_pages(client, ability):
    _create_authenticated_user(client)
    key, rows = _answers(150, ["ABCDE"] * 60, ability=ability, blank=0.05)
    for i in range(5, 20):  # noise items, so the review table is full
        for row in rows:
            row[i] = random.Random(repr(row) + str(i)).choice("ABCDE")
    analysis_id = _letters(client, key, rows, name="Butir Soal No {:03d}", misfit="1.10")
    summary = _summary(analysis_id, threshold=1.1)
    assert len(summary["table"]) == 6
    assert _pages(summary) == 2


def test_deleted_items_and_persons_are_left_out_and_named(client, monkeypatch):
    _create_authenticated_user(client)
    analysis_id = _demo(client, id_pick="23", pd_pick=["1", "2"])
    summary, _ = _downloaded(client, monkeypatch, analysis_id)
    assert summary["size"] == "29 butir, 318 peserta"
    assert "B23" not in json.dumps(summary)
    assert summary["limits"][-1] == "Dikeluarkan lewat daftar hapus sebelum dihitung: 1 butir dan 2 peserta."


def test_item_everybody_got_right_is_refused_by_name(client):
    rng = random.Random(4)
    rows = ["id," + ",".join(f"Q{i}" for i in range(1, 13))]
    rows += [f"P{p}," + ",".join(["1"] + [str(int(rng.random() < 0.3 + 0.04 * i)) for i in range(11)])
             for p in range(60)]
    commit = {"t0": "1", "m0": "correct", "t1": "0", "m1": "incorrect"}
    _create_authenticated_user(client)
    analysis_id = _run(client, "mudah.csv", "\n".join(rows).encode(), commit)
    resp = client.get(f"/analyses/{analysis_id}/ringkasan.pdf")
    assert resp.status_code == 422
    assert "Butir Q1 dijawab benar oleh semua peserta" in resp.text


def test_refusals_from_the_tables(client):
    _create_authenticated_user(client)
    tables, keyed = _stored(_demo(client))
    kwargs = dict(title="x", threshold=1.2, keyed=keyed)
    with pytest.raises(SummaryError, match="hanya 20 orang"):
        build_summary({**tables, "person_table.csv": tables["person_table.csv"][:22]}, **kwargs)
    for name in ("item_table_15.1.csv", "person_table.csv", "summary_table.csv", "wright_map_measure.csv"):
        with pytest.raises(SummaryError, match="tidak lengkap"):
            build_summary({**tables, name: []}, **kwargs)


def test_guards(client, monkeypatch):
    owner = _create_authenticated_user(client)
    analysis_id = _demo(client)
    url = f"/analyses/{analysis_id}/ringkasan.pdf"
    with SessionLocal() as db:
        done = db.get(Analysis, analysis_id)
        failed = Analysis(user_id=owner, dataset_id=done.dataset_id, status="failed", params_json="{}",
                          engine_ref="x", created_at=done.created_at, expires_at=done.expires_at)
        db.add(failed)
        db.commit()
        failed_id = failed.id
    resp = client.get(f"/analyses/{failed_id}/ringkasan.pdf", follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, f"/analyses/{failed_id}")

    monkeypatch.setattr(summary_pdf, "RATE_LIMIT", 1)
    assert client.get(url).status_code == 200
    limited = client.get(url)
    assert limited.status_code == 429 and int(limited.headers["retry-after"]) > 0

    _create_authenticated_user(client, "other@example.test")
    assert client.get(url).status_code == 404
    client.cookies.clear()
    assert client.get(url).status_code == 404


def test_worst_case_still_fits_two_pages(client):
    """Long names, a full review table, eight options and a long map, on the real layout."""
    _create_authenticated_user(client)
    summary = build_summary(_stored(_demo(client))[0], title="analisis_ujian_akhir_" * 3 + "2026_x", threshold=0.5, keyed=True)
    name = "Butir panjang 012345"
    assert len(summary["table"]) == 6
    for row in summary["table"]:
        row["name"] = name
    for panel in summary["distractors"]["panels"]:
        panel["name"] = name
        panel["options"] = (panel["options"] * 2)[:8]
    summary["map"] = (summary["map"] * 5)[:46]
    assert _pages(summary) == 2
    # Shorter content must not lose the break that keeps the map on its own page.
    summary["table"], summary["notes"] = summary["table"][:1], []
    summary["distractors"]["panels"] = summary["distractors"]["panels"][:1]
    assert _pages(summary) == 2


@pytest.mark.parametrize("name, expected", [
    ("Ujian Akhir (final).xlsx", "ujian-akhir-final-ringkasan-7.pdf"),
    ('a"\r\nX: 1.csv', "a-x-1-ringkasan-7.pdf"),
    ("试卷.csv", "analisis-ringkasan-7.pdf"),
])
def test_summary_filename(name, expected):
    assert summary_filename(name, 7) == expected


def test_summary_does_not_fetch_the_dataset_blobs(client: TestClient):
    """The PDF needs only the file name and the key, not the upload and the matrix (up to 20 MB)."""
    from tests.test_r2_analisis import _statements

    _create_authenticated_user(client)
    analysis_id = _demo(client)

    def visit():
        assert client.get(f"/analyses/{analysis_id}/ringkasan.pdf").status_code == 200

    assert [s for s in _statements(visit) if "raw_gzip" in s or "matrix_gzip" in s] == []
