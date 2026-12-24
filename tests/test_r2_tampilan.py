"""Round 2 audit: the numbers on screen and in the downloads must equal the engine's tables.

The tables come from a real engine run on a small synthetic matrix that carries the awkward rows on
purpose: extreme persons, a person without any answer, a deleted person and a deleted item. The browser
scripts run under node with a small fake DOM, so no browser is needed.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import random
import re
import shutil
import subprocess
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient
from raschlab.cli import run_analyze

from app.explore import build_compare_pairs, build_person_histogram, build_wright_payload
from app.export import build_workbook_bytes, build_xlsx
from tests.test_explorer_routes import _create_authenticated_user, _seed_done

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"
KEY = "ABCDABCDABCD"
N_ITEMS = len(KEY)


def _rows(text: str) -> list[list[str]]:
    return list(csv.reader(io.StringIO(text, newline="")))


def _text(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


@pytest.fixture(scope="module")
def engine_run(tmp_path_factory):
    """run(name, **engine options) -> {filename: csv text}, one synthetic matrix for every call."""
    base = tmp_path_factory.mktemp("engine")
    rng = random.Random(3)
    lines = []
    for p in range(30):
        ability = rng.gauss(0, 1.2)
        answers = ""
        for i, right in enumerate(KEY):
            if rng.random() < 0.05:
                answers += " "
            elif rng.random() < 1 / (1 + math.exp((i - 5.5) * 0.4 - ability)):
                answers += right
            else:
                answers += rng.choice([c for c in "ABCD" if c != right])
        if p == 0:
            answers = KEY
        elif p == 1:
            answers = "".join("B" if c != "B" else "C" for c in KEY)
        elif p == 2:
            answers = " " * N_ITEMS
        lines.append(f"P{p + 1:03d} {answers}")
    (base / "d.prn").write_text("\n".join(lines) + "\n")
    (base / "i.lbl").write_text("\n".join(f"tbskd26a{i + 1:02d}" for i in range(N_ITEMS)) + "\n")
    (base / "c.con").write_text(
        f"&INST\nNAME1 = 1\nNAMLEN = 5\nITEM1 = 6\nNI = {N_ITEMS}\nKEY1 = {KEY}\nCODES = ABCD\n"
        "DATA = d.prn\nILABEL = i.lbl\n&END\n"
    )
    (base / "pd.txt").write_text("5\n")
    (base / "id.txt").write_text("3\n")

    def run(name: str, **options) -> dict[str, str]:
        out = base / name
        if not out.is_dir():
            with contextlib.redirect_stdout(io.StringIO()):
                run_analyze(
                    con_path=str(base / "c.con"), data_path=str(base / "d.prn"), out_dir=str(out),
                    out_format="csv", **options,
                )
        return {f.name: f.read_bytes().decode() for f in out.glob("*.csv")}

    run.deletes = {"pdfile_path": str(base / "pd.txt"), "idfile_path": str(base / "id.txt")}
    return run


@pytest.fixture
def full(engine_run):
    return engine_run("full")


@pytest.fixture
def deleted(engine_run):
    return engine_run("deleted", **engine_run.deletes)


# --- tables rendered by the server -------------------------------------------------------------------


def test_option_key_mark_sits_on_the_key_code(client: TestClient, full):
    aid = _seed_done(_create_authenticated_user(client), "opsi.csv", full)
    html = client.get(f"/analyses/{aid}/explore?view=opsi").text

    options = _rows(full["option_table_15.3.csv"])
    code, value = options[1].index("CODE"), options[1].index("VALUE")
    expected = [row[code] for row in options[2:] if row[value] == "1"]
    marked = re.findall(r'<td class="[^"]*opt-key[^"]*">([^<]*)</td>', html)
    assert expected == list(KEY)
    assert marked == expected


def test_misfit_denominator_leaves_out_deleted_items(client: TestClient, deleted):
    aid = _seed_done(_create_authenticated_user(client), "hapus.csv", deleted)
    html = client.get(f"/analyses/{aid}/explore?view=ringkasan").text

    summary = {(r[0], r[1]): r[2] for r in _rows(deleted["summary_table.csv"]) if len(r) == 3}
    assert summary[("ITEM", "COUNT")] == str(N_ITEMS - 1)
    section = _text(html[html.index('id="bermasalah"'):])
    shown = re.search(r"(\d+) dari (\d+) butir melewati ambang", section)
    assert shown and shown.group(2) == summary[("ITEM", "COUNT")]


def test_cleanliness_band_accounts_for_every_row(client: TestClient, deleted):
    aid = _seed_done(_create_authenticated_user(client), "bersih.csv", deleted)
    html = client.get(f"/analyses/{aid}/explore?view=ringkasan").text

    person = _rows(deleted["person_table.csv"])
    lacking = sum(1 for row in person[2:] if row[person[1].index("STATUS")] == "lacking")
    assert lacking == 1
    section = _text(html[html.index('id="kebersihan"'):html.index('id="bermasalah"')])
    assert f"{lacking} baris tanpa jawaban sama sekali" in section


def test_item_label_column_sorts_as_text(client: TestClient, full):
    aid = _seed_done(_create_authenticated_user(client), "label.csv", full)
    html = client.get(f"/analyses/{aid}/explore?view=butir").text
    assert re.search(r'data-sort="(\w+)" aria-label="Sortir kolom ITEM"', html).group(1) == "text"


def test_histogram_bin_width_is_the_engine_width_with_one_decimal(engine_run):
    # MEASURE is rounded to 1 decimal here, so neighbouring bins read 0.2 or 0.3 apart; the width is 0.25.
    tables = engine_run("digits1", digits=1)
    payload = build_wright_payload(_rows(tables["wright_map_measure.csv"]), _rows(tables["item_table_15.1.csv"]))
    assert build_person_histogram(payload)["step"] == "0.25"


def test_map_and_histogram_leave_out_persons_without_a_measure(client: TestClient, deleted):
    # The engine files extreme, deleted and unanswered persons under the 0.0 bin; the page says it shows
    # non-extreme persons only.
    aid = _seed_done(_create_authenticated_user(client), "nol.csv", deleted)
    page = client.get(f"/analyses/{aid}/explore?view=partisipan").text

    person = _rows(deleted["person_table.csv"])[2:]
    measured = {row[0] for row in person if row[3]}
    raw = _rows(deleted["wright_map_measure.csv"])[2:]
    expected = [sum(entry in measured for entry in row[6].split()) for row in raw]
    assert sum(int(row[1]) for row in raw) == len(person) > len(measured) == sum(expected)

    island = json.loads(page.split('id="explorer-data">')[1].split("</script>")[0])
    assert [int(b[1]) for b in island["bins"]] == expected
    hist = json.loads(page.split('id="partisipan-hist-data">')[1].split("</script>")[0])
    assert hist["total"] == len(measured)
    assert [b[1] for b in hist["bins"]] == expected[::-1]


def test_histogram_caption_uses_the_decimal_comma(client: TestClient, full):
    aid = _seed_done(_create_authenticated_user(client), "hist.csv", full)
    html = client.get(f"/analyses/{aid}/explore?view=partisipan").text
    assert "bin selebar 0,25 logit" in html


def test_json_island_cannot_be_swallowed_by_a_comment_label(client: TestClient, full):
    # "<!--<script" puts the HTML parser in a state where the island's own </script> no longer closes it.
    files = dict(full)
    files["item_table_15.1.csv"] = files["item_table_15.1.csv"].replace("tbskd26a01", "<!--<script>")
    aid = _seed_done(_create_authenticated_user(client), "xss.csv", files)
    html = client.get(f"/analyses/{aid}/explore").text
    island = html.split('id="explorer-data">')[1].split("</script>")[0]
    assert "<!--" not in island
    assert json.loads(island)["items"][0][1] == "<!--<script>"


# --- comparison --------------------------------------------------------------------------------------


def test_item_deleted_in_one_run_is_not_compared(full, deleted):
    full_items, deleted_items = _rows(full["item_table_15.1.csv"]), _rows(deleted["item_table_15.1.csv"])
    result = build_compare_pairs(full_items, deleted_items)
    assert 3 not in [pair[0] for pair in result["pairs"]]
    assert (result["matched"], result["unmatched_from"], result["unmatched_to"]) == (N_ITEMS - 1, 1, 0)

    # Same rule when the tables carry no labels and the pairing falls back to ENTRY.
    blank = [[row[:13] + [""] + row[14:] for row in rows] for rows in (full_items, deleted_items)]
    result = build_compare_pairs(*blank)
    assert result["key_used"] == "entry"
    assert (result["matched"], result["unmatched_from"], result["unmatched_to"]) == (N_ITEMS - 1, 1, 0)


def test_shift_equal_to_the_se_is_not_over_the_se(full):
    before, after = _rows(full["item_table_15.1.csv"]), _rows(full["item_table_15.1.csv"])
    before[2][3], after[2][3], after[2][4] = "0.90", "1.10", "0.20"
    result = build_compare_pairs(before, after)
    assert result["pairs"][0][4] == "+0.20"
    assert result["over_se"][0] is False


def test_compare_download_carries_the_se_filter_of_the_screen(client: TestClient, full):
    moved = _rows(full["item_table_15.1.csv"])
    moved[2][3] = "9.00"
    out = io.StringIO()
    csv.writer(out).writerows(moved)
    uid = _create_authenticated_user(client)
    first = _seed_done(uid, "a.csv", full)
    second = _seed_done(uid, "b.csv", {**full, "item_table_15.1.csv": out.getvalue()})

    def rows_in_download(query: str) -> tuple[int, int]:
        html = client.get(f"/analyses/{first}/explore?view=bandingkan&from={first}&to={second}{query}").text
        href = re.search(r'href="([^"]*table=bandingkan[^"]*)"', html).group(1).replace("&amp;", "&")
        sheet = openpyxl.load_workbook(io.BytesIO(client.get(href).content)).active
        return html.count('<tr class="delta-row"'), sheet.max_row - 1

    assert rows_in_download("") == (N_ITEMS, N_ITEMS)
    assert rows_in_download("&over_se=1") == (1, 1)


# --- downloads ---------------------------------------------------------------------------------------


def test_combined_workbook_keeps_formula_like_labels_as_text(full):
    label = '=HYPERLINK("http://contoh.test")'
    tables = {name: _rows(text) for name, text in full.items()}
    tables["item_table_15.1.csv"][2][13] = label
    wb = openpyxl.load_workbook(io.BytesIO(build_workbook_bytes(None, tables)))
    cell = wb["15.1"]["N3"]
    assert (cell.value, cell.data_type) == (label, "s")
    assert wb["15.1"]["D3"].number_format == "0.00"


def test_downloads_survive_a_control_character_in_a_label(full):
    tables = {name: _rows(text) for name, text in full.items()}
    tables["item_table_15.1.csv"][2][13] = "Soal\x011"
    single = build_xlsx("butir", tables["item_table_15.1.csv"], 2)
    assert openpyxl.load_workbook(io.BytesIO(single)).active["N3"].value == "Soal1"
    combined = build_workbook_bytes(None, tables)
    assert openpyxl.load_workbook(io.BytesIO(combined))["15.1"]["N3"].value == "Soal1"


def test_tabulasi_download_types_the_item_number(client: TestClient, full):
    aid = _seed_done(_create_authenticated_user(client), "tab.csv", full)
    resp = client.get(f"/analyses/{aid}/export?table=tabulasi_butir")
    sheet = openpyxl.load_workbook(io.BytesIO(resp.content)).active
    assert [row[2].value for row in sheet.iter_rows(min_row=2)] == list(range(1, N_ITEMS + 1))


# --- browser scripts under node ----------------------------------------------------------------------

FAKE_DOM = r"""
const fs = require('fs');
class El {
  constructor(tag) {
    this.tag = tag; this.attrs = {}; this.children = []; this.listeners = {}; this.own = '';
    this.style = {}; this.dataset = {}; this.isConnected = true; this.up = null;
    this.classList = {
      list: () => (this.attrs.class || '').split(' ').filter(Boolean),
      contains: (c) => this.classList.list().includes(c),
      add: (c) => { if (!this.classList.contains(c)) this.attrs.class = this.classList.list().concat(c).join(' '); },
      remove: (c) => { this.attrs.class = this.classList.list().filter((x) => x !== c).join(' '); },
    };
  }
  get firstChild() { return this.children[0]; }
  get parentElement() { return this.up; }
  get cells() { return this.children; }
  get cellIndex() { return this.up.children.indexOf(this); }
  get textContent() { return this.own + this.children.map((c) => c.textContent).join(''); }
  set textContent(v) { this.own = String(v); this.children = []; }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  removeAttribute(k) { delete this.attrs[k]; }
  addEventListener(k, f) { (this.listeners[k] = this.listeners[k] || []).push(f); }
  appendChild(c) {
    for (const n of (c.tag === '#frag' ? c.children.splice(0) : [c])) {
      if (n.up) n.up.children = n.up.children.filter((x) => x !== n);
      n.up = this; this.children.push(n);
    }
    return c;
  }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); c.up = null; }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  match(s) {
    if (s[0] === '.') return this.classList.contains(s.slice(1));
    const m = s.match(/^(\w*)(?:\[([\w-]+)(?:="([^"]*)")?\])?$/);
    return Boolean(m) && (!m[1] || m[1] === this.tag) &&
      (!m[2] || (m[2] in this.attrs && (m[3] === undefined || this.attrs[m[2]] === m[3])));
  }
  querySelectorAll(s) { return this.all().filter((e) => e.match(s)); }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
  closest(s) { return this.match(s) ? this : (this.up ? this.up.closest(s) : null); }
  focus() {}
}
const byId = {};
global.byId = byId;
const root = new El('html');
global.document = Object.assign(new El('#doc'), {
  documentElement: root, body: root, readyState: 'loading', cookie: '',
  createElement: (t) => new El(t), createElementNS: (_, t) => new El(t),
  createDocumentFragment: () => new El('#frag'), getElementById: (id) => byId[id] || null,
});
global.getComputedStyle = () => ({ getPropertyValue: () => '' });
global.window = { addEventListener() {}, history: { replaceState() {} }, location: {} };
global.load = (name) => (0, eval)(fs.readFileSync(process.env.STATIC + '/' + name, 'utf8'));
global.fire = (el, kind, target) => (el.listeners[kind] || []).forEach((f) => f({ target, preventDefault() {} }));
// One header button plus one body cell per value, the shape both sorters read.
global.sortTable = (tableAttr, kind, values) => {
  const table = new El('table'); table.setAttribute(tableAttr, '1');
  const head = new El('tr'), th = new El('th'), btn = new El('button'), body = new El('tbody');
  th.setAttribute('aria-sort', 'none'); th.dataset.sort = kind;
  btn.setAttribute('class', 'th-sort'); btn.setAttribute('data-sort', kind);
  th.appendChild(btn); head.appendChild(th); table.appendChild(head); table.appendChild(body);
  values.forEach((v, i) => {
    const tr = new El('tr'), td = new El('td');
    tr.setAttribute('data-order', i); td.textContent = v; tr.appendChild(td); body.appendChild(tr);
  });
  return { table, btn, read: () => body.children.map((tr) => tr.textContent) };
};
global.El = El;
"""


def _node(script: str):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    done = subprocess.run(
        [node, "-e", FAKE_DOM + script], capture_output=True, text=True, timeout=60, env={"STATIC": str(STATIC)}
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_js_blank_cells_sort_last_in_both_directions():
    got = _node("""
      load('explorer.js');
      const t = sortTable('data-explorer-table', 'number', ['0,40', '', '-1,20', '1.234,00']);
      const out = [];
      for (let i = 0; i < 3; i++) { fire(document, 'click', t.btn); out.push(t.read()); }
      console.log(JSON.stringify(out));
    """)
    assert got == [
        ["-1,20", "0,40", "1.234,00", ""],
        ["1.234,00", "0,40", "-1,20", ""],
        ["0,40", "", "-1,20", "1.234,00"],
    ]


def test_js_missing_data_percent_sort_reads_the_decimal_comma():
    got = _node("""
      const t = sortTable('data-sortable', 'number', ['2,9%', '10,1%', '2,1%']);
      document.appendChild(t.table);
      load('app.js');
      initSortableTables();
      fire(t.table, 'click', t.btn);
      console.log(JSON.stringify(t.read()));
    """)
    assert got == ["2,1%", "2,9%", "10,1%"]


def test_js_wright_map_draws_every_item_of_a_long_test():
    got = _node("""
      load('explorer-charts.js');
      const n = 370, bins = [], items = [];
      for (let b = 0; b < 20; b++) bins.push([String(-2.5 + b * 0.25), '1', '0', '']);
      for (let e = 1; e <= n; e++) {
        const bin = bins[e % 20];
        bin[3] = (bin[3] + ' ' + e).trim(); bin[2] = String(Number(bin[2]) + 1);
        items.push([e, 'B' + e, bin[0], '0.2', '1.0', '0', '1.0', '0', '0.4', '70']);
      }
      const svg = window.RaschExplorerCharts.drawWright(new El('div'), { bins, items });
      const height = Number(svg.getAttribute('viewBox').split(' ')[3]);
      const ticks = svg.querySelectorAll('.wright-item-tick');
      const lowest = Math.max(...ticks.map((t) => Number(t.querySelector('text').getAttribute('y'))));
      console.log(JSON.stringify([ticks.length, lowest < height]));
    """)
    assert got == [370, True]


def test_js_person_histogram_prints_the_decimal_comma():
    got = _node("""
      load('explorer.js'); load('explorer-charts.js');
      const svg = window.RaschExplorerCharts.drawPersonHistogram(
        new El('div'), { bins: [['-1.25', 1200], ['-1.00', 3]], step: '0.25' });
      const texts = svg.all().filter((e) => ['text', 'title'].includes(e.tag)).map((e) => e.textContent);
      console.log(JSON.stringify(texts.concat(svg.getAttribute('aria-label'))));
    """)
    assert "-1,25" in got
    assert "-1,25 logit: 1.200 partisipan" in got
    assert not [text for text in got if re.search(r"\d\.\d\d(?!\d)", text)]


def test_js_compare_tab_request_keeps_the_se_filter_of_the_url():
    got = _node("""
      const urls = [];
      global.fetch = (u) => { urls.push(u); return new Promise(() => {}); };
      window.location = { href: 'https://x.test/analyses/1/explore?view=butir&from=1&to=2&over_se=1',
        search: '?view=butir&from=1&to=2&over_se=1', pathname: '/analyses/1/explore' };
      for (const id of ['tablist', 'panel-bandingkan', 'tab-bandingkan']) { byId[id] = new El('a'); byId[id].id = id; }
      byId['tab-bandingkan'].setAttribute('role', 'tab');
      load('explorer.js');
      window.RaschExplorer.boot();
      fire(byId.tablist, 'click', byId['tab-bandingkan']);
      console.log(JSON.stringify(urls));
    """)
    assert len(got) == 1
    assert "over_se=1" in got[0]


# --- second reader ------------------------------------------------------------


def _csv(rows: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue()


def test_control_character_does_not_hide_a_formula_in_the_workbook(client, full):
    rows = _rows(full["item_table_15.1.csv"])
    rows[2][13] = '\x01=HYPERLINK("http://contoh.test","klik")'
    aid = _seed_done(_create_authenticated_user(client), "f.csv", {**full, "item_table_15.1.csv": _csv(rows)})
    body = client.get(f"/analyses/{aid}/export?table=semua").content
    cell = openpyxl.load_workbook(io.BytesIO(body))["15.1"]["N3"]
    assert (cell.value[:10], cell.data_type) == ("=HYPERLINK", "s")


def test_label_with_a_noncharacter_still_makes_a_readable_workbook(full):
    rows = _rows(full["item_table_15.1.csv"])
    rows[2][13] = "Soal\uffff1"
    assert openpyxl.load_workbook(io.BytesIO(build_xlsx("butir", rows, 2))).active["N3"].value == "Soal1"


def test_histogram_of_an_older_run_leaves_out_persons_missing_from_the_table(client, full):
    """Older engines wrote no STATUS column and no row at all for an extreme person."""
    person = _rows(full["person_table.csv"])
    old = [row[:-1] for row in person[:2]] + [row[:-1] for row in person[2:] if row[3]]
    aid = _seed_done(_create_authenticated_user(client), "lama.csv", {**full, "person_table.csv": _csv(old)})
    page = client.get(f"/analyses/{aid}/explore?view=partisipan").text
    hist = json.loads(page.split('id="partisipan-hist-data">')[1].split("</script>")[0])
    assert len(old) < len(person)
    assert hist["total"] == len(old) - 2


AXIS_JS = """
  load('explorer.js'); load('explorer-charts.js');
  const bins = [];
  for (let k = LO; k <= HI; k++) bins.push([(k * 0.25).toFixed(2), 3]);
  const svg = window.RaschExplorerCharts.drawPersonHistogram(new El('div'), { bins, step: '0.25' });
  console.log(JSON.stringify(svg.all()
    .filter((e) => e.tag === 'text' && e.getAttribute('text-anchor') === 'middle')
    .map((e) => [e.textContent, Number(e.getAttribute('x'))])));
"""


@pytest.mark.parametrize("lo, hi", [(-12, 17), (-17, 12), (-17, 17), (-3, 3), (-20, 20)])
def test_histogram_axis_labels_do_not_touch(lo, hi):
    labels = _node(AXIS_JS.replace("LO", str(lo)).replace("HI", str(hi)))
    for (left, x1), (right, x2) in zip(labels, labels[1:]):
        assert x2 - x1 > (len(left) + len(right)) / 2 * 12 * 0.6, (left, right)  # 12px mono, 0.6em a character
    assert [labels[0][0], labels[-1][0]] == [f"{v * 0.25:.2f}".replace(".", ",") for v in (lo, hi)]


@pytest.mark.parametrize("password", ["tautan-panjang-1", "pendek"], ids=["link made", "password refused"])
def test_tabs_and_reload_work_after_the_share_button(client: TestClient, full, password):
    """That page stays at /analyses/N/share, and every tab, page link and reload asks for that address."""
    analysis_id = _seed_done(_create_authenticated_user(client), "bagikan.csv", full)
    page = client.post(f"/analyses/{analysis_id}/share", data={"password": password})
    assert 'href="?view=butir' in page.text  # relative to the address in the bar

    query = "fragment=butir&view=butir&q_item=B0"
    tab = client.get(f"/analyses/{analysis_id}/share?{query}")
    assert tab.status_code == 200
    assert tab.text == client.get(f"/analyses/{analysis_id}/explore?{query}").text
    assert client.get(f"/analyses/{analysis_id}/share").status_code == 200
    assert client.get(f"/analyses/{analysis_id + 1}/share", follow_redirects=False).status_code == 404
    client.cookies.clear()
    assert client.get(f"/analyses/{analysis_id}/share", follow_redirects=False).status_code == 404
