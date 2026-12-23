"""Upload audit, round 2: files that were silently misread, and files that could take the instance down."""

import gzip
import html
import io
import json
import zipfile

import openpyxl
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect

import app.parsers as parsers
from app.analysis import AnalysisError, build_matrix_gzip, effective_person_labels
from app.db import SessionLocal
from app.ingest import _suggest_token, _user_datasets
from app.models import Dataset
from app.parsers import parse_control, parse_delimited, parse_prn, parse_xlsx
from app.storage import StorageError
from tests.test_ingest_routes import _create_authenticated_user

BINARY = {"1": "correct", "0": "incorrect", "": "missing"}


def _xlsx(rows: list[list], sheet_edit=None) -> bytes:
    wb = openpyxl.Workbook()
    for row in rows:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    if sheet_edit is None:
        return buf.getvalue()
    out = io.BytesIO()
    with zipfile.ZipFile(buf) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            dst.writestr(name, sheet_edit(data) if name == "xl/worksheets/sheet1.xml" else data)
    return out.getvalue()


def _container(blob: bytes) -> dict:
    return json.loads(gzip.decompress(blob))


def _upload(client: TestClient, name: str, data: bytes, con: bytes | None = None):
    files = {"data": (name, data, "application/octet-stream")}
    if con is not None:
        files["con"] = ("kontrol.con", con, "text/plain")
    return client.post("/datasets", files=files, follow_redirects=False)


def _upload_ok(client: TestClient, name: str, data: bytes, con: bytes | None = None) -> int:
    resp = _upload(client, name, data, con)
    assert resp.status_code == 303, html.unescape(resp.text)[:3000]
    return int(resp.headers["location"].split("/")[-1].split("?")[0])


def _commit(client: TestClient, dataset_id: int, **data):
    return client.post(f"/datasets/{dataset_id}/commit", data=data, follow_redirects=False)


def _dataset(dataset_id: int) -> Dataset:
    with SessionLocal() as db:
        return db.get(Dataset, dataset_id)


# --- reading the table -------------------------------------------------------------------


def test_xlsx_key_row_is_the_key_not_a_respondent():
    parsed = parse_xlsx(_xlsx([["id", "I1", "I2"], ["Kunci", "A", "B"], ["P1", "A", "C"]]))
    assert parsed.key == ["A", "B"]
    assert parsed.person_labels == ["P1"]
    assert parsed.rows == [["A", "C"]]


@pytest.mark.parametrize(
    "ref", ["A1", "A1:B2"], ids=["exporter writes A1 only", "stale after rows were appended"]
)
def test_xlsx_wrong_dimension_does_not_drop_cells(ref):
    raw = _xlsx(
        [["id", "I1", "I2"], ["P1", 1, 0], ["P2", 0, 1]],
        lambda xml: xml.replace(b'ref="A1:C3"', f'ref="{ref}"'.encode()),
    )
    parsed = parse_xlsx(raw)
    assert parsed.item_labels == ["I1", "I2"]
    assert parsed.rows == [["1", "0"], ["0", "1"]]


def test_unquoted_comma_in_a_name_is_refused_instead_of_shifting_answers():
    with pytest.raises(StorageError, match="Baris ke-2 .*lebih banyak kolom"):
        parse_delimited(b"id,I1,I2\nBudi, S.Pd,A,B\nAni,A,B\n")


def test_title_row_above_the_header_is_refused_instead_of_dropping_every_item():
    with pytest.raises(StorageError, match="lebih banyak kolom"):
        parse_xlsx(_xlsx([["Hasil Ujian"], ["id", "I1", "I2"], ["P1", "A", "C"]]))


def test_trailing_empty_cells_are_still_accepted():
    parsed = parse_delimited(b"id,I1,I2,,\nP1,A,B,,\nP2,A,B,,,\n")
    assert parsed.rows == [["A", "B"], ["A", "B"]]


def test_blank_corner_cell_is_the_identity_column():
    parsed = parse_delimited(b",I1,I2\nP1,A,B\nP2,B,A\n")
    assert parsed.person_labels == ["P1", "P2"]
    assert parsed.item_labels == ["I1", "I2"]


def test_blank_first_answer_in_a_headerless_file_is_still_refused():
    with pytest.raises(StorageError, match="tidak memuat baris judul"):
        parse_delimited(b",1,0,1\n1,0,1,0\n")


@pytest.mark.parametrize("header", ["Nama Siswa", "Nama Peserta", "Nama Lengkap", "No Absen", "No. Urut", "No."])
def test_common_indonesian_identity_headers(header):
    parsed = parse_delimited(f"{header},I1\nBudi,1\nAni,0\n".encode())
    assert parsed.person_labels == ["Budi", "Ani"]


def test_windows_1252_csv_is_read():
    parsed = parse_delimited("id;I1\nJosé;A\nD’Arc;B\n".encode("cp1252"))
    assert parsed.person_labels == ["José", "D’Arc"]


def test_ragged_semicolon_file_keeps_its_columns():
    parsed = parse_delimited(b"id;I1;I2\nP1;A;B\nP2;A\n")
    assert parsed.item_labels == ["I1", "I2"]
    assert parsed.rows == [["A", "B"], ["A", ""]]


def test_line_separator_inside_a_name_does_not_split_the_respondent():
    parsed = parse_delimited("id,I1,I2\nBu\u2028di,A,B\n".encode())
    assert len(parsed.person_labels) == 1
    assert parsed.rows == [["A", "B"]]


# --- .CON layout -------------------------------------------------------------------------


def test_name1_places_the_person_label():
    control = parse_control(b"&INST\nITEM1=1\nNI=2\nNAME1=4\nNAMLEN=2\n&END\n")
    parsed = parse_prn(b"AB P1\nBA P2\n", control)
    assert parsed.person_labels == ["P1", "P2"]
    assert parsed.rows == ["AB", "BA"]


@pytest.mark.parametrize(
    "layout, name",
    [
        ("NI=-2\nITEM1=4\nNAMLEN=2", "NI"),
        ("NI=x\nITEM1=4\nNAMLEN=2", "NI"),
        ("NI=2\nITEM1=0\nNAMLEN=2", "ITEM1"),
        ("NI=2\nITEM1=-3\nNAMLEN=2", "ITEM1"),
        ("NI=2\nITEM1=4", "NAMLEN"),
        ("NI=2\nITEM1=4\nNAMLEN=-1", "NAMLEN"),
    ],
)
def test_unusable_layout_directive_is_named(client: TestClient, layout, name):
    _create_authenticated_user(client)
    resp = _upload(client, "a.prn", b"P1 AB\nP2 BA\n", f"&INST\n{layout}\n&END\n".encode())
    assert resp.status_code == 200
    assert f"{name} pada berkas kontrol harus berupa bilangan bulat minimal 1." in resp.text


# --- the matrix that is analysed ---------------------------------------------------------


def test_line_break_in_a_name_does_not_add_a_matrix_row():
    parsed = parse_xlsx(_xlsx([["id", "I1", "I2"], ["Budi\nSantoso", 1, 0], ["Ani", 0, 1]]))
    blob = build_matrix_gzip("delimited", parsed.person_labels, parsed.item_labels, parsed.rows, BINARY)
    assert len(_container(blob)["prn"].splitlines()) == 2
    assert effective_person_labels(Dataset(matrix_gzip=blob)) == ["Budi Santoso", "Ani"]


def test_lowercase_answers_match_an_uppercase_key():
    blob = build_matrix_gzip(
        "delimited", ["P1", "P2"], ["I1", "I2"], [["a", "B"], ["A", "c"]], {}, key="AB"
    )
    container = _container(blob)
    assert (container["key"], container["codes"]) == ("AB", "ABC")
    assert container["prn"] == "P1AB\nP2AC"


def test_consistently_cased_answers_are_left_alone():
    blob = build_matrix_gzip("delimited", ["P1"], ["I1", "I2"], [["a", "c"]], {}, key="ab")
    assert _container(blob) == {"v": 1, "namlen": 2, "key": "ab", "codes": "ac", "prn": "P1ac"}


@pytest.mark.parametrize("token", ["✓", "é"])
def test_non_ascii_answer_with_a_key_is_refused_not_a_500(token):
    with pytest.raises(AnalysisError, match=token):
        build_matrix_gzip("delimited", ["P1"], ["I1", "I2"], [[token, "A"]], {}, key="AB")


def test_one_huge_name_cannot_inflate_every_row(monkeypatch):
    monkeypatch.setattr("app.analysis.MAX_LABEL_CHARS", 10_000, raising=False)
    labels = ["N" * 1_000] + [f"P{i}" for i in range(20)]
    with pytest.raises(AnalysisError, match="identitas"):
        build_matrix_gzip("delimited", labels, ["I1"], [["1"]] * len(labels), BINARY)


# --- commit ------------------------------------------------------------------------------

KEYED = b"id,I1,I2\nkunci,A,B\nP1,A,\nP2,X,B\nP3,B,A\n"


def test_missing_counts_after_commit_match_the_analysed_matrix(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "kunci.csv", KEYED)
    staged = json.loads(_dataset(dataset_id).summary_json)
    assert _commit(client, dataset_id, key="AB").status_code == 303

    row = _dataset(dataset_id)
    summary = json.loads(row.summary_json)
    lines = _container(row.matrix_gzip)["prn"].splitlines()
    in_matrix = [sum(line[-2 + c] == " " for line in lines) for c in range(2)]
    assert staged["missing_per_item"] == in_matrix == [1, 1]
    assert summary["missing_per_item"] == in_matrix


def test_committed_keyed_page_says_how_tokens_were_scored(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "kunci.csv", KEYED)
    _commit(client, dataset_id, key="AB")
    page = client.get(f"/datasets/{dataset_id}").text
    assert ">None<" not in page
    assert "Dinilai dengan kunci" in page


def test_blank_declared_wrong_with_a_key_is_refused_not_ignored(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "kunci.csv", KEYED)
    resp = _commit(client, dataset_id, key="AB", t0="", m0="incorrect")
    assert resp.status_code == 422
    assert "Pilih Data Hilang" in resp.text
    assert _dataset(dataset_id).status == "staged"


def test_cleared_key_field_means_no_key(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "kunci.csv", b"id,I1,I2\nkunci,A,B\nP1,A,B\nP2,B,A\n")
    resp = _commit(client, dataset_id, key="", t0="A", m0="correct", t1="B", m1="incorrect")
    assert resp.status_code == 303
    row = _dataset(dataset_id)
    assert "key" not in json.loads(row.mapping_json)
    assert _container(row.matrix_gzip)["key"] == "AA"


CON = b"&INST\nNI=2\nKEY1=AB\nCODES=ABC\n&END\n"


def test_key_edited_on_screen_wins_over_the_control_file(client: TestClient, tmp_path):
    from app.analysis import write_inputs

    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "d.csv", b"id,I1,I2\nP1,A,B\nP2,C,A\n", CON)
    assert _commit(client, dataset_id, key="CA").status_code == 303
    row = _dataset(dataset_id)
    con_path, _ = write_inputs(tmp_path, row, row.matrix_gzip)
    with open(con_path, encoding="utf-8") as f:
        assert "KEY1 = CA\n" in f.read()


def test_key_edited_outside_codes_is_refused_at_commit(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "d.csv", b"id,I1,I2\nP1,A,B\nP2,C,A\n", CON)
    resp = _commit(client, dataset_id, key="ZA")
    assert resp.status_code == 422
    assert "tidak ada di CODES" in resp.text


def test_refused_commit_keeps_the_typed_key_on_screen(client: TestClient):
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "d.csv", b"id,I1,I2\nP1,A,B\nP2,,A\n")
    resp = _commit(client, dataset_id, key="BA", t2="", m2="", t0="", m0="incorrect")
    assert resp.status_code == 422
    assert 'name="key" value="BA"' in resp.text


def test_control_codes_without_a_key_do_not_break_the_analysis(client: TestClient, tmp_path):
    """Without a key the matrix is re-encoded to A/B, so the file's own CODES no longer describe it."""
    from app.analysis import write_inputs

    _create_authenticated_user(client)
    dataset_id = _upload_ok(
        client, "d.csv", b"id,I1,I2\nP1,1,0\nP2,0,1\n", b"&INST\nNI=2\nCODES=01\n&END\n"
    )
    assert _commit(client, dataset_id, key="", t0="1", m0="correct", t1="0", m1="incorrect").status_code == 303
    row = _dataset(dataset_id)
    con_path, _ = write_inputs(tmp_path, row, row.matrix_gzip)
    with open(con_path, encoding="utf-8") as f:
        assert "CODES = AB\n" in f.read()


def test_staged_upload_that_now_parses_differently_is_refused(client: TestClient):
    """A file staged by an older reader must not be scored against stale column labels."""
    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "d.csv", b"id,I1,I2\nP1,1,0\nP2,0,1\n")
    with SessionLocal() as db:
        row = db.get(Dataset, dataset_id)
        row.item_labels_json = json.dumps(["id", "I1", "I2"])
        row.n_items = 3
        row.summary_json = json.dumps({**json.loads(row.summary_json), "missing_per_item": [0, 0, 0]})
        db.commit()
    resp = _commit(client, dataset_id, t0="1", m0="correct", t1="0", m1="incorrect")
    assert resp.status_code == 422
    assert "unggah ulang" in resp.text


@pytest.mark.parametrize(
    "token, expected",
    [("1.0", "correct"), ("1,0", "correct"), ("0,0", "incorrect"), ("0.00", "incorrect"), ("0,5", "missing"), ("10", "missing")],
)
def test_decimal_spelling_of_a_score_is_suggested_like_the_integer(token, expected):
    assert _suggest_token(token) == expected


# --- size and memory ---------------------------------------------------------------------


def test_xlsx_row_with_endless_cells_is_refused(monkeypatch):
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 10_000, raising=False)
    raw = _xlsx(
        [["id", "I1"], ["P1", 1]],
        lambda xml: xml.replace(b"</sheetData>", b"<row>" + b"<c/>" * 5_000 + b"</row></sheetData>"),
    )
    assert len(raw) < 10_000
    with pytest.raises(StorageError, match="XLSX"):
        parse_xlsx(raw)


def test_xlsx_that_unpacks_too_large_is_refused(monkeypatch):
    monkeypatch.setattr(parsers, "XLSX_MAX_UNPACKED", 50_000, raising=False)
    with pytest.raises(StorageError, match="XLSX"):
        parse_xlsx(_xlsx([["id", "I1"]] + [[f"P{i}", 1] for i in range(2_000)]))


def test_xlsx_row_number_beyond_excel_is_refused():
    raw = _xlsx(
        [["id", "I1"], ["P1", 1]],
        lambda xml: xml.replace(b"</sheetData>", b'<row r="1500000"><c><v>1</v></c></row></sheetData>'),
    )
    with pytest.raises(StorageError, match="XLSX"):
        parse_xlsx(raw)


@pytest.mark.parametrize("kind", ["csv", "prn"])
def test_too_many_item_columns_are_refused(kind):
    n = 16_385
    with pytest.raises(StorageError, match="16.385 kolom butir"):
        if kind == "csv":
            parse_delimited(("id," + ",".join(f"a{i}" for i in range(n)) + "\nP1,1\n").encode())
        else:
            parse_prn(b"P1 AB\n", {"NI": n, "ITEM1": 4, "NAMLEN": 2})


def test_dataset_list_does_not_load_the_stored_blobs(client: TestClient):
    user_id = _create_authenticated_user(client)
    _upload_ok(client, "d.csv", b"id,I1\nP1,1\n")
    with SessionLocal() as db:
        (row,) = _user_datasets(db, user_id)
        assert {"raw_gzip", "matrix_gzip", "summary_json"} <= inspect(row).unloaded
    assert client.get("/datasets").status_code == 200


def test_upload_limit_is_per_account_not_per_address(client: TestClient):
    _create_authenticated_user(client)
    codes = []
    for i in range(21):
        resp = client.post(
            "/datasets",
            files={"data": ("a.txt", b"x", "text/plain")},
            headers={"x-forwarded-for": f"10.0.0.{i}"},
            follow_redirects=False,
        )
        codes.append(resp.status_code)
    assert codes == [200] * 20 + [429]


# --- error text --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, data",
    [
        ("utf16.csv", "id,I1\nP1,A\n".encode("utf-16")),
        ("rusak.xlsx", _xlsx([["id", "I1"], ["P1", 1]], lambda x: x.replace(b"<row r=\"2\"", b"<row r=\"dua\""))),
    ],
    ids=["utf-16 csv", "broken xlsx"],
)
def test_library_error_text_never_reaches_the_page(client: TestClient, name, data):
    _create_authenticated_user(client)
    text = html.unescape(_upload(client, name, data).text)
    for leak in ("codec", "could not convert", "invalid literal"):
        assert leak not in text
    assert "Simpan ulang" in text
