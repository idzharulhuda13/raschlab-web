"""Parsers and classification rules for tabular and Winsteps datasets.

Pure functions converting in-memory raw bytes (CSV, XLSX, .CON, .prn) into
standardised person-item matrices without database or disk I/O.
Per PLAN.md D2, D4, and D5, parsing and classification live in the platform
to keep the parity-verified engine frozen while guaranteeing zero drift
between preview, commit, and verification tests.
"""

import csv
import io
import re
import warnings
import zipfile
from xml.parsers import expat
from typing import Any, Iterable, NamedTuple
from openpyxl.reader.excel import ExcelReader
from openpyxl.styles.stylesheet import apply_stylesheet
from openpyxl.worksheet import _reader as openpyxl_reader
from openpyxl.worksheet._read_only import ReadOnlyWorksheet

from raschlab.control import NUMERIC_DIRECTIVES
from app.storage import (
    MAX_CELLS as _MAX_CELLS,
    MAX_UPLOAD_BYTES as _MAX_UPLOAD_BYTES,
    StorageError as _StorageError,
)

__all__ = [
    "CANONICAL_CLASSES",
    "DEFAULT_MISSING_TOKENS",
    "KEY_ROW_LABELS",
    "MAX_DISTINCT_TOKENS_PER_ITEM",
    "PERSON_LABEL_HEADERS",
    "ParsedDataset",
    "PrnDataset",
    "classify",
    "count_all_missing_persons",
    "default_mapping",
    "distinct_tokens",
    "implausible_item_columns",
    "missing_per_item",
    "parse_control",
    "parse_delimited",
    "parse_prn",
    "parse_xlsx",
    "validate_mapping",
]

# Canonical response classifications defined by PLAN.md D5.
CANONICAL_CLASSES: frozenset[str] = frozenset({"correct", "incorrect", "missing"})

# Standard missing tokens for delimited/spreadsheet tables (matches pandas default NA).
DEFAULT_MISSING_TOKENS: frozenset[str] = frozenset({"", "na", "n/a", "x", ".", "-"})

# Column 0 headers that signal an explicit person identifier rather than an item response.
PERSON_LABEL_HEADERS: frozenset[str] = frozenset(
    {
        "id",
        "nama",
        "name",
        "no",
        "respondent",
        "person",
        "responden",
        "responden_id",
        "nama_responden",
        "subjek",
        "subjek_id",
        "siswa",
        "peserta",
        "kode",
        "kode_responden",
        "no_responden",
        "no_peserta",
        "id_siswa",
        "kode_siswa",
        "nisn",
        "nis",
        "murid",
        "student_code",
        "participant",
        "subject",
        # Identity columns as exported by the assessment platforms in use.
        # Without these, the identity column is read as an item column, which both
        # loses the real person identifiers and turns every identifier into a
        # response token that the mapping page would have to enumerate.
        "username",
        "user",
        "user_id",
        "uname",
        "login",
        "akun",
        "peserta_id",
        "id_peserta",
        "nomor",
        "nomor_peserta",
        "no_peserta",
        "nopes",
        "kode_peserta",
        "nis",
        "nisn",
        "nip",
        "kandidat",
        "testee",
        "uid",
        "subject",
        "subject_id",
        "respondent_id",
        "person_id",
        "sample",
        "sampel",
        "nama_siswa",
        "nama_peserta",
        "nama_lengkap",
        "nama_murid",
        "no.",
        "no_urut",
        "no._urut",
        "no_absen",
        "no._absen",
        "no._peserta",
    }
)

# A first cell naming the answer-key row of a wide matrix export.
KEY_ROW_LABELS: frozenset[str] = frozenset(
    {
        "kunci",
        "kunci_jawaban",
        "kunci_jawaban_benar",
        "jawaban",
        "key",
        "answer_key",
        "answerkey",
    }
)

# A first cell naming a summary row under the matrix. Counted as a respondent it would shift every measure.
TOTAL_ROW_LABELS: frozenset[str] = frozenset(
    {
        "jumlah",
        "total",
        "jumlah_benar",
        "total_benar",
        "jumlah_skor",
        "total_skor",
        "rata_rata",
        "rerata",
        "mean",
        "average",
    }
)

# An item column whose values are this many distinct tokens, and mostly unique per
# row, is an identity column that was not recognised by PERSON_LABEL_HEADERS.
MAX_DISTINCT_TOKENS_PER_ITEM: int = 64
UNIQUE_COLUMN_RATIO: float = 0.5

# The widest and longest sheet Excel can hold. A wider matrix only yields a page too large to serve.
MAX_ITEM_COLUMNS: int = 16_384
XLSX_MAX_ROWS: int = 1_048_576

# openpyxl holds a whole <row> (or <si>) as XML nodes before it can drop it, at roughly 90 bytes of
# memory per byte of XML in the worst case: a 12 KB upload holding one 8 MB row took 677 MB.
XLSX_MAX_STRETCH: int = 3 * 1024 * 1024
XLSX_MAX_UNPACKED: int = 256 * 1024 * 1024
XLSX_MAX_RECORDS: int = XLSX_MAX_ROWS
# Three things outlive a finished row: its attributes, unless it has only r, spans and those of other
# namespaces, every distinct element or attribute name, and every distinct namespace prefix. The first is
# bytes of memory, about 350,000 rows with every attribute LibreOffice writes; the largest number of names
# seen in a real part is 88.
XLSX_MAX_ROW_ATTRIBUTES: int = 256 * 1024 * 1024
XLSX_MAX_NAMES: int = 10_000
XLSX_MAX_NAMES_LENGTH: int = 1_000_000
XLSX_MAX_PREFIXES: int = 100
# Of a prefix or a namespace address. Each name carries a copy of its address, so a long one costs memory
# before the names are added up; real addresses stay under 100 characters.
XLSX_MAX_NAMESPACE_LENGTH: int = 300
# openpyxl pads each row to its rightmost cell: one stray cell in column XFD costs 16,384 cells.
XLSX_MAX_PADDED_CELLS: int = 20_000_000
XLSX_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
# The one element openpyxl frees while reading, per root element, and how deep it sits.
XLSX_RECORDS: dict[str, tuple[str, int]] = {
    f"{XLSX_NS}}}worksheet": (f"{XLSX_NS}}}row", 3),
    f"{XLSX_NS}}}sst": (f"{XLSX_NS}}}si", 2),
}
XLSX_CELL, XLSX_FORMULA, XLSX_VALUE, XLSX_CALC = (f"{XLSX_NS}}}{tag}" for tag in ("c", "f", "v", "calcPr"))
# openpyxl acts on each of these at any depth and keeps something of most, so none may stand inside a record,
# which is counted as freed. Taken from its reader: what a cell holds is the exception, not the rule.
XLSX_NOT_IN_RECORD: set[str] = {
    tag[1:] for name, tag in vars(openpyxl_reader).items() if name.endswith("_TAG")
} - {XLSX_CELL, XLSX_FORMULA, XLSX_VALUE, f"{XLSX_NS}}}extLst"} | {f"{XLSX_NS}}}si"}
# openpyxl warns about every cell with an impossible date, and Python remembers each distinct warning for good.
warnings.filterwarnings("ignore", module=r"openpyxl\.")
# Parts openpyxl does not need for the cells, and which may be legitimately large. They are not measured,
# so the reader is not allowed to see them either: a sheet stored under one of these names does not open.
XLSX_UNREAD_PARTS: tuple[str, ...] = (
    "xl/media/",
    "xl/embeddings/",
    "xl/pivotCache/",
    "xl/drawings/",
    "xl/charts/",
    "xl/externalLinks/",
    "xl/comments",
    "xl/threadedComments/",
    "xl/calcChain.xml",
    "customXml/",
)


def _cells_over_limit(total_cells: int) -> str:
    """Message for a matrix larger than MAX_CELLS, carrying the observed size."""
    return (
        f"Dataset cell count exceeds MAX_CELLS limit ({_MAX_CELLS}) "
        f"(found {total_cells} cells)"
    )


def _normalize_header(header: str) -> str:
    s = header.strip().rstrip("*").strip().lower()
    return re.sub(r"[\s\-_]+", "_", s)


class ParsedDataset(NamedTuple):
    """Standard container for wide person-by-item response matrices."""

    person_labels: list[str]
    item_labels: list[str]
    rows: list[list[str]]
    key: list[str] | None = None

    @property
    def matrix(self) -> list[list[str]]:
        return self.rows


class PrnDataset(NamedTuple):
    """Container for parsed fixed-width Winsteps matrix rows."""

    person_labels: list[str]
    rows: list[str]

    @property
    def labels(self) -> list[str]:
        return self.person_labels


def _sniff_delimiter(sample: str | Iterable[str]) -> str:
    delims = [",", ";", "\t"]
    if isinstance(sample, str):
        lines = [line for line in sample.splitlines() if line.strip()]
    else:
        lines = [line for line in sample if line.strip()]

    sample_lines = lines[:10]
    if not sample_lines:
        return ","

    best_delim = ","
    best_count = 1
    widest = {}

    for d in delims:
        try:
            reader = csv.reader(sample_lines, delimiter=d)
            counts = [len(row) for row in reader]
        except Exception:
            continue
        widest[d] = max(counts, default=1)
        if counts and all(c == counts[0] for c in counts) and counts[0] > 1:
            if counts[0] > best_count:
                best_count = counts[0]
                best_delim = d

    if best_count == 1 and widest:
        # Ragged rows agree on no delimiter; the one that splits at all is still the right one.
        return max(widest, key=widest.get)
    return best_delim


def _format_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return str(val)
    if isinstance(val, float) and val.is_integer():
        return str(int(val))
    return str(val).strip()


NO_HEADER_MSG = (
    "Berkas tidak memuat baris judul kolom. "
    "Baris pertama terbaca sebagai baris data, bukan nama kolom."
)
DUPLICATE_COLUMN_MSG = (
    "Nama kolom butir '{label}' muncul lebih dari satu kali. "
    "Beri nama setiap kolom butir yang berbeda."
)


def _looks_like_data(cell: str) -> bool:
    """A blank or numeric header cell is a value, not a column name."""
    if not cell.strip():
        return True
    try:
        float(cell.strip().replace(",", "."))
    except ValueError:
        return False
    return True


WIDE_ROW_MSG = (
    "Baris ke-{row} berisi lebih banyak kolom daripada baris judul, jadi jawaban bisa bergeser atau hilang. "
    "Beri judul pada setiap kolom, hapus baris lain di atas baris judul, dan apit nama yang memuat "
    "pemisah kolom dengan tanda kutip."
)
KEY_ROW_GAP_MSG = (
    "Baris kunci jawaban kosong pada kolom '{label}'. Isi kuncinya, "
    "atau hapus kolom itu bila bukan butir (misalnya kolom skor)."
)
TOTAL_ROW_MSG = "Baris '{label}' (baris ke-{row}) berisi ringkasan, bukan peserta. Hapus baris itu, lalu unggah lagi."
OPEN_QUOTE_MSG = (
    "Ada tanda kutip (\") yang tidak ditutup, jadi beberapa baris terbaca sebagai satu sel. "
    "Hapus atau lengkapi tanda kutip itu. Kalau kutipnya sudah lengkap, hapus baris baru di dalam sel. "
    "Lalu unggah lagi."
)
XLSX_TOO_BIG_MSG = (
    "Isi berkas XLSX terlalu besar setelah dibuka. "
    "Salin tabel respon ke berkas baru, atau simpan sebagai CSV, lalu unggah lagi."
)
XLSX_FORMULA_MSG = (
    "Berkas XLSX memuat rumus yang belum dihitung, jadi nilainya belum ada. "
    "Buka berkas itu di Excel atau LibreOffice, simpan sebagai CSV, lalu unggah CSV-nya."
)


def _reject_too_many_items(n_items: int) -> None:
    if n_items > MAX_ITEM_COLUMNS:
        found, limit = (f"{n:,}".replace(",", ".") for n in (n_items, MAX_ITEM_COLUMNS))
        raise _StorageError(f"Berkas memuat {found} kolom butir, paling banyak {limit}.")


def _decode(raw: bytes) -> str:
    """UTF-8 first, then the Windows code page Excel uses for a plain "CSV" save."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
    if "\x00" in text:
        raise _StorageError("Berkas bukan teks biasa. Simpan ulang sebagai CSV UTF-8.")
    return text


def _reject_unrecognised_header(header: list[str], has_person_col: bool) -> None:
    """Refuse a first row only when the WHOLE row reads as data, not as column names.

    A first cell holding a word is a column name: without a recognised identity
    alias that column is simply the first item column, which is why item names may
    legitimately be numeric (`case,1,2,3`). A header-less export starts with a value
    in every column, the identity cell included, so that is the only shape refused.
    """
    if has_person_col or len(header) < 2:
        return
    if _looks_like_data(header[0]) and all(_looks_like_data(cell) for cell in header[1:]):
        raise _StorageError(NO_HEADER_MSG)


def _reject_duplicate_columns(item_labels: list[str]) -> None:
    """Two columns that normalise to one name are ambiguous for anchors and tables."""
    seen: set[str] = set()
    for cell in item_labels:
        key = _normalize_header(cell)
        if not key:
            continue
        if key in seen:
            raise _StorageError(DUPLICATE_COLUMN_MSG.format(label=cell.strip()))
        seen.add(key)


def _build_table(cell_rows: Iterable[list[str]], n_lines: int = 0) -> ParsedDataset:
    """Turn stripped cell rows, header first, into labels, cells, and the optional key row.

    ``n_lines`` is the known row count of the file, used to report its whole size over the cap.
    """
    header: list[str] | None = None
    has_person_col, item_labels = False, []
    person_labels, rows = [], []
    answer_key: list[str] | None = None
    total_cells, line_no, margin = 0, 0, 0

    for cells in cell_rows:
        if not any(cells):
            continue
        line_no += 1

        if header is None:
            header = list(cells)
            while not header[-1]:
                header.pop()
            # Untitled columns before a recognised identity column (a table starting in column B, a
            # pandas index) are margin, not items.
            blanks = next(i for i, cell in enumerate(header) if cell)
            if blanks and _normalize_header(header[blanks]) in PERSON_LABEL_HEADERS:
                margin, header = blanks, header[blanks:]
            # A blank corner above the names (pandas index, Excel) is an identity column without a title.
            blank_corner = not header[0] and not all(_looks_like_data(c) for c in header)
            has_person_col = blank_corner or _normalize_header(header[0]) in PERSON_LABEL_HEADERS
            item_labels = header[1:] if has_person_col else header
            _reject_too_many_items(len(item_labels))
            _reject_unrecognised_header(header, has_person_col)
            _reject_duplicate_columns(item_labels)
            continue

        cells = cells[margin:]
        if not any(cells):
            continue  # a note in the margin
        if any(cells[len(header) :]):
            raise _StorageError(WIDE_ROW_MSG.format(row=line_no))

        n_items = len(item_labels)
        first = 1 if has_person_col else 0
        item_cells = cells[first : first + n_items]
        item_cells.extend([""] * (n_items - len(item_cells)))

        # A row whose first cell names the answer key, with every item filled, is the
        # key row of the export: it is the key, never a respondent.
        label = _normalize_header(cells[0]) if has_person_col and cells else ""
        if answer_key is None and label in KEY_ROW_LABELS and item_cells:
            if all(item_cells):
                answer_key = item_cells
                continue
            if not rows and 2 * sum(map(bool, item_cells)) > n_items:
                # Mostly filled and first under the header: a key with a gap, not a person of that name.
                raise _StorageError(KEY_ROW_GAP_MSG.format(label=item_labels[item_cells.index("")]))
        if label in TOTAL_ROW_LABELS:
            raise _StorageError(TOTAL_ROW_MSG.format(label=cells[0], row=line_no))

        total_cells += n_items
        if total_cells > _MAX_CELLS:
            # Report the whole file, not the partial count at the moment the cap tripped.
            raise _StorageError(_cells_over_limit(max(total_cells, (n_lines - 1) * n_items)))

        person_labels.append((cells[0] if has_person_col and cells else "") or f"P{len(rows) + 1:04d}")
        rows.append(item_cells)

    return ParsedDataset(person_labels=person_labels, item_labels=item_labels, rows=rows, key=answer_key)


def parse_delimited(raw: bytes) -> ParsedDataset:
    """Parse delimited text (UTF-8, or Windows-1252) into person labels, item labels, and cells."""
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise _StorageError(
            f"Payload size {len(raw)} bytes exceeds MAX_UPLOAD_BYTES ({_MAX_UPLOAD_BYTES})"
        )

    # Not splitlines(): it also breaks on U+2028 and friends, which occur inside pasted names.
    lines = re.split(r"\r\n|\r|\n", _decode(raw))
    non_empty = [line for line in lines if line.strip()]
    if not non_empty:
        return ParsedDataset(person_labels=[], item_labels=[], rows=[])

    # An unclosed quote swallows everything to the end of the file, this last line included.
    end_mark = ["\x00"]
    delimiter = _sniff_delimiter(non_empty[:10])
    reader = csv.reader((line + "\n" for line in lines + end_mark), delimiter=delimiter)

    def quotes_all_match() -> bool:
        try:
            for _ in csv.reader((line + "\n" for line in lines), delimiter=delimiter, strict=True):
                pass
        except csv.Error:
            return False
        return True

    def cell_rows() -> Iterable[list[str]]:
        separators = 0
        try:
            for row in reader:
                if row == end_mark:
                    return
                if not any(cell.strip() for cell in row):
                    continue  # above the header it would be taken for the header
                is_header, separators = not separators, separators or len(row) - 1
                # Two unclosed quotes close each other: the cell between them holds whole rows. A long
                # question used as a column name looks the same but is quoted properly. Among respondents
                # even proper quoting proves nothing: "Budi,1,0 / Ani",1,1 is valid and loses Budi.
                if separators and any("\n" in c and c.count(delimiter) >= separators for c in row):
                    if not (is_header and quotes_all_match()):
                        break
                yield [c.strip() for c in row]
        except csv.Error:
            pass  # one cell longer than the csv module allows, which only an open quote produces
        raise _StorageError(OPEN_QUOTE_MSG)

    return _build_table(cell_rows(), n_lines=len(non_empty))


class _XlsxGauge:
    """Measure how much XML openpyxl would hold at once, with the same parser it uses.

    Only a finished record is freed; whatever stands between two records stays in memory until the end.
    Counting closing tags as text is not enough: a comment, a nested row or a foreign namespace all
    look like the end of a record while the real row keeps growing.
    """

    def __init__(self) -> None:
        self.depth = self.records = self.fed = self.freed = self.opened_at = self.row_attributes = 0
        self.is_empty = self.in_record = False
        self.chunk = b""
        self.root = ""
        self.record: tuple[str, int] | None = None
        self.cell_type: str | None = None
        self.result: str | None = None  # of the formula in this cell; None when the cell holds no formula
        self.has_formula = self.has_result = self.lacks_result = self.recalculates = False
        # The separator ElementTree uses: with another one, a crafted namespace fails here but not there.
        self.parser = expat.ParserCreate(namespace_separator="}")
        self.parser.StartElementHandler = self._start
        self.parser.EndElementHandler = self._end
        self.prefixes: set[str | None] = set()
        self.parser.StartNamespaceDeclHandler = self._namespace
        self.parser.StartDoctypeDeclHandler = self._refuse  # no writer emits one, and entities expand

    def _refuse(self, *_: Any) -> None:
        raise _StorageError(XLSX_TOO_BIG_MSG)

    def _namespace(self, prefix: str | None, address: str | None) -> None:
        self.prefixes.add(prefix)
        longest = max(len(prefix or ""), len(address or ""))
        if len(self.prefixes) > XLSX_MAX_PREFIXES or longest > XLSX_MAX_NAMESPACE_LENGTH:
            self._refuse()

    def _check_row_number(self, number: str) -> None:
        # Kept as an integer written out: "-1e308" costs 309 digits per row.
        try:
            if abs(float(number)) > XLSX_MAX_ROWS:
                self._refuse()
        except ValueError:
            pass  # openpyxl stops at it too

    def _start(self, name: str, attributes: dict[str, str]) -> None:
        if not self.depth:
            self.root, self.record = name, XLSX_RECORDS.get(name)
        self.depth += 1
        if (name, self.depth) == self.record:
            self.opened_at, self.is_empty, self.in_record = self.parser.CurrentByteIndex, True, True
            self._check_row_number(attributes.get("r", "1"))
            if any(key not in ("r", "spans") and "}" not in key for key in attributes):
                # The dictionary and its place among the rows, then each text (one emoji widens all of it).
                self.row_attributes += 290 + sum(
                    64 + len(value) * (1 if value.isascii() else 4) for value in attributes.values()
                )
                if self.row_attributes > XLSX_MAX_ROW_ATTRIBUTES:
                    self._refuse()
            return
        self.is_empty = False
        if self.in_record and name in XLSX_NOT_IN_RECORD:
            self._refuse()
        if name == XLSX_CELL:
            self.cell_type = attributes.get("t")
        elif name == XLSX_FORMULA:
            self.has_formula, self.result = True, ""
        elif name == XLSX_VALUE and self.result is not None:
            self.parser.CharacterDataHandler = self._text
        elif name == XLSX_CALC:
            # Not openpyxl's calcPr.fullCalcOnLoad: that one defaults to True for every file Excel saves.
            self.recalculates = attributes.get("fullCalcOnLoad") in ("1", "true")

    def _text(self, text: str) -> None:
        self.result = (self.result + text)[:20]  # enough to tell a result from none or 0

    def _end(self, name: str) -> None:
        if name == XLSX_VALUE:
            self.parser.CharacterDataHandler = None
        elif name == XLSX_CELL and self.result is not None:
            # A formula that yields an empty text is stored as t="str".
            self.lacks_result = self.lacks_result or not (self.result or self.cell_type == "str")
            self.has_result = self.has_result or bool(self.result.strip("0."))
            self.result = None
        if (name, self.depth) == self.record:
            self.records += 1
            self.in_record = False
            # The parser points after <row/> but before </row>. When an empty record could be either, count
            # it as the first: that frees a few bytes too little, never too much.
            closed_at = self.parser.CurrentByteIndex
            tag = b"</" + name[len(XLSX_NS) + 1 :].encode()
            in_chunk = closed_at - (self.fed - len(self.chunk))
            if not self.is_empty or (in_chunk >= 0 and self.chunk.startswith(tag, in_chunk)):
                closed_at += len(tag) + 1
            self._check(closed_at)
            self.freed += closed_at - self.opened_at
        self.depth -= 1

    def _check(self, position: int) -> None:
        if position - self.freed > XLSX_MAX_STRETCH:
            self._refuse()

    def feed(self, chunk: bytes) -> None:
        self.chunk = chunk
        self.fed += len(chunk)
        self.parser.Parse(chunk)
        names = self.parser.intern  # with a namespace handler, None is among them
        if len(names) > XLSX_MAX_NAMES or sum(len(name or "") for name in names) > XLSX_MAX_NAMES_LENGTH:
            self._refuse()
        # Not the parser's own position: it holds back an unfinished token and stays behind.
        self._check(self.fed)


def _measure_xlsx(raw: bytes) -> tuple[dict[str, str], set[str]]:
    """Stream every part once and refuse a workbook that would not fit in memory when parsed.

    Returns the root element of each part, and the parts whose formulas nobody calculated. openpyxl stores
    no result; xlsxwriter stores 0 everywhere and asks for a recalculation on load. Read as they are,
    those cells would count as missing or wrong.
    """
    unpacked = records = 0
    roots, no_result, all_zero, recalculates = {}, set(), set(), False
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for info in archive.infolist():
            if info.filename.startswith(XLSX_UNREAD_PARTS):
                continue
            gauge = _XlsxGauge()
            is_xml = True
            with archive.open(info) as part:
                while chunk := part.read(1024 * 1024):
                    unpacked += len(chunk)
                    if is_xml:
                        try:
                            gauge.feed(chunk)
                        except expat.ExpatError:
                            is_xml = False  # an image, or XML openpyxl will stop at in the same place
                    if unpacked > XLSX_MAX_UNPACKED or records + gauge.records > XLSX_MAX_RECORDS:
                        raise _StorageError(XLSX_TOO_BIG_MSG)
            records += gauge.records
            roots[info.filename] = gauge.root
            recalculates = recalculates or gauge.recalculates
            if gauge.lacks_result:
                no_result.add(info.filename)
            if gauge.has_formula and not gauge.has_result:
                all_zero.add(info.filename)
    return roots, no_result | all_zero if recalculates else no_result


def _xlsx_rows(ws: Any) -> Iterable[list[str]]:
    # The declared <dimension> is only a hint, and some exporters write "A1" for the whole sheet.
    ws.reset_dimensions()
    padded = 0
    # One stored text can fill many cells; stripping it per cell would copy it each time.
    stripped: dict[str, str] = {}
    for idx, row in enumerate(ws.iter_rows(values_only=True)):
        padded += len(row)
        if idx >= XLSX_MAX_ROWS or padded > XLSX_MAX_PADDED_CELLS:
            raise _StorageError(XLSX_TOO_BIG_MSG)
        cells = []
        for value in row:
            if isinstance(value, str):
                if value not in stripped:
                    stripped[value] = value.strip()
                cells.append(stripped[value])
            else:
                cells.append(_format_cell(value))
        yield cells


def parse_xlsx(raw: bytes) -> ParsedDataset:
    """Read first sheet of an Excel workbook in read-only mode under memory caps."""
    if len(raw) > _MAX_UPLOAD_BYTES:
        raise _StorageError(
            f"Payload size {len(raw)} bytes exceeds MAX_UPLOAD_BYTES ({_MAX_UPLOAD_BYTES})"
        )

    try:
        roots, uncalculated = _measure_xlsx(raw)
        reader = ExcelReader(io.BytesIO(raw), read_only=True, data_only=True, keep_links=False)
        with reader.archive as archive:
            measured = {n: i for n, i in archive.NameToInfo.items() if not n.startswith(XLSX_UNREAD_PARTS)}

            def allow(kind: str | None) -> None:
                # Records are freed only by the reader made for them, so a part that was measured as a sheet
                # opens as nothing else, and the unmeasured parts do not open at all.
                archive.NameToInfo.clear()
                for name, info in measured.items():
                    if roots[name] not in XLSX_RECORDS or roots[name] == kind:
                        archive.NameToInfo[name] = info

            # Not reader.read(): it opens every sheet, so a chart on its own tab would need its drawing,
            # and a part listed many times would be parsed as often while it was measured once.
            allow(None)
            reader.read_manifest()
            allow(f"{XLSX_NS}}}sst")
            reader.read_strings()
            allow(None)
            reader.read_workbook()
            apply_stylesheet(archive, reader.wb)
            reader.parser.rels  # read and kept now, find_sheets() would open them among the sheets
            allow(f"{XLSX_NS}}}worksheet")
            for sheet, rel in reader.parser.find_sheets():
                if rel.Type.endswith("/worksheet"):
                    if rel.target in uncalculated:
                        raise _StorageError(XLSX_FORMULA_MSG)
                    ws = ReadOnlyWorksheet(reader.wb, sheet.name, rel.target, reader.shared_strings)
                    return _build_table(_xlsx_rows(ws))
            return ParsedDataset(person_labels=[], item_labels=[], rows=[])
    except _StorageError:
        raise
    except Exception as exc:
        raise ValueError("isi XLSX tidak dapat dibaca. Simpan ulang dari Excel, lalu unggah lagi.") from exc


def _layout_directive(control: dict[str, Any], name: str, default: int | None = None) -> int:
    value = control.get(name, control.get(name.lower(), default))
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} pada berkas kontrol harus berupa bilangan bulat minimal 1.")
    return value


def parse_control(raw: bytes) -> dict[str, Any]:
    """Parse Winsteps control directives from the &INST ... &END block."""
    lines = _decode(raw).splitlines()
    inst_idx: int | None = None
    end_idx: int | None = None

    for i, line in enumerate(lines):
        s = line.strip().upper()
        if s.startswith("&INST") and inst_idx is None:
            inst_idx = i
        elif s.startswith("&END") and inst_idx is not None:
            end_idx = i
            break

    if inst_idx is None:
        raise ValueError("Berkas kontrol tidak memuat blok &INST.")
    if end_idx is None:
        raise ValueError("Berkas kontrol tidak memuat &END setelah &INST.")

    result: dict[str, Any] = {}
    for line in lines[inst_idx + 1 : end_idx]:
        content = line.split(";", 1)[0]
        if "=" not in content:
            continue
        key_raw, val_raw = content.split("=", 1)
        key, val = key_raw.strip().upper(), val_raw.strip()

        if key in NUMERIC_DIRECTIVES:
            try:
                result[key] = int(val)
            except ValueError:
                try:
                    result[key] = float(val)
                except ValueError:
                    result[key] = str(val)
        else:
            result[key] = str(val)

    if "KEY1" in result:
        result["KEY1"] = str(result["KEY1"])
        if "NI" in result and len(result["KEY1"]) != _layout_directive(result, "NI"):
            raise ValueError(
                f"Panjang kunci jawaban pada berkas kontrol ({len(result['KEY1'])}) tidak sama dengan NI ({result['NI']})."
            )

    return result


def parse_prn(raw: bytes, control: dict[str, Any]) -> PrnDataset:
    """Parse fixed-width Winsteps matrix rows using control directives."""
    item1 = _layout_directive(control, "ITEM1")
    ni = _layout_directive(control, "NI")
    name1 = _layout_directive(control, "NAME1", default=1)
    namlen = _layout_directive(control, "NAMLEN")
    _reject_too_many_items(ni)

    lines = _decode(raw).splitlines()
    labels, rows = [], []
    total_cells = 0

    for line in lines:
        if not line.strip():
            continue
        total_cells += ni
        if total_cells > _MAX_CELLS:
            raise _StorageError(_cells_over_limit(total_cells))
        labels.append(line[name1 - 1 : name1 - 1 + namlen].strip())
        raw_row = line[item1 - 1 : item1 - 1 + ni]
        rows.append(raw_row.ljust(ni, " "))

    return PrnDataset(person_labels=labels, rows=rows)


def classify(
    value: str,
    mapping: dict[str, str] | None = None,
    *,
    key_char: str | None = None,
    codes: str | set[str] | None = None,
) -> str:
    """Classify a response token into 'correct', 'incorrect', or 'missing' per D5."""
    if key_char is not None or codes is not None:
        valid_codes = set(codes) if codes is not None else set("ABCDE")
        if value not in valid_codes:
            return "missing"
        if key_char is not None and value == key_char:
            return "correct"
        return "incorrect"

    if mapping is not None:
        val_str = str(value)
        cls = (
            mapping.get(val_str)
            or mapping.get(val_str.strip())
            or mapping.get(val_str.strip().lower())
        )
        if cls in CANONICAL_CLASSES:
            return cls
        if cls is not None:
            raise ValueError(f"Invalid canonical class '{cls}' for token '{value}'")
        raise ValueError(f"Unassigned token: '{value}'")

    val_str = str(value).strip()
    if val_str.lower() in DEFAULT_MISSING_TOKENS:
        return "missing"
    if val_str == "1":
        return "correct"
    if val_str == "0":
        return "incorrect"
    raise ValueError(f"Unassigned token: '{value}'")


def implausible_item_columns(
    data: ParsedDataset | PrnDataset | list[list[str]],
) -> list[tuple[str, int, int]]:
    """Return ``(label, distinct, rows)`` for item columns that cannot be answer codes.

    A response column holds a small set of codes (A-E, 0/1, missing markers). A column
    whose values are almost all unique is an identity column that ``PERSON_LABEL_HEADERS``
    did not recognise: reading it as an item column loses the real identifiers and turns
    every identifier into a token the mapping page would have to enumerate.
    """
    if isinstance(data, ParsedDataset):
        rows = data.rows
        labels = list(data.item_labels)
    elif isinstance(data, PrnDataset):
        rows = data.rows
        labels = [f"I{i + 1:02d}" for i in range(len(rows[0]) if rows else 0)]
    else:
        rows = data
        labels = [f"I{i + 1:02d}" for i in range(len(rows[0]) if rows else 0)]

    n_rows = len(rows)
    if n_rows == 0 or not labels:
        return []

    offenders: list[tuple[str, int, int]] = []
    for idx, label in enumerate(labels):
        values = {row[idx].strip() for row in rows if idx < len(row) and row[idx].strip()}
        distinct = len(values)
        if distinct > MAX_DISTINCT_TOKENS_PER_ITEM and distinct >= UNIQUE_COLUMN_RATIO * n_rows:
            offenders.append((str(label), distinct, n_rows))
    return offenders


def distinct_tokens(
    data: ParsedDataset | PrnDataset | list[list[str]] | list[str] | tuple[list[str], list[str]],
) -> dict[str, int]:
    """Tally distinct response tokens across all item cells."""
    if isinstance(data, (ParsedDataset, PrnDataset)):
        rows = data.rows
    elif isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], list):
        rows = data[1]
    else:
        rows = data

    counts: dict[str, int] = {}
    if not rows:
        return counts

    if isinstance(rows[0], str):
        for row in rows:
            for char in row:
                counts[char] = counts.get(char, 0) + 1
    else:
        for row in rows:
            for cell in row:
                token = str(cell).strip() if cell is not None else ""
                counts[token] = counts.get(token, 0) + 1

    return counts


def validate_mapping(tokens: Iterable[str], mapping: dict[str, str]) -> list[str]:
    """Return all tokens lacking an explicit assignment in CANONICAL_CLASSES."""
    unassigned: list[str] = []
    for token in tokens:
        t_str = str(token)
        cls = (
            mapping.get(t_str)
            or mapping.get(t_str.strip())
            or mapping.get(t_str.strip().lower())
        )
        if cls not in CANONICAL_CLASSES:
            unassigned.append(t_str)
    return unassigned


def default_mapping(tokens: Iterable[str]) -> dict[str, str]:
    """Build default Path A value mapping for distinct tokens per PLAN.md D5."""
    mapping: dict[str, str] = {}
    tokens_list = list(tokens)
    remaining: list[str] = []

    for t in tokens_list:
        if str(t).strip().lower() in DEFAULT_MISSING_TOKENS:
            mapping[t] = "missing"
        else:
            remaining.append(t)

    remaining_clean = {str(t).strip() for t in remaining}
    if remaining_clean.issubset({"0", "1"}) and remaining_clean:
        for t in remaining:
            clean = str(t).strip()
            if clean == "1":
                mapping[t] = "correct"
            elif clean == "0":
                mapping[t] = "incorrect"

    return mapping


def missing_per_item(
    data: ParsedDataset | PrnDataset | list[list[str]] | list[str] | tuple[list[str], list[str]],
    mapping: dict[str, str] | None = None,
    *,
    codes: str | set[str] | None = None,
    extra_missing: str = "",
) -> list[int]:
    """Compute per-item missing count vector across respondents.

    If extra_missing is provided, any characters in extra_missing are treated
    as missing responses, even if they appear in codes.
    """
    if isinstance(data, (ParsedDataset, PrnDataset)):
        rows = data.rows
    elif isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], list):
        rows = data[1]
    else:
        rows = data

    if not rows:
        return []

    is_prn = isinstance(rows[0], str)
    n_items = len(rows[0])
    counts = [0] * n_items
    extra_missing_set = set(extra_missing) if extra_missing else set()

    if is_prn:
        valid_codes = (set(codes) if codes is not None else set("ABCDE")) - extra_missing_set
        for row in rows:
            for c in range(n_items):
                char = row[c] if c < len(row) else " "
                if char not in valid_codes:
                    counts[c] += 1
    else:
        for row in rows:
            for c in range(n_items):
                cell = row[c] if c < len(row) else ""
                token = str(cell).strip()
                if extra_missing_set and token in extra_missing_set:
                    counts[c] += 1
                elif mapping is not None:
                    cls = mapping.get(token) or mapping.get(token.lower())
                    if cls == "missing":
                        counts[c] += 1
                else:
                    if token.lower() in DEFAULT_MISSING_TOKENS:
                        counts[c] += 1

    return counts


def count_all_missing_persons(
    data: ParsedDataset | PrnDataset | list[list[str]] | list[str] | tuple[list[str], list[str]],
    mapping: dict[str, str] | None = None,
    *,
    codes: str | set[str] | None = None,
    extra_missing: str = "",
) -> int:
    """Count respondents whose item responses are all missing."""
    if isinstance(data, (ParsedDataset, PrnDataset)):
        rows = data.rows
    elif isinstance(data, tuple) and len(data) == 2 and isinstance(data[1], list):
        rows = data[1]
    else:
        rows = data

    if not rows:
        return 0

    is_prn = isinstance(rows[0], str)
    extra_missing_set = set(extra_missing) if extra_missing else set()
    count = 0

    if is_prn:
        valid_codes = (set(codes) if codes is not None else set("ABCDE")) - extra_missing_set
        for row in rows:
            if not row:
                continue
            if all(char not in valid_codes for char in row):
                count += 1
    else:
        for row in rows:
            if not row:
                continue
            row_all_missing = True
            for cell in row:
                token = str(cell).strip() if cell is not None else ""
                if extra_missing_set and token in extra_missing_set:
                    continue
                if mapping is not None:
                    cls = mapping.get(token) or mapping.get(token.lower())
                    if cls != "missing":
                        row_all_missing = False
                        break
                else:
                    if token.lower() not in DEFAULT_MISSING_TOKENS:
                        row_all_missing = False
                        break
            if row_all_missing:
                count += 1

    return count