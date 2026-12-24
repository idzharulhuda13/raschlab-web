"""Write tests/fixtures/unggahan/: one small synthetic table, saved the way different programs save it.

The files are committed, so the suite needs none of these programs. To write them again:
    pip install xlsxwriter pandas openpyxl    (and LibreOffice on PATH as soffice)
    python tests/fixtures/make_upload_files.py
"""

import base64
import csv
import io
import subprocess
import tempfile
from pathlib import Path

import openpyxl
import pandas as pd
import xlsxwriter
from openpyxl.cell.rich_text import CellRichText, TextBlock
from openpyxl.cell.text import InlineFont
from openpyxl.comments import Comment

OUT = Path(__file__).parent / "unggahan"
KEY = list("ABCDA")
HEAD = ["Nama", "B1", "B2", "B3", "B4", "B5"]
ANSWERS = [
    ["Budi, S.Pd", "A", "B", "C", "D", "A"],
    ["José Nuñez", "A", "C", "C", "", "B"],
    ["D’Arc", "B", "B", "", "D", "A"],
    ["Ani", "C", "B", "A", "D", "D"],
    ["Citra", "A", "A", "C", "B", "A"],
    ["Dewi", "D", "B", "C", "D", "C"],
]
SCORES = [[name] + ["" if a == "" else int(a == k) for a, k in zip(row, KEY)] for name, *row in ANSWERS]
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _none(row: list) -> list:
    return [None if cell == "" else cell for cell in row]


def with_openpyxl() -> None:
    wb = openpyxl.Workbook()
    for row in [HEAD] + ANSWERS:
        wb.active.append(_none(row))
    for r in range(2, 8):
        wb.active.cell(r, 2).comment = Comment("dicek ulang", "guru")
    wb.create_sheet("Catatan").append(["lembar kedua"])
    wb.save(OUT / "openpyxl_komentar.xlsx")

    wb = openpyxl.Workbook()
    for row in [HEAD] + ANSWERS:
        wb.active.append(
            [CellRichText(TextBlock(InlineFont(b=True), cell[0]), cell[1:]) if cell else None for cell in row]
        )
    wb.save(OUT / "openpyxl_teks_berformat.xlsx")

    # openpyxl stores a formula without its result: nothing has calculated it yet.
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(HEAD)
    for r, row in enumerate(ANSWERS, 2):
        ws.append([row[0]] + [f'=IF(Jawaban!{c}{r}="","",IF(Jawaban!{c}{r}=Jawaban!{c}$8,1,0))' for c in "BCDEF"])
    other = wb.create_sheet("Jawaban")
    for row in [HEAD] + ANSWERS + [["Kunci"] + KEY]:
        other.append(_none(row))
    wb.save(OUT / "openpyxl_rumus_belum_dihitung.xlsx")


def _xw(name: str, rows: list[list], row0: int = 0, col0: int = 0, **options):
    wb = xlsxwriter.Workbook(OUT / name, options)
    ws = wb.add_worksheet("Data")
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            if cell != "":
                ws.write(row0 + r, col0 + c, cell)
    return wb, ws


def with_xlsxwriter() -> None:
    wb, ws = _xw("xlsxwriter_komentar_gambar_grafik.xlsx", [HEAD] + SCORES)
    ws.write_comment("C3", "cek lagi")
    ws.insert_image("I2", "logo.png", {"image_data": io.BytesIO(PNG)})
    ws.freeze_panes(1, 1)
    ws.autofilter(0, 0, 6, 5)
    chart = wb.add_chart({"type": "column"})
    chart.add_series({"values": ["Data", 1, 1, 6, 1]})
    ws.insert_chart("I8", chart)
    wb.close()

    for name, first in (("xlsxwriter_lembar_grafik.xlsx", False), ("xlsxwriter_lembar_grafik_pertama.xlsx", True)):
        wb = xlsxwriter.Workbook(OUT / name)
        sheets = {}
        for kind in ("grafik", "data") if first else ("data", "grafik"):
            sheets[kind] = wb.add_chartsheet("Grafik") if kind == "grafik" else wb.add_worksheet("Data")
        for r, row in enumerate([HEAD] + SCORES):
            sheets["data"].write_row(r, 0, _none(row))
        chart = wb.add_chart({"type": "column"})
        chart.add_series({"values": ["Data", 1, 1, 6, 1]})
        sheets["grafik"].set_chart(chart)
        wb.close()

    wb, ws = _xw("xlsxwriter_teks_berformat.xlsx", [HEAD])
    bold, red = wb.add_format({"bold": 1}), wb.add_format({"font_color": "red"})
    for r, row in enumerate(ANSWERS, 1):
        ws.write_rich_string(r, 0, bold, row[0][:2], red, row[0][2:])
        for c, cell in enumerate(row[1:], 1):
            ws.write(r, c, cell, red)
    wb.close()

    wb, _ = _xw("xlsxwriter_kolom_b.xlsx", [HEAD] + ANSWERS, row0=2, col0=1)
    wb.close()
    wb, _ = _xw("xlsxwriter_hemat_memori.xlsx", [HEAD] + ANSWERS, constant_memory=True)
    wb.close()

    wb, ws = _xw("xlsxwriter_tabel.xlsx", [])
    ws.add_table(0, 0, 6, 5, {"data": [_none(r) for r in ANSWERS], "columns": [{"header": h} for h in HEAD]})
    wb.close()

    # xlsxwriter stores 0 as the result of every formula until a spreadsheet program calculates it.
    wb, ws = _xw("xlsxwriter_rumus_belum_dihitung.xlsx", [HEAD])
    other = wb.add_worksheet("Jawaban")
    for r, row in enumerate([HEAD] + ANSWERS + [["Kunci"] + KEY]):
        other.write_row(r, 0, _none(row))
    for r, row in enumerate(ANSWERS, 1):
        ws.write(r, 0, row[0])
        for c, col in enumerate("BCDEF", 1):
            ref = f"Jawaban!{col}{r + 1}"
            ws.write_formula(r, c, f'=IF({ref}="","",IF({ref}=Jawaban!{col}$8,1,0))')
    wb.close()


def with_pandas() -> None:
    answers = pd.DataFrame([_none(r) for r in ANSWERS], columns=HEAD)
    scores = pd.DataFrame([_none(r) for r in SCORES], columns=HEAD)
    answers.to_excel(OUT / "pandas_dengan_indeks.xlsx")
    scores.to_excel(OUT / "pandas_tanpa_indeks.xlsx", index=False)
    scores.set_index("Nama").rename_axis(None).to_excel(OUT / "pandas_nama_jadi_indeks.xlsx", engine="xlsxwriter")
    answers.to_csv(OUT / "pandas_dengan_indeks.csv")
    scores.to_csv(OUT / "pandas_pecahan.csv", index=False)
    scores.to_csv(OUT / "pandas_titik_koma_desimal_koma.csv", index=False, sep=";", decimal=",")
    answers.to_csv(OUT / "pandas_windows_1252.csv", index=False, sep=";", encoding="cp1252")
    answers.to_csv(OUT / "pandas_tab.csv", index=False, sep="\t", encoding="utf-8-sig")


def by_hand() -> None:
    """What a survey form exports: the whole question, line breaks and commas included, as the column name."""
    question = "Perhatikan teks berikut:\nIbu membeli apel, jeruk, mangga, pisang, salak, dan jambu.\nApa yang dibeli Ibu?"
    with open(OUT / "formulir_judul_banyak_baris.csv", "w", newline="", encoding="utf-8") as f:
        csv.writer(f).writerows([["Nama", question] + HEAD[2:]] + ANSWERS)


def with_libreoffice() -> None:
    def convert(source: str, target: str, to: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(
                ["soffice", "--headless", "--convert-to", to, "--outdir", tmp, str(OUT / source)],
                check=True, capture_output=True,
            )
            (result,) = Path(tmp).iterdir()
            (OUT / target).write_bytes(result.read_bytes())

    convert("xlsxwriter_komentar_gambar_grafik.xlsx", "libreoffice_komentar_gambar_grafik.xlsx", "xlsx")
    convert("openpyxl_rumus_belum_dihitung.xlsx", "libreoffice_rumus.xlsx", "xlsx")
    convert("xlsxwriter_teks_berformat.xlsx", "libreoffice_teks_berformat.xlsx", "xlsx")
    convert("xlsxwriter_kolom_b.xlsx", "libreoffice_kolom_b.xlsx", "xlsx")
    convert("xlsxwriter_kolom_b.xlsx", "libreoffice_kolom_b.csv", "csv:Text - txt - csv (StarCalc):44,34,76")
    convert("xlsxwriter_hemat_memori.xlsx", "libreoffice_windows_1252.csv", "csv:Text - txt - csv (StarCalc):59,34,1")
    convert("xlsxwriter_hemat_memori.xlsx", "libreoffice_office_open_xml.xlsx", "xlsx:Calc Office Open XML")


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    with_openpyxl()
    with_xlsxwriter()
    with_pandas()
    by_hand()
    with_libreoffice()
