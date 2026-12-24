"""Two-page PDF summary of one finished analysis, in everyday Indonesian.

Every number comes from the stored result tables; nothing is estimated again here. app/summary_pdf.typ
holds the layout and the fixed sentences.
"""
from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from pathlib import Path, PurePath
from typing import Any

import typst
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis import MISFIT_THRESHOLD_DEFAULT, load_tables
from app.auth import _current_user, _gate_closed, templates
from app.db import get_session
from app.explore import ANALYSIS_NOT_FOUND_MSG, DATASET_NOT_FOUND_MSG, PAGE_NOT_FOUND_MSG
from app.models import WITHOUT_BLOBS, Analysis, Dataset
from app.ratelimit import check_limit, client_ip

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parent
LAYOUT = APP_DIR / "summary_pdf.typ"
FONTS = APP_DIR / "fonts"

MIN_PERSONS = 30
RARE_SHARE = 0.05  # a distractor chosen by fewer than 5% of the answers counts as hardly chosen
MAX_TABLE, MAX_PANELS, MAX_LISTED, MAX_PANEL_OPTIONS = 6, 3, 14, 8
MAX_NAME, MAX_TITLE = 20, 70
MAX_MAP_ROWS = 46
BIN_WIDTH = 0.25  # the engine's Wright map bins
RATE_LIMIT, RATE_WINDOW_S = 30, 3600

INCOMPLETE_MSG = "Tabel hasil analisis ini tidak lengkap. Jalankan ulang analisisnya, lalu unduh lagi."
RATE_MSG = "Batas unduhan ringkasan tercapai (30 per jam). Coba lagi nanti."


class SummaryError(Exception):
    """The summary would mislead for this analysis; the message says why, in Indonesian."""


def _num(x: float, digits: int = 2) -> str:
    s = f"{x:.{digits}f}"
    if float(s) == 0:
        s = s.lstrip("-")
    return s.replace(".", ",").replace("-", "\u2212")


def _pct(a: float, b: float) -> str:
    return f"{math.floor(100 * a / b + 0.5)}%"


def _join(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " dan " + names[-1]


def _capped(parts: list[str], noun: str = "") -> str:
    rest = len(parts) - MAX_LISTED
    return ", ".join(parts[:MAX_LISTED]) + (f", dan {rest} {noun}lainnya" if rest > 0 else "")


def _clip(text: str, limit: int) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _display_names(numbers: list[int], labels: list[str]) -> list[str]:
    """Short, unique item names: the layout breaks on long ones and a reader cannot tell twins apart."""
    names = [_clip(label, MAX_NAME) or f"Butir {no}" for no, label in zip(numbers, labels)]
    return [
        _clip(f"{no}. {name}", MAX_NAME) if names.count(name) > 1 else name
        for no, name in zip(numbers, names)
    ]


def is_keyed(dataset: Dataset) -> bool:
    """True when the answers were scored against a key, so the option letters are the real ones.

    Without a key the matrix is stored re-lettered (A correct, B-E incorrect) and those letters mean
    nothing to the reader.
    """
    if dataset.kind == "winsteps":
        return True
    mapping = json.loads(dataset.mapping_json or "{}")
    control = json.loads(dataset.summary_json or "{}").get("control") or {}
    return bool(str(mapping.get("key") or "").strip() or str(control.get("KEY1") or "").strip())


def _read_tables(tables: dict[str, list[list[str]]], keyed: bool) -> dict[str, Any]:
    """Typed rows out of the stored CSV tables, for every engine version that has been deployed."""
    items = []
    for r in tables["item_table_15.1.csv"][2:]:
        if not r[3].strip():
            continue  # deleted item: its statistics are blank
        items.append(
            dict(no=int(r[0]), score=int(r[1]), n=int(r[2]), measure=float(r[3]), se=float(r[4]),
                 infit=float(r[5]), outfit=float(r[7]), corr=float(r[9]), expected=float(r[10]), label=r[13])
        )
    for item, name in zip(items, _display_names([i["no"] for i in items], [i["label"] for i in items])):
        item["name"] = name

    options: dict[int, list[dict]] = {}
    for r in tables.get("option_table_15.3.csv", [])[2:]:
        if not r[1].startswith("MISSING"):
            options.setdefault(int(r[0]), []).append(
                dict(code=r[1], key=r[2] == "1", n=int(r[3]), corr=float(r[10]))
            )
    codes = {o["code"] for rows in options.values() for o in rows}
    keyed = keyed and bool(codes) and not codes <= {"0", "1"}

    stats = {(r[0], r[1]): r[2] for r in tables["summary_table.csv"][1:] if len(r) > 2 and r[0]}
    header, rows = tables["person_table.csv"][1], tables["person_table.csv"][2:]
    status_at = header.index("STATUS") if "STATUS" in header else None
    persons = [(int(r[0]), r[3], "kept" if status_at is None else r[status_at]) for r in rows]
    status = {
        s: sum(p[2] == s for p in persons)
        for s in ("kept", "extreme_max", "extreme_min", "lacking", "deleted")
    }
    if status_at is None:
        # The first engine left everyone without a measure out of the table; only the counts remain.
        for s in ("extreme_max", "extreme_min", "lacking", "deleted"):
            status[s] = int(float(stats[("COUNTS", s.upper())]))
    measures = {no: float(m) for no, m, s in persons if s == "kept" and m.strip()}

    bins = []
    for r in tables["wright_map_measure.csv"][2:]:
        # The engine's own count includes persons without a measure.
        bins.append(
            dict(at=round(float(r[0]) / BIN_WIDTH), n=sum(int(x) in measures for x in r[6].split()),
                 items=[int(x) for x in r[7].split()])
        )
    if not items or not any(b["items"] for b in bins):
        raise ValueError("no measured item in the stored tables")
    # With one decimal a person and an item often tie, so counting who lies beyond an item goes wrong.
    fine = any(len(p[1].partition(".")[2]) >= 2 for p in persons)
    return dict(fine=fine, items=items, options=options, keyed=keyed, stats=stats, status=status, measures=measures,
                bins=bins, n_deleted_items=len(tables["item_table_15.1.csv"][2:]) - len(items))


def _split_options(options: dict[int, list[dict]], n_items: int) -> tuple[dict[int, list[dict]], list[str], int]:
    """Separate real options from stray marks: per item options, test-wide options, number of stray answers.

    The stored tables name every character found in the data, so one typing mistake must not become a
    distractor. A character is an option when it is a key, or at least RARE_SHARE of one item's answers
    chose it. It belongs to the whole test (and so can be reported as never chosen) only when it was
    chosen on at least half of the items; five-option items may sit among four-option ones.
    """
    keys = {o["code"] for rows in options.values() for o in rows if o["key"]}
    real, seen = set(keys), Counter()
    for rows in options.values():
        answered = sum(o["n"] for o in rows)
        for o in rows:
            seen[o["code"]] += 1
            if o["n"] >= RARE_SHARE * answered:
                real.add(o["code"])
    # "a" beside a key "A" is the same answer typed differently; the engine scored it as wrong.
    real = {c for c in real if c in keys or (c.isalnum() and c.swapcase() not in keys)}
    stray = sum(o["n"] for rows in options.values() for o in rows if o["code"] not in real)
    kept = {no: [o for o in rows if o["code"] in real] for no, rows in options.items()}
    return kept, sorted(c for c in real if 2 * seen[c] >= n_items), stray


def _flag(items: list[dict], options: dict[int, list[dict]], threshold: float, keyed: bool) -> list[dict]:
    """Mark the items to review and return them, highest infit first."""
    for b in items:
        noise = 2 / math.sqrt(b["n"])  # a correlation below this can be chance
        b["options"] = options.get(b["no"], []) if keyed else []
        b["key"] = key = next((o for o in b["options"] if o["key"]), None)
        others = [o for o in b["options"] if not o["key"]]
        rivals = [o for o in others if key and o["n"] >= RARE_SHARE * b["n"]
                  and o["corr"] >= key["corr"] and o["corr"] > noise]
        b["rival"] = max(rivals, key=lambda o: o["corr"], default=None)
        top = max(others, key=lambda o: o["n"], default=None)
        b["crowded"] = top if top and key and top["n"] > key["n"] else None
        b["reversed"] = b["corr"] < -noise
        b["review"] = b["infit"] >= threshold or b["rival"] is not None or b["reversed"]
    return sorted((b for b in items if b["review"]), key=lambda b: -b["infit"])


def _reason(b: dict) -> tuple[str, str]:
    """What is visible in the numbers of one flagged item, and what its author should check."""
    if b["rival"]:
        o, k = b["rival"], b["key"]
        return (f"Peserta kuat tertarik ke pengecoh {o['code']}, tidak kalah dari kunci {k['code']}. "
                f"Opsi {o['code']} dipilih {_pct(o['n'], b['n'])} peserta.",
                f"Cek kuncinya, lalu cek apakah opsi {o['code']} juga bisa dianggap benar.")
    if b["reversed"]:
        return ("Peserta kuat justru lebih sering salah daripada peserta lemah.",
                "Cek kunci atau penskorannya dulu. Kalau sudah benar, baca ulang kalimat soalnya.")
    if b["anchored"] and b["corr"] >= b["expected"] / 2:
        return ("Pola jawabannya tidak cocok dengan kesulitan yang dikunci jangkar.",
                "Cek nilai jangkarnya dulu. Kalau sudah benar, baca ulang kalimat soalnya.")
    if b["corr"] < b["expected"] / 2:
        text = "Peserta kuat hampir sama seringnya salah dengan peserta lemah."
    elif b["infit"] > 1:
        text = "Pola jawabannya lebih tidak teratur daripada perkiraan."
    else:
        text = "Pola jawabannya sesuai perkiraan. Butir ini masuk karena batas infit yang dipilih rendah."
    if b["crowded"]:
        o = b["crowded"]
        return (f"{text} Opsi {o['code']} dipilih {_pct(o['n'], b['n'])} peserta, lebih banyak daripada kuncinya.",
                f"Baca ulang kalimat soal dan opsi {o['code']}. Cek juga apakah materinya sudah diajarkan.")
    return text, "Baca ulang kalimat soal. Cek juga apakah materinya sudah diajarkan."


def _refuse_if_unusable(t: dict[str, Any]) -> None:
    if len(t["measures"]) < MIN_PERSONS:
        raise SummaryError(
            f"Peserta yang bisa diukur hanya {len(t['measures'])} orang. "
            f"Ringkasan baru bisa dibuat kalau ada paling sedikit {MIN_PERSONS}."
        )
    # An item that every measured person got right (or wrong) has no finite difficulty. The engine still
    # writes one, tens of logits away with an infit of 0,00, and it drags every other number along.
    broken = [b["name"] for b in t["items"] if b["infit"] < 0.005 or b["n"] == 0]
    if broken:
        raise SummaryError(
            f"Butir {_capped(broken)} dijawab benar oleh semua peserta, dijawab salah oleh semua, atau tidak "
            "dijawab siapa pun. Butir seperti itu membuat angka butir lain ikut salah. Masukkan butirnya ke "
            "daftar hapus di pengaturan analisis, jalankan ulang, lalu unduh ringkasannya."
        )


def _distractors(items: list[dict], review: list[dict], codes: list[str]) -> dict[str, Any]:
    panels = []
    for b in review[:MAX_PANELS]:
        chosen = {o["code"]: o for o in b["options"]}
        shown = sorted({*codes, *chosen})
        if len(shown) > MAX_PANEL_OPTIONS:
            top = sorted(b["options"], key=lambda o: (not o["key"], -o["n"]))[:MAX_PANEL_OPTIONS]
            shown = sorted(o["code"] for o in top)
        panels.append(dict(name=b["name"], options=[
            dict(code=c, key=o["key"], share=o["n"] / b["n"], pct=_pct(o["n"], b["n"]), corr=_num(o["corr"]))
            if (o := chosen.get(c)) else dict(code=c, key=False, share=0, pct="0%", corr="tidak dipilih")
            for c in shown
        ]))
    rare, total, n_distractors = [], 0, 0
    for b in items:
        count = {o["code"]: o["n"] for o in b["options"]}
        others = [c for c in sorted({*codes, *count}) if not (b["key"] and c == b["key"]["code"])]
        few = [c for c in others if count.get(c, 0) < RARE_SHARE * b["n"]]
        total += len(few)
        n_distractors += len(others)
        if few:
            rare.append((b, few))
    if not rare:
        return dict(panels=panels, rare="Semua pengecoh dipilih oleh paling sedikit 5% peserta.")
    listed = _capped([f"{b['name']} ({', '.join(few)})" for b, few in rare], "butir ")
    text = f"{total} dari {n_distractors} pengecoh dipilih kurang dari 5% peserta: {listed}."
    lowest = min(b["score"] / b["n"] for b, _ in rare)
    if lowest >= 0.6:
        text += (f" Semuanya di butir yang dijawab benar oleh {math.floor(lowest * 100)}% peserta atau lebih, "
                 "jadi wajar kalau pengecohnya sepi. Ganti hanya kalau butirnya memang akan direvisi.")
    else:
        text += " Di butir mudah hal ini wajar. Di butir yang sulit, pengecoh itu sebaiknya diganti."
    return dict(panels=panels, rare=text)


def _wright_rows(bins: list[dict], items: list[dict]) -> tuple[list[dict], float]:
    """Map rows from top to bottom, and the logits one row covers (wider when the map is long)."""
    filled = [i for i, r in enumerate(bins) if r["n"] or r["items"]]
    bins = bins[filled[0]: filled[-1] + 1]
    step = math.ceil(len(bins) / (MAX_MAP_ROWS - 1)) if len(bins) > MAX_MAP_ROWS else 1
    merged: dict[int, dict] = {}
    for r in bins:
        row = merged.setdefault(math.floor(r["at"] / step + 0.5), dict(n=0, items=[]))
        row["n"] += r["n"]
        row["items"] += r["items"]
    by_no = {b["no"]: b for b in items}
    widest = max(row["n"] for row in merged.values())
    out = []
    for at, row in merged.items():
        here = [by_no[no] for no in row["items"]]
        limit = 38
        if len(" ".join(b["name"] for b in here)) > limit:
            limit = 29  # leaves room for "+N lagi"
            here.sort(key=lambda b: not b["review"])  # the flagged ones must not be the ones cut off
        shown, used = [], 0
        for b in here:
            if used + len(b["name"]) > limit:
                break
            shown.append(dict(name=b["name"], review=b["review"]))
            used += len(b["name"]) + 1
        out.append(dict(at=_num(at * step * BIN_WIDTH), n=row["n"], share=row["n"] / widest, items=shown,
                        more=len(here) - len(shown)))
    return out, step * BIN_WIDTH


def build_summary(tables: dict[str, list[list[str]]], *, title: str, threshold: float, keyed: bool,
                  anchored: frozenset[int] = frozenset()) -> dict[str, Any]:
    """Everything the layout prints, as ready-made strings. Raises SummaryError when it would mislead."""
    try:
        t = _read_tables(tables, keyed)
    except (KeyError, IndexError, ValueError) as exc:
        logger.warning("summary: stored tables unreadable", exc_info=True)
        raise SummaryError(INCOMPLETE_MSG) from exc
    _refuse_if_unusable(t)
    try:
        return _compose(t, title, threshold, anchored)
    except KeyError as exc:
        logger.warning("summary: stored statistic missing", exc_info=True)
        raise SummaryError(INCOMPLETE_MSG) from exc


def _compose(t: dict[str, Any], title: str, threshold: float, anchored: frozenset[int]) -> dict[str, Any]:
    items, status, measures, keyed = t["items"], t["status"], t["measures"], t["keyed"]
    options, codes, stray = _split_options(t["options"], len(items)) if keyed else ({}, [], 0)
    review = _flag(items, options, threshold, keyed)
    for b in items:
        b["anchored"] = b["no"] in anchored
    anchors_used = sum(b["anchored"] for b in items)

    def stat(section: str, name: str) -> float:
        return float(t["stats"][(section, name)] or 0)

    n_items = len(items)
    n_persons = sum(n for s, n in status.items() if s != "deleted")
    rel, sep = stat("PERSON REAL", "RELIABILITY"), stat("PERSON REAL", "SEPARATION")
    levels = max(1, int((4 * sep + 1) / 3))
    spread = (f"cukup untuk membedakan kira-kira {levels} tingkat kemampuan" if levels > 1
              else "belum cukup untuk membedakan tingkat kemampuan peserta")
    if levels > 1 and rel < 0.7:
        spread += ", tapi masih terlalu kasar untuk keputusan perorangan"

    if review:
        first = [b["name"] for b in review[:MAX_TABLE]]
        rest = len(review) - len(first)
        who = ", ".join(first) + f", dan {rest} lainnya" if rest else _join(first)
        lead = f"Dari {n_items} butir, {len(review)} perlu ditinjau sebelum dipakai lagi: {who}."
    else:
        lead = f"Dari {n_items} butir, tidak ada yang melewati batas tinjau."
    lead += f" Reliabilitas pesertanya {_num(rel)}, {spread}."

    pattern = "pola jawabannya tidak teratur" if threshold > 1 else "infit-nya melewati batas yang dipilih"
    rule = f"Butir masuk daftar ini kalau {pattern} (infit {_num(threshold)} ke atas)"
    rule += (", kalau peserta kuat justru lebih sering salah, atau kalau peserta kuat tertarik ke pengecoh, "
             "tidak kalah dari kuncinya." if keyed else ", atau kalau peserta kuat justru lebih sering salah.")
    if review and review[0]["infit"] >= threshold and review[0]["infit"] > 1:
        rule += f" Infit 1,00 berarti sesuai perkiraan. Infit {review[0]['name']} {_num(review[0]['infit'])}: "
        rule += ("terlalu banyak peserta kuat yang salah dan peserta lemah yang benar."
                 if review[0]["corr"] < review[0]["expected"] else "jawabannya lebih tidak teratur daripada perkiraan.")
    if len(measures) < 200:
        rule += (f" Karena yang terukur cuma {len(measures)} peserta, bisa ada butir yang masuk daftar "
                 "hanya karena kebetulan.")

    notes = []
    calm = [b for b in items if not b["review"]]
    odd = sorted((b for b in calm if b["outfit"] >= max(threshold, 1.0)), key=lambda b: -b["outfit"])
    if odd:
        notes.append(["Tidak perlu diubah dulu",
                      _capped([f"{b['name']} (outfit {_num(b['outfit'])})" for b in odd])
                      + ". Outfit peka pada sedikit jawaban yang sangat tidak terduga, misalnya peserta kuat salah "
                        "di butir mudah. Pola jawaban lainnya wajar."])
    for head, test, tail in (
        ("Sangat mudah", lambda p: p >= 0.9, "90% peserta atau lebih menjawab benar"),
        ("Sangat sulit", lambda p: p <= 0.1, "10% peserta atau kurang menjawab benar"),
    ):
        hit = [b["name"] for b in calm if test(b["score"] / b["n"])]
        if hit:
            notes.append([head, f"{_capped(hit)}. {tail}, jadi butirnya kurang membantu membedakan peserta."])

    rows, row_width = _wright_rows(t["bins"], items)
    mean, item_mean = stat("PERSON MEASURE", "MEAN"), stat("ITEM MEASURE", "MEAN")
    gap = mean - item_mean
    chance = round(100 / (1 + math.exp(-gap)))
    full, zero = status["extreme_max"], status["extreme_min"]
    if max(full, zero) > 0.05 * n_persons:
        fits = (f"Tes ini terlalu {'mudah' if full >= zero else 'sulit'} untuk sebagian peserta: "
                f"{_pct(max(full, zero), n_persons)} {'benar' if full >= zero else 'salah'} di semua butir "
                "yang dijawab.")
    elif abs(gap) < 0.5:
        fits = "Tingkat kesulitan tes ini pas untuk kelompok ini."
    else:
        fits = (f"Tes ini {'cukup jauh ' if abs(gap) >= 1 else ''}lebih {'mudah' if gap > 0 else 'sulit'} "
                "daripada kemampuan rata-rata kelompok ini.")
    usual = calm or items
    hardest, easiest = max(usual, key=lambda b: b["measure"]), min(usual, key=lambda b: b["measure"])
    above = sum(m > hardest["measure"] for m in measures.values())
    below = sum(m < easiest["measure"] for m in measures.values())
    reading = [
        f"{fits} Rata-rata kemampuan peserta{' yang terukur' if full + zero else ''} {_num(mean)} logit, "
        f"rata-rata kesulitan butir {_num(item_mean) if _num(item_mean) != '0,00' else '0'}. Artinya peserta "
        f"rata-rata punya peluang {chance}% menjawab benar butir berkesulitan rata-rata.",
        f"{'Di luar butir yang perlu ditinjau, butir' if review and calm else 'Butir'} tersulit adalah "
        f"{hardest['name']} ({_num(hardest['measure'])}) dan yang termudah {easiest['name']} "
        f"({_num(easiest['measure'])}). " + (
            f"Ada {above} peserta di atas yang tersulit dan {below} peserta di bawah yang termudah. Kemampuan mereka "
            "terukur kurang teliti." if t["fine"] else "Kemampuan peserta di luar rentang itu terukur kurang teliti."),
    ]
    if t["fine"] and above > 0.05 * len(measures):
        reading.append("Kalau tes ini dipakai untuk memilih peserta terbaik, tambahkan butir yang lebih sulit.")
    if t["fine"] and below > 0.05 * len(measures):
        reading.append("Kalau tes ini dipakai untuk menemukan peserta yang tertinggal, tambahkan butir yang "
                       "lebih mudah.")
    outside = [f"{status[s]} peserta {text}" for s, text in (
        ("extreme_max", "benar di semua butir yang dijawab"), ("extreme_min", "tidak punya jawaban benar"),
        ("lacking", "tidak menjawab apa pun")) if status[s]]
    if outside:
        reading.append(f"Tidak digambar: {_join(outside)}. Kemampuannya tidak bisa dihitung pasti.")

    se, item_rel = stat("PERSON MODEL S.E.", "MEAN"), stat("ITEM REAL", "RELIABILITY")
    reliability = [
        f"Reliabilitas peserta {_num(rel)}: {spread}. Nilainya antara 0 dan 1, makin tinggi makin andal. "
        "Laporan ini tidak mengelompokkan pesertanya.",
        # 1.96 x sqrt(2) x S.E. in logits, divided by S.E. squared to turn it into right answers.
        f"Skor satu orang punya kesalahan ukur, rata-rata {_num(se)} logit. Dua peserta baru cukup yakin disebut "
        f"berbeda kemampuan kalau selisihnya sekitar {round(1.96 * math.sqrt(2) / se)} jawaban benar atau lebih.",
        f"Reliabilitas butir {_num(item_rel)}. " + (
            "Butir mudah dan butir sulit terpisah jelas, tapi butir yang berdekatan bisa bertukar urutan."
            if item_rel >= 0.9 else
            "Urutan butir dari mudah ke sulit masih bisa berubah kalau pesertanya ditambah."),
    ]

    cells = n_items * n_persons
    empty = cells - sum(b["n"] for b in items)
    limits = [f"Sel kosong: {empty} dari {cells} jawaban. Sel kosong tidak ikut dihitung, bukan dianggap salah."]
    if empty:
        limits[0] += (" Jawaban yang ditandai Data Hilang terhitung sebagai sel kosong. Persentase per butir dihitung dari "
                      "peserta yang menjawab butir itu.")
    if empty >= 0.05 * cells:
        limits[0] += (" Karena jumlahnya cukup banyak, pastikan artinya memang begitu. Kalau kosong berarti tidak "
                      "bisa menjawab, isi dulu sebagai salah.")
    if stray and codes:
        limits.append(f"Jawaban di luar opsi {codes[0]} sampai {codes[-1]}: {stray} sel, dihitung salah.")
    if anchors_used:
        limits.append(f"Kesulitan {anchors_used} butir dikunci dari jangkar, tidak dihitung dari data ini. Jangkar yang "
                      "tidak cocok bisa menaikkan infit, juga di butir lain.")
    removed = [f"{n} {what}" for n, what in ((t["n_deleted_items"], "butir"), (status["deleted"], "peserta")) if n]
    if removed:
        limits.append(f"Dikeluarkan lewat daftar hapus sebelum dihitung: {_join(removed)}.")

    if anchors_used:
        zero_point = f"skala dikunci pada {anchors_used} butir jangkar"
    elif _num(item_mean) != "0,00":
        zero_point = f"rata-rata kesulitan butir {_num(item_mean)}"
    else:
        zero_point = "rata-rata kesulitan butir ditetapkan 0"
    source = {1.2: "mengikuti kisaran 0,8 sampai 1,2 untuk ujian pilihan ganda yang hasilnya penting bagi peserta",
              1.3: "mengikuti kisaran 0,7 sampai 1,3 untuk ujian pilihan ganda biasa"}.get(
        threshold, "dipilih untuk laporan ini. Kisaran umum untuk pilihan ganda dibahas di sumber ini")
    return dict(
        title=title,
        size=f"{n_items} butir, {n_persons} peserta",
        lead=lead,
        rule=rule,
        table=[dict(name=b["name"], right=_pct(b["score"], b["n"]), infit=_num(b["infit"]), corr=_num(b["corr"]),
                    expected=_num(b["expected"]), seen=_reason(b)[0], check=_reason(b)[1])
               for b in review[:MAX_TABLE]],
        notes=notes,
        distractors=_distractors(items, review, codes) if keyed else None,
        map=rows,
        map_step=_num(row_width),
        reading=reading,
        reliability=reliability,
        limits=limits,
        method=f"Model Rasch untuk jawaban benar atau salah, metode hitung JMLE, {zero_point}.",
        threshold=f"Batas infit {_num(threshold)} {source}",
    )


def render_pdf(summary: dict[str, Any]) -> bytes:
    """Render, with smaller text and then without the page break before the map if it needs a third page."""
    content = json.dumps(summary, ensure_ascii=False)
    for fit in ("normal", "compact", "flow"):
        pdf = typst.compile(
            str(LAYOUT), root=str(APP_DIR), font_paths=[str(FONTS)], ignore_system_fonts=True,
            sys_inputs={"summary": content, "fit": fit},
        )
        pages = re.search(rb"/Type/Pages/Count (\d+)", pdf)
        if pages and int(pages.group(1)) <= 2:
            break
    return pdf


def summary_filename(dataset_filename: str, analysis_id: int) -> str:
    """Plain ASCII and without the product name: the file is meant to be attached to someone's own report."""
    slug = re.sub(r"[^a-z0-9]+", "-", PurePath(dataset_filename).stem.lower()).strip("-")[:60].strip("-")
    return f"{slug or 'analisis'}-ringkasan-{analysis_id}.pdf"


router = APIRouter()


@router.get("/analyses/{id}/ringkasan.pdf")
def download_summary(id: int, request: Request, db: Session = Depends(get_session)) -> Response:
    """Download the two-page summary of one finished analysis, owner only."""
    user = None if _gate_closed() else _current_user(request, db)
    if user is None:
        raise HTTPException(status_code=404, detail=PAGE_NOT_FOUND_MSG)
    analysis = db.scalar(select(Analysis).where(Analysis.id == id))
    if analysis is None or analysis.user_id != user.id:
        raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)
    dataset = db.scalar(select(Dataset).options(*WITHOUT_BLOBS).where(Dataset.id == analysis.dataset_id))
    if dataset is None or dataset.user_id != user.id:
        raise HTTPException(status_code=404, detail=DATASET_NOT_FOUND_MSG)
    if analysis.status != "done":
        return RedirectResponse(f"/analyses/{analysis.id}", status_code=303)

    def refuse(message: str, status_code: int, headers: dict[str, str] | None = None) -> Response:
        return templates.TemplateResponse(
            request=request, name="summary_unavailable.html",
            context={"user": user, "analysis": analysis, "dataset": dataset, "message": message},
            status_code=status_code, headers={"Cache-Control": "no-store", **(headers or {})},
        )

    allowed, retry_after = check_limit(f"summary:{client_ip(request)}:{user.id}", RATE_LIMIT, RATE_WINDOW_S)
    if not allowed:
        return refuse(RATE_MSG, 429, {"Retry-After": str(retry_after)})

    params = json.loads(analysis.params_json) if analysis.params_json else {}
    anchors = (params.get("anchors") or {}).get("anchors") or {}
    try:
        summary = build_summary(
            load_tables(analysis),
            title=_clip(PurePath(dataset.filename).stem, MAX_TITLE) or f"Analisis {analysis.id}",
            threshold=float(params.get("misfit") or MISFIT_THRESHOLD_DEFAULT),
            keyed=is_keyed(dataset),
            anchored=frozenset(int(position) for position in anchors),
        )
    except SummaryError as exc:
        return refuse(str(exc), 422)
    return Response(
        content=render_pdf(summary),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{summary_filename(dataset.filename, analysis.id)}"',
            "Cache-Control": "no-store",
        },
    )
