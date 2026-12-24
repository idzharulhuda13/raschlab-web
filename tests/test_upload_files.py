"""Files saved by real programs (tests/fixtures/make_upload_files.py), and what reading them turned up."""

import html
import re
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.parsers as parsers
from app.analysis import AnalysisError, validate_control_directives
from app.ingest import _suggest_token
from app.main import app as fastapi_app
from app.parsers import parse_delimited, parse_xlsx
from app.storage import StorageError
from tests.test_ingest_routes import _create_authenticated_user
from tests.test_r2_unggah import _page_form, _upload, _upload_ok, _with_part, _xlsx

FILES = sorted((Path(__file__).parent / "fixtures" / "unggahan").iterdir())
NAMES = ["Budi, S.Pd", "José Nuñez", "D’Arc", "Ani", "Citra", "Dewi"]
ANSWERS = ["ABCDA", "ACC B", "BB DA", "CBADD", "AACBA", "DBCDC"]
SCORES = ["11111", "101 0", "01 11", "01010", "10101", "01110"]
MEANING = {"correct": "1", "incorrect": "0", "missing": " "}


def _read(path: Path) -> parsers.ParsedDataset:
    return (parse_xlsx if path.suffix == ".xlsx" else parse_delimited)(path.read_bytes())


@pytest.mark.parametrize("path", [f for f in FILES if "belum_dihitung" not in f.name], ids=lambda f: f.name)
def test_every_program_yields_the_same_table(client: TestClient, path):
    parsed = _read(path)
    assert parsed.person_labels == NAMES
    assert len(parsed.item_labels) == 5 and parsed.item_labels[1:] == ["B2", "B3", "B4", "B5"]
    rows = ["".join(cell or " " for cell in row) for row in parsed.rows]
    if rows != ANSWERS:
        # Scores. pandas writes a column with a gap as 1.0, or 1,0: what counts is how the page scores it.
        assert ["".join(MEANING[_suggest_token(cell)] for cell in row) for row in parsed.rows] == SCORES

    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, path.name, path.read_bytes())
    assert "Budi, S.Pd" in html.unescape(client.get(f"/datasets/{dataset_id}").text)


@pytest.mark.parametrize("path", [f for f in FILES if "belum_dihitung" in f.name], ids=lambda f: f.name)
def test_formulas_nobody_calculated_are_refused_not_scored(client: TestClient, path):
    """Read as they are, every answer was missing (openpyxl) or wrong (xlsxwriter)."""
    _create_authenticated_user(client)
    text = html.unescape(_upload(client, path.name, path.read_bytes()).text)
    assert "rumus yang belum dihitung" in text


def test_the_folder_of_files_is_complete():
    assert len(FILES) == 27


def _edit(raw: bytes, part: str, change) -> bytes:
    out = BytesIO()
    with zipfile.ZipFile(BytesIO(raw)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
        for name in src.namelist():
            data = src.read(name)
            dst.writestr(name, change(data) if name == part else data)
    return out.getvalue()


def _formula(cell: bytes) -> bytes:
    """One respondent whose only answer is the given cell, in a workbook that asks for no recalculation."""
    raw = _xlsx([["id", "I1", "I2"], ["P1", 1, 0]], lambda xml: re.sub(rb'<c r="B2".*?</c>', cell, xml))
    return _edit(raw, "xl/workbook.xml", lambda xml: re.sub(rb"<calcPr[^>]*>", b'<calcPr calcId="191029"/>', xml))


def test_calculated_formulas_of_an_excel_file_are_read():
    """Excel's calcPr has no fullCalcOnLoad; openpyxl reports that as True."""
    assert parse_xlsx(_formula(b'<c r="B2"><f>1</f><v>1</v></c>')).rows == [["1", "0"]]
    assert parse_xlsx(_formula(b'<c r="B2" t="str"><f>""</f><v></v></c>')).rows == [["", "0"]]


@pytest.mark.parametrize("cell", [b'<c r="B2"><f>1</f></c>', b'<c r="B2"><f>1</f><v /></c>'], ids=["no v", "empty v"])
def test_formula_without_a_stored_result_is_refused(cell):
    with pytest.raises(StorageError, match="belum dihitung"):
        parse_xlsx(_formula(cell))


def test_results_supplied_by_the_program_are_read_although_it_asks_for_a_recalculation():
    raw = _xlsx(
        [["id", "I1", "I2"], ["P1", 1, 0]],
        lambda xml: re.sub(rb'<c r="B2".*?</c>', b'<c r="B2"><f>1</f><v>1</v></c>', xml).replace(
            b'<c r="C2" t="n"><v>0</v>', b'<c r="C2"><f>0</f><v>0</v>'
        ),
    )
    assert raw != _xlsx([["id", "I1", "I2"], ["P1", 1, 0]])
    assert parse_xlsx(raw).rows == [["1", "0"]]


def test_a_date_is_read_as_a_date():
    assert parse_xlsx(_xlsx([["id", "I1"], ["P1", date(2024, 1, 2)]])).rows == [["2024-01-02 00:00:00"]]


def test_uncalculated_formulas_on_another_sheet_do_not_matter():
    import openpyxl

    wb = openpyxl.Workbook()
    wb.active.append(["id", "I1"])
    wb.active.append(["P1", 1])
    wb.create_sheet("Rekap").append(["=SUM(Sheet!B2:B2)"])
    buf = BytesIO()
    wb.save(buf)
    assert parse_xlsx(buf.getvalue()).rows == [["1"]]


# --- quotes ------------------------------------------------------------------------------


def test_quoted_name_with_a_line_break_beside_a_loose_quote_is_read():
    parsed = parse_delimited(b'id,I1,I2\n"Budi, S.Pd\nSMAN 1",1,0\n"Cici" S,0,1\n')
    assert (parsed.person_labels, parsed.rows) == (["Budi, S.Pd\nSMAN 1", "Cici S"], [["1", "0"], ["0", "1"]])


def test_stray_quotes_that_happen_to_match_do_not_lose_respondents():
    """This is a valid CSV with one respondent called "Budi,1,0 / Siti,1,1 / Ani"."""
    with pytest.raises(StorageError, match="tidak ditutup"):
        parse_delimited(b'id,I1,I2\n"Budi,1,0\nSiti,1,1\nAni",0,1\nTono,0,0\n')


def test_open_quotes_in_the_header_are_refused():
    with pytest.raises(StorageError, match="tidak ditutup"):
        parse_delimited(b'"id,I1,I2\nBudi,1,0\n"Sari,1,0\nTono,0,0\n')


def test_two_open_quotes_on_neighbouring_rows_are_refused():
    with pytest.raises(StorageError, match="tidak ditutup"):
        parse_delimited(b'id,I1,I2\n"Budi,1,0\n"Sari,1,0\nTono,0,0\n')


# --- size and memory ---------------------------------------------------------------------

SMALL = [["id", "I1"], ["P1", 1]]


@pytest.mark.parametrize("row", [b"<row/>", b"<row></row>", b"<row><c/></row>"], ids=["self-closed", "empty", "one cell"])
@pytest.mark.parametrize("filler", [b"<a/>" * 1_000, b"x" * 4_000], ids=["elements", "text"])
def test_content_between_rows_adds_up(monkeypatch, filler, row):
    """openpyxl frees a row, never what stands between two rows."""
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    raw = _xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", (filler + row) * 10 + b"</sheetData>"))
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(raw)


@pytest.mark.parametrize("row", [b'<row spans="1:2" ht="15"/>', b"<row><c/></row>", b'<row ht="15"></row>'], ids=["self-closed", "one cell", "empty"])
def test_many_ordinary_rows_do_not_add_up(monkeypatch, row):
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    raw = _xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", row * 50_000 + b"</sheetData>"))
    assert parse_xlsx(raw).rows == [["1"]]


def test_little_text_between_many_empty_rows_adds_up(monkeypatch):
    """The parser reports the end of <row/> after the tag, so nothing may be added for a closing tag."""
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    raw = _xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", b"<row/>abcde" * 10_000 + b"</sheetData>"))
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(raw)


def _dressed_up(part: str, root: bytes, record: bytes) -> bytes:
    body = b"<%s><a/></%s>" % (record, record) * 5_000
    if root == b"worksheet":
        body = b"<sheetData>" + body + b"</sheetData>"
    return _edit(_xlsx(SMALL), part, lambda _: b'<%s xmlns="%s">%s</%s>' % (root, parsers.XLSX_NS.encode(), body, root))


@pytest.mark.parametrize(
    "part, root, record", [("xl/workbook.xml", b"worksheet", b"row"), ("xl/worksheets/sheet1.xml", b"sst", b"si")]
)
def test_a_part_dressed_up_as_another_kind_is_not_opened(monkeypatch, part, root, record):
    """Only the sheet reader frees rows, so a workbook part measured as rows would all stay in memory."""
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    with pytest.raises(ValueError, match="tidak dapat dibaca") as refusal:
        parse_xlsx(_dressed_up(part, root, record))
    assert isinstance(refusal.value.__cause__, KeyError)  # never opened, rather than opened and not understood


def test_styles_dressed_up_as_a_sheet_are_not_opened(monkeypatch):
    seen = []
    real = parsers.apply_stylesheet
    monkeypatch.setattr(parsers, "apply_stylesheet", lambda a, wb: seen.append("xl/styles.xml" in a.NameToInfo) or real(a, wb))
    assert parse_xlsx(_dressed_up("xl/styles.xml", b"worksheet", b"row")).rows == [["1"]]
    assert seen == [False]


def test_too_many_records_are_refused(monkeypatch):
    monkeypatch.setattr(parsers, "XLSX_MAX_RECORDS", 100)
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_xlsx([["id", "I1"]] + [[f"P{i}", 1] for i in range(200)]))


def test_a_sheet_listed_many_times_is_opened_once(monkeypatch):
    opened = []
    real = parsers.ReadOnlyWorksheet
    monkeypatch.setattr(parsers, "ReadOnlyWorksheet", lambda *a: opened.append(a[1]) or real(*a))
    raw = _edit(
        _xlsx(SMALL), "xl/workbook.xml",
        lambda xml: re.sub(rb"<sheets>(.*?)</sheets>", lambda m: b"<sheets>" + m[1] * 30 + b"</sheets>", xml),
    )
    assert parse_xlsx(raw).rows == [["1"]]
    assert opened == ["Sheet"]


@pytest.mark.parametrize(
    "name",
    [
        "xl/charts/chart1.xml", "xl/externalLinks/externalLink1.xml", "xl/embeddings/oleObject1.bin",
        "xl/pivotCache/pivotCacheRecords1.xml", "xl/threadedComments/threadedComment1.xml",
    ],
)
def test_large_part_beside_the_table_is_accepted(monkeypatch, name):
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    assert parse_xlsx(_with_part(_xlsx(SMALL), name, b"<x>" + b"<y/>" * 10_000 + b"</x>")).rows == [["1"]]


def test_workbook_linked_to_another_workbook_is_read():
    link = b'<externalReferences><externalReference xmlns:r="%s" r:id="rId99"/></externalReferences>'
    office = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    raw = _edit(_xlsx(SMALL), "xl/workbook.xml", lambda x: x.replace(b"</sheets>", b"</sheets>" + link % office))
    rel = b'<Relationship Id="rId99" Type="%s/externalLink" Target="externalLinks/externalLink1.xml"/></Relationships>'
    raw = _edit(raw, "xl/_rels/workbook.xml.rels", lambda x: x.replace(b"</Relationships>", rel % office))
    assert parse_xlsx(_with_part(raw, "xl/externalLinks/externalLink1.xml", b"<x/>")).rows == [["1"]]


# --- KEY1 without CODES ------------------------------------------------------------------


@pytest.mark.parametrize("key, codes", [("ABC", "01"), ("123", "ABC")])
def test_key_that_shares_nothing_with_the_answers_is_refused(key, codes):
    """It used to run to the end with zero respondents."""
    with pytest.raises(AnalysisError, match="tidak ada di"):
        validate_control_directives({"KEY1": key}, 3, codes)


@pytest.mark.parametrize("key, codes", [("145", "123"), ("ABE", "abc")])
def test_usual_code_nobody_chose_is_accepted(key, codes):
    assert validate_control_directives({"KEY1": key}, 3, codes) == {"KEY1": key}


# --- addresses ---------------------------------------------------------------------------

BIG = 99_999_999_999
ID_ROUTES = sorted(
    (method, route.path) for route in fastapi_app.routes if "{id}" in route.path for method in route.methods - {"HEAD"}
)


def test_every_route_with_a_number_is_covered():
    assert len(ID_ROUTES) >= 9


@pytest.mark.parametrize("sqlstate, status", [("22003", 404), ("22001", 500)])
def test_only_a_number_out_of_range_becomes_a_404(monkeypatch, client: TestClient, sqlstate, status):
    """The routes below only reach this handler on Postgres; SQLite has no such limit."""
    from sqlalchemy.exc import DataError

    _create_authenticated_user(client)
    orig = Exception("driver")
    orig.sqlstate = sqlstate

    def fail(*_):
        raise DataError("select", {}, orig)

    monkeypatch.setattr("app.ingest._user_datasets", fail)
    quiet = TestClient(fastapi_app, base_url="https://testserver", cookies=client.cookies, raise_server_exceptions=False)
    assert quiet.get("/datasets", follow_redirects=False).status_code == status


@pytest.mark.parametrize("method, path", ID_ROUTES)
def test_number_too_large_for_the_database_is_a_404(client: TestClient, method, path):
    _create_authenticated_user(client)
    small = client.request(method, path.replace("{id}", "999999"), follow_redirects=False)
    big = client.request(method, path.replace("{id}", str(BIG)), follow_redirects=False)
    assert small.status_code == big.status_code == 404


def test_comparison_with_a_number_too_large_is_a_404(client: TestClient):
    from app.db import SessionLocal
    from app.models import Analysis

    _create_authenticated_user(client)
    dataset_id = _upload_ok(client, "d.csv", b"id,I1,I2\nP1,1,0\nP2,0,1\nP3,1,1\nP4,0,1\n")
    client.post(f"/datasets/{dataset_id}/commit", data=_page_form(client, dataset_id))
    client.post(f"/datasets/{dataset_id}/analyze", follow_redirects=False)
    with SessionLocal() as db:
        analysis_id = db.query(Analysis).one().id
    assert client.get(f"/analyses/{analysis_id}").status_code == 200
    assert client.get(f"/analyses/{analysis_id}?from={analysis_id}&to={BIG}").status_code == 404
