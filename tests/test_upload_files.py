"""Files saved by real programs (tests/fixtures/make_upload_files.py), and what reading them turned up."""

import html
import re
import subprocess
import sys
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


def _all_formulas(value: bytes) -> bytes:
    """One respondent whose only formula has this result, in a workbook that asks for a recalculation."""
    return _xlsx(
        [["id", "I1", "I2"], ["P1", 1, 0]],
        lambda xml: re.sub(rb'<c r="B2".*?</c>', b'<c r="B2"><f>1</f><v>%s</v></c>' % value, xml),
    )


def test_zero_written_with_decimals_is_still_nobody_calculated():
    with pytest.raises(StorageError, match="belum dihitung"):
        parse_xlsx(_all_formulas(b"0.0"))


@pytest.mark.parametrize("value", ["10", "0.5"])
def test_result_split_between_two_chunks_is_read_whole(monkeypatch, value):
    """The parser hands "10" over as "1" and "0" when a chunk ends between them."""
    whole = b"<v>" + value.encode()
    real = parsers._XlsxGauge.feed

    def split(self, chunk):
        head, mark, tail = chunk.partition(whole)
        for piece in (head + mark[:4], mark[4:] + tail) if mark else (chunk,):
            real(self, piece)

    monkeypatch.setattr(parsers._XlsxGauge, "feed", split)
    assert parse_xlsx(_all_formulas(value.encode())).rows == [[value, "0"]]


def test_text_formula_does_not_excuse_the_next_cell():
    cells = b'<c r="B2" t="str"><f>""</f><v></v></c><c r="C2"><f>1</f></c>'
    raw = _edit(_formula(cells), "xl/worksheets/sheet1.xml", lambda xml: re.sub(rb'<c r="C2" t="n">.*?</c>', b"", xml))
    with pytest.raises(StorageError, match="belum dihitung"):
        parse_xlsx(raw)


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


@pytest.mark.parametrize("above", [b"\r\n", b",,\r\n"], ids=["empty line", "empty cells"])
@pytest.mark.parametrize(
    "table, names, items",
    [
        (b'Nama,B1,B2\r\n"Budi\nSMAN 1",A,B\r\n', ["Budi\nSMAN 1"], ["B1", "B2"]),
        (b'Nama,"Pilih a, b,\natau c",B2\r\nBudi,A,B\r\n', ["Budi"], ["Pilih a, b,\natau c", "B2"]),
    ],
    ids=["name on two lines", "long question"],
)
def test_empty_line_above_the_header_is_not_the_header(above, table, names, items):
    parsed = parse_delimited(above + table)
    assert (parsed.person_labels, parsed.item_labels, parsed.rows) == (names, items, [["A", "B"]])


def test_refused_answer_with_line_breaks_says_what_to_remove():
    """Properly quoted, but indistinguishable from two stray quotes: the message must fit both."""
    with pytest.raises(StorageError, match="baris baru di dalam sel"):
        parse_delimited(b'Nama,B1,B2\nBudi,A,"karena apel, jeruk,\nmangga"\n')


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
    "part, root, record",
    [
        ("xl/workbook.xml", b"worksheet", b"row"),
        ("xl/workbook.xml", b"sst", b"si"),
        ("xl/worksheets/sheet1.xml", b"sst", b"si"),
        ("[Content_Types].xml", b"sst", b"si"),
        ("xl/_rels/workbook.xml.rels", b"worksheet", b"row"),
    ],
)
def test_a_part_dressed_up_as_another_kind_is_not_opened(monkeypatch, part, root, record):
    """Only the sheet reader frees rows, so a workbook part measured as rows would all stay in memory."""
    monkeypatch.setattr(parsers, "XLSX_MAX_STRETCH", 20_000)
    with pytest.raises(ValueError, match="tidak dapat dibaca") as refusal:
        parse_xlsx(_dressed_up(part, root, record))
    # Never opened, rather than opened and not understood.
    assert isinstance(refusal.value.__cause__, KeyError) and f"'{part}'" in str(refusal.value.__cause__)


def test_styles_dressed_up_as_a_sheet_are_not_opened(monkeypatch):
    seen = []
    real = parsers.apply_stylesheet
    monkeypatch.setattr(parsers, "apply_stylesheet", lambda a, wb: seen.append("xl/styles.xml" in a.NameToInfo) or real(a, wb))
    assert parse_xlsx(_dressed_up("xl/styles.xml", b"worksheet", b"row")).rows == [["1"]]
    assert seen == [False]


def test_attributes_openpyxl_keeps_of_every_row_add_up(monkeypatch):
    monkeypatch.setattr(parsers, "XLSX_MAX_ROW_ATTRIBUTES", 20_000)

    def with_rows(row: bytes) -> bytes:
        return _xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", row * 1_000 + b"</sheetData>"))

    # Every row Excel saves looks like this, and openpyxl keeps nothing of it.
    excel = b'<row spans="1:2" xmlns:x="http://schemas.microsoft.com/ac" x:dyDescent="0.25"/>'
    assert parse_xlsx(with_rows(excel)).rows == [["1"]]
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(with_rows(b'<row ht="15"/>'))


@pytest.mark.parametrize("row, kept", [('<row ht="15"/>', 310), ('<row ht="%s"/>' % ("\U0001f600" + "x" * 400), 1_949)], ids=["ordinary", "emoji"])
def test_a_kept_row_is_counted_at_what_it_takes(row, kept):
    """Bytes per row measured in openpyxl; counting less would let that much more through."""
    gauge = parsers._XlsxGauge()
    gauge.feed(f'<worksheet xmlns="{parsers.XLSX_NS}"><sheetData>{row}'.encode())
    assert kept <= gauge.row_attributes <= 1.5 * kept


@pytest.mark.parametrize("count, length", [(10_001, 1), (110, 10_000)], ids=["many", "long"])
def test_names_the_parser_remembers_add_up(count, length):
    """It keeps every distinct name, also those in rows already freed."""
    rows = b"".join(b"<row><c %s%d=''/></row>" % (b"a" * length, i) for i in range(count))
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", rows + b"</sheetData>")))


def _in_a_row(inside: bytes, sheet_attributes: bytes = b"") -> bytes:
    return _xlsx(
        SMALL,
        lambda xml: xml.replace(b"</sheetData>", b"<row><c>" + inside + b"</c></row></sheetData>")
        .replace(b"<worksheet ", b"<worksheet " + sheet_attributes, 1),
    )


# Every element openpyxl's sheet reader acts on, except those of a cell (c, f, v) and extLst.
SHEET_ELEMENTS = (
    "row col conditionalFormatting mergeCells hyperlinks dataValidations rowBreaks colBreaks customSheetViews "
    "sheetViews scenarios autoFilter tableParts sheetPr sheetFormatPr sheetProtection printOptions pageMargins "
    "pageSetup headerFooter legacyDrawing sheetData dimension"
).split()


@pytest.mark.parametrize("name", SHEET_ELEMENTS)
def test_elements_openpyxl_keeps_do_not_belong_inside_a_row(name):
    """It keeps them from any depth: 32 KB of rows within a row held 369 MB, 9 KB of rowBreaks 231 MB."""
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_in_a_row(b"<%s/>" % name.encode()))


def test_a_row_directly_inside_a_row_is_refused():
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", b"<row><row/></row></sheetData>")))


def test_a_text_inside_a_text_is_refused():
    """openpyxl stores each one, the count of records saw only the outer: 3 million passed in 136 KB."""
    strings = b'<sst xmlns="%s"><si><si><t>ab</t></si></si></sst>' % parsers.XLSX_NS.encode()
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_with_part(_xlsx(SMALL), "xl/sharedStrings.xml", strings))


def test_the_same_elements_where_they_belong_are_accepted():
    """Print settings kept per view hold page breaks as deep as a cell; Excel 2010 formats sit in extLst."""
    views = b'<customSheetViews><customSheetView guid="{0}"><rowBreaks><brk id="1"/></rowBreaks></customSheetView></customSheetViews>'
    newer = (
        b'<extLst><ext uri="{0}"><x14:conditionalFormattings xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">'
        b"<x14:conditionalFormatting/></x14:conditionalFormattings></ext></extLst>"
    )
    last = b'<row r="1048576" ht="15"/>'
    raw = _xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", last.replace(b"/>", b">" + newer + b"</row></sheetData>") + views + newer))
    assert parsers._measure_xlsx(raw)[1] == set()  # reading on to the last row takes a second


def test_a_long_namespace_address_is_refused_before_it_is_copied():
    """Every name carries a copy: 7 KB with 1,000 names under a 400 KB address took 421 MB to refuse."""
    names = b"".join(b"<p:a%d/>" % i for i in range(20))
    assert parse_xlsx(_in_a_row(names, b'xmlns:p="%s" ' % (b"u" * 300))).rows == [["1"]]
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_in_a_row(names, b'xmlns:p="%s" ' % (b"u" * 301)))


@pytest.mark.parametrize("prefixes", [[b"p%d" % i for i in range(101)], [b"p" * 301]], ids=["many", "long"])
def test_namespace_prefixes_the_parser_remembers_are_limited(prefixes):
    """They are not among its names: 3 million of them passed and took 359 MB."""
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_in_a_row(b"".join(b'<a xmlns:%s="u"/>' % prefix for prefix in prefixes)))


@pytest.mark.parametrize("number", [b"-" + b"9" * 4_000, b"-1.0000001e308", b"-1048577"], ids=["digits", "exponent", "just past"])
def test_a_row_number_no_sheet_has_is_refused(number):
    """openpyxl keeps it as an integer written out: 14 characters became 309 digits per row."""
    with pytest.raises(StorageError, match="terlalu besar"):
        parse_xlsx(_xlsx(SMALL, lambda xml: xml.replace(b"</sheetData>", b'<row r="%s"/></sheetData>' % number)))


def test_warnings_about_cells_do_not_stay_in_the_process():
    """Python remembers each distinct warning for good: 100,000 impossible dates (254 KB) left 32 MB behind."""
    raw = _xlsx([["id", "I1"], ["P1", date(2026, 1, 2)]], lambda xml: re.sub(rb"<v>46\d+</v>", b"<v>99999999</v>", xml))
    # In a process of its own: pytest discards the filters set while it imports the application.
    code = (
        "import sys; from app.parsers import parse_xlsx; from openpyxl.worksheet import _reader;"
        "print(parse_xlsx(sys.stdin.buffer.read()).rows, '99999999' in str(vars(_reader).get('__warningregistry__')))"
    )
    root = Path(__file__).parents[1]
    done = subprocess.run([sys.executable, "-c", code], input=raw, capture_output=True, cwd=root, check=True)
    assert done.stdout.decode().strip() == "[['#VALUE!']] False"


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


def test_broken_link_to_another_sheet_does_not_matter():
    link = b'</sheets>', b'<sheet xmlns:r="%s" name="Rusak" sheetId="9" r:id="rId99"/></sheets>'
    office = b"http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    raw = _edit(_xlsx(SMALL), "xl/workbook.xml", lambda xml: xml.replace(link[0], link[1] % office))
    assert parse_xlsx(raw).rows == [["1"]]


@pytest.mark.parametrize(
    "name",
    [
        "xl/charts/chart1.xml", "xl/externalLinks/externalLink1.xml", "xl/embeddings/oleObject1.bin",
        "xl/pivotCache/pivotCacheRecords1.xml", "xl/threadedComments/threadedComment1.xml", "customXml/item1.xml",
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
