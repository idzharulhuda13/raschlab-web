from __future__ import annotations

import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.analysis import (
    RETENTION_DAYS,
    STALE_RUN_S,
    format_threshold,
    id_num,
    load_tables,
    paginate,
)
from app.analyze import (
    _anchor_band,
    _clean_audit,
    _delete_lists_from_params,
    _infit_mnsq_column,
    _mark_state,
    _marked_ids,
)
from app.auth import _current_user, _gate_closed, templates
from app.db import get_session
from app.models import Analysis, AnalysisShare, Dataset, User
from app.security import now_epoch

templates.env.filters["id_num"] = id_num

PAGE_NOT_FOUND_MSG = "Halaman tidak ditemukan."
ANALYSIS_NOT_FOUND_MSG = "Analisis tidak ditemukan."
DATASET_NOT_FOUND_MSG = "Dataset tidak ditemukan."
STALE_RUN_ERROR_MSG = "Analisis terhenti saat berjalan. Jalankan ulang."
WRIGHT_ERROR_MSG = "Data peta Wright tidak dapat dibaca untuk analisis ini."
HIST_ERROR_MSG = "Sebaran partisipan tidak dapat digambar dari berkas analisis ini."
COMPARE_CAVEAT_MSG = (
    "Selisih lintas berkas hanya bermakna bila kedua analisis memakai butir penghubung (anchor) yang sama."
)
COMPARE_EMPTY_REASON_MSG = (
    "Belum ada analisis lain yang sudah selesai untuk dibandingkan. "
    "Jalankan analisis pada berkas ini atau berkas lain untuk membandingkan."
)
COMPARE_MISMATCH_REASON_MSG = (
    "Butir tidak dapat dipasangkan: berkas tanpa label butir hanya dapat dibandingkan bila jumlah butirnya sama."
)
COMPARE_SHARED_MSG = "Perbandingan dengan analisis lain tidak tersedia pada hasil yang dibagikan."
IDENTITY_HEADERS = ("PERSON", "NAME")

VIEWS = ("wright", "butir", "partisipan", "ringkasan", "opsi", "subsubtes", "tabulasi", "bandingkan")
FRAGMENT_VIEWS = tuple(v for v in VIEWS if v != "wright")
TWO_DECIMALS = Decimal("0.01")


def redact_person_rows(rows: list[list[str]]) -> tuple[list[list[str]], list[int]]:
    """Drop respondent-identity columns from a table whose first two rows are headers.

    Columns are found by header NAME, never by a fixed position. When no identity column can be
    identified the function fails closed: the real data rows are dropped entirely.
    """
    if len(rows) < 2:
        return rows, []
    found = sorted(
        {
            idx
            for header_row in rows[:2]
            for idx, cell in enumerate(header_row)
            if str(cell).strip().upper() in IDENTITY_HEADERS
        }
    )
    if not found:
        return rows[:2], []
    width = max(len(row) for row in rows)
    keep = [idx for idx in range(width) if idx not in found]
    return [[row[idx] if idx < len(row) else "" for idx in keep] for row in rows], found


def owner_share_info(db: Session, analysis_id: int) -> dict[str, str] | None:
    """Expiry label of the newest open share link for an analysis, or None when there is none."""
    row = (
        db.execute(
            select(AnalysisShare)
            .where(AnalysisShare.analysis_id == analysis_id, AnalysisShare.revoked_at.is_(None))
            .order_by(AnalysisShare.id.desc())
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    if row.expires_at <= now_epoch():
        return {"expires_label": "kedaluwarsa"}
    return {"expires_label": datetime.datetime.fromtimestamp(row.expires_at).strftime("%Y-%m-%d %H:%M")}


def _json_island(data: Any) -> str:
    """JSON for a <script> element: neither ``</script>`` nor ``<!--`` in a label may reach the HTML parser."""
    return json.dumps(data, separators=(",", ":")).replace("</", "<\\/").replace("<!--", "\\u003c!--")


class ExplorerDataError(Exception):
    """Raised when Wright map or item data is malformed or empty."""


def build_person_histogram(payload: dict[str, Any]) -> dict[str, Any]:
    """Bars for the participant distribution, taken from the Wright binning.

    Reuses the map's own bins on purpose: one edge and one count per bin, so the histogram and the
    person bars on the map can never disagree about either. Returns
    ``{bins: [[measure, persons], ...], total, filled, step, min, max}``.
    """
    bins: list[list[Any]] = []
    for entry in payload.get("bins", []):
        try:
            measure = float(entry[0])
            persons = int(entry[1])
        except (IndexError, TypeError, ValueError):
            continue
        bins.append([f"{measure:.2f}", persons])
    bins.sort(key=lambda item: float(item[0]))
    total = sum(item[1] for item in bins)
    return {
        "schema": 1,
        "bins": bins,
        "total": total,
        "filled": sum(1 for item in bins if item[1] > 0),
        # The engine's fixed bin width. The gap between two bins cannot stand in for it: with one
        # decimal the bin measures are rounded to 0.2 or 0.3 apart.
        "step": "0.25",
        "min": bins[0][0] if bins else None,
        "max": bins[-1][0] if bins else None,
    }


def build_wright_payload(
    wright_rows: list[list[str]],
    item_rows: list[list[str]],
    person_rows: list[list[str]] | None = None,
) -> dict[str, Any]:
    """Parse raw CSV rows into client-facing Wright map schema 1 structure.

    The engine also counts persons without a measure (extreme, deleted, no answers). Given the person
    table only the measured ones are counted, so the map covers the same persons as PERSON COUNT, also
    for runs stored by an engine that left those persons out of the table altogether.
    """
    if not wright_rows or not wright_rows[0] or wright_rows[0][0] != "MEASURE":
        raise ExplorerDataError("Header MEASURE tidak ditemukan pada baris pertama peta Wright.")

    measured = {row[0].strip() for row in (person_rows or [])[2:] if len(row) > 3 and row[3].strip()}
    bins: list[list[str]] = []
    for row in wright_rows:
        if not row:
            continue
        try:
            float(row[0])
        except (ValueError, TypeError):
            continue
        nr_person = (row[1].strip() if len(row) > 1 else "") or "0"
        if measured and len(row) > 6:
            nr_person = str(len(measured.intersection(row[6].split())))
        nr_item = (row[3].strip() if len(row) > 3 else "") or "0"
        item_entries = row[7] if len(row) > 7 else ""
        bins.append([row[0], nr_person, nr_item, item_entries])

    items: list[list[Any]] = []
    for row in item_rows:
        if not row or len(row) < 14:
            continue
        try:
            entry = int(row[0])
        except (ValueError, TypeError):
            continue
        items.append([
            entry,
            row[13],
            row[3],
            row[4],
            row[5],
            row[6],
            row[7],
            row[8],
            row[9],
            row[11],
        ])

    if not bins or not items:
        raise ExplorerDataError("Data bins atau items tidak boleh kosong.")

    return {
        "schema": 1,
        "bins": bins,
        "items": items,
    }


def filter_rows(
    rows: list[list[str]],
    q: str | None,
    cols: tuple[int, ...] | list[int],
) -> list[list[str]]:
    """Filter table rows by case-insensitive substring matching against target columns."""
    if not q:
        return rows
    needle = q.lower()
    return [
        row
        for row in rows
        if any(needle in str(row[c]).lower() for c in cols if c < len(row))
    ]


def _se_column_index(rows: list[list[str]]) -> int | None:
    """Index of the S.E. column in the engine's two-row header, or None."""
    if len(rows) < 2:
        return None
    for idx, cell in enumerate(rows[1]):
        if str(cell).strip() == "S.E.":
            return idx
    return None


def _row_se(row: list[str], index: int | None) -> float | None:
    """The S.E. of one table row, or None when the cell is missing or unparseable."""
    if index is None or index >= len(row):
        return None
    try:
        return float(row[index])
    except (TypeError, ValueError):
        return None


def _moved_over_se(m_from: str, m_to: str, se: float | None) -> bool:
    """True only when the measure moved more than the item's own S.E."""
    if se is None:
        return False
    try:
        # Decimal: in floats 1.10 - 0.90 exceeds 0.20.
        return abs(Decimal(m_to) - Decimal(m_from)) > Decimal(str(se))
    except (TypeError, ArithmeticError):
        return False


def build_compare_pairs(
    item_rows_from: list[list[str]],
    item_rows_to: list[list[str]],
) -> dict[str, Any]:
    """Join item tables on LABEL or ENTRY and compute measure deltas."""

    def _data_rows(rows: list[list[str]]) -> list[list[str]]:
        data: list[list[str]] = []
        if len(rows) > 2:
            for r in rows[2:]:
                if not r:
                    continue
                try:
                    int(r[0])
                except (ValueError, TypeError):
                    continue
                data.append(r)
        return data

    def _has_measure(row: list[str]) -> bool:
        """False for an item deleted from the run: its row stays in the table with blank statistics."""
        return len(row) > 3 and bool(row[3].strip())

    def _calc_delta(m_from: str, m_to: str) -> str:
        try:
            delta = (Decimal(m_to) - Decimal(m_from)).quantize(TWO_DECIMALS, rounding=ROUND_HALF_UP)
            if delta == 0:
                return "0.00"
            if delta > 0:
                return f"+{delta}"
            return f"{delta}"
        except Exception:
            return "0.00"

    from_data = _data_rows(item_rows_from)
    to_data = _data_rows(item_rows_to)
    to_se_index = _se_column_index(item_rows_to)

    from_has_labels = any(len(r) > 13 and bool(r[13].strip()) for r in from_data)
    to_has_labels = any(len(r) > 13 and bool(r[13].strip()) for r in to_data)

    pairs: list[list[Any]] = []
    pair_se: list[float | None] = []
    matched: int = 0
    unmatched_from: int = 0
    unmatched_to: int = 0
    key_used: str | None = None
    empty_reason: str | None = None

    if from_has_labels and to_has_labels:
        key_used = "label"
        from_items: dict[str, tuple[int, str, str]] = {}
        for r in from_data:
            lbl = r[13].strip() if len(r) > 13 else ""
            if not lbl or not _has_measure(r):
                continue
            entry = int(r[0])
            m = r[3] if len(r) > 3 else ""
            if lbl not in from_items:
                from_items[lbl] = (entry, lbl, m)

        to_items: dict[str, tuple[int, str, str]] = {}
        to_rows_by_label: dict[str, list[str]] = {}
        for r in to_data:
            lbl = r[13].strip() if len(r) > 13 else ""
            if not lbl or not _has_measure(r):
                continue
            entry = int(r[0])
            m = r[3] if len(r) > 3 else ""
            if lbl not in to_items:
                to_items[lbl] = (entry, lbl, m)
                to_rows_by_label[lbl] = r

        from_keys = set(from_items.keys())
        to_keys = set(to_items.keys())
        common_labels = from_keys & to_keys

        records: list[tuple[list[Any], float | None]] = []
        for lbl in common_labels:
            entry_from, _, m_from = from_items[lbl]
            _, _, m_to = to_items[lbl]
            delta_str = _calc_delta(m_from, m_to)
            records.append(
                (
                    [entry_from, lbl, m_from, m_to, delta_str],
                    _row_se(to_rows_by_label[lbl], to_se_index),
                )
            )

        records.sort(key=lambda rec: rec[0][0])
        pairs.extend(rec[0] for rec in records)
        pair_se.extend(rec[1] for rec in records)
        matched = len(pairs)
        unmatched_from = len(from_keys - to_keys)
        unmatched_to = len(to_keys - from_keys)
        empty_reason = None if pairs else COMPARE_MISMATCH_REASON_MSG

    elif not from_has_labels and not to_has_labels and len(from_data) == len(to_data) and len(from_data) > 0:
        key_used = "entry"
        from_by_entry: dict[int, tuple[int, str, str]] = {}
        for r in filter(_has_measure, from_data):
            entry = int(r[0])
            lbl = r[13] if len(r) > 13 else ""
            m = r[3] if len(r) > 3 else ""
            if entry not in from_by_entry:
                from_by_entry[entry] = (entry, lbl, m)

        to_by_entry: dict[int, tuple[int, str, str]] = {}
        to_rows_by_entry: dict[int, list[str]] = {}
        for r in filter(_has_measure, to_data):
            entry = int(r[0])
            lbl = r[13] if len(r) > 13 else ""
            m = r[3] if len(r) > 3 else ""
            if entry not in to_by_entry:
                to_by_entry[entry] = (entry, lbl, m)
                to_rows_by_entry[entry] = r

        from_keys_e = set(from_by_entry.keys())
        to_keys_e = set(to_by_entry.keys())
        common_entries = from_keys_e & to_keys_e

        records = []
        for entry in common_entries:
            entry_from, lbl, m_from = from_by_entry[entry]
            _, _, m_to = to_by_entry[entry]
            delta_str = _calc_delta(m_from, m_to)
            records.append(
                (
                    [entry_from, lbl, m_from, m_to, delta_str],
                    _row_se(to_rows_by_entry[entry], to_se_index),
                )
            )

        records.sort(key=lambda rec: rec[0][0])
        pairs.extend(rec[0] for rec in records)
        pair_se.extend(rec[1] for rec in records)
        matched = len(pairs)
        unmatched_from = len(from_keys_e - to_keys_e)
        unmatched_to = len(to_keys_e - from_keys_e)
        empty_reason = None if pairs else COMPARE_MISMATCH_REASON_MSG

    else:
        pairs = []
        matched = 0
        unmatched_from = 0
        unmatched_to = 0
        key_used = None
        empty_reason = COMPARE_MISMATCH_REASON_MSG

    over_se_flags = [
        _moved_over_se(pair[2], pair[3], se_value)
        for pair, se_value in zip(pairs, pair_se)
    ]

    return {
        "pairs": pairs,
        "matched": matched,
        "unmatched_from": unmatched_from,
        "unmatched_to": unmatched_to,
        "key_used": key_used,
        "empty_reason": empty_reason,
        "se": pair_se,
        "over_se": over_se_flags,
    }


def _to_positive_int(val: Any) -> int:
    try:
        n = int(val)
        return n if n >= 1 else 1
    except (ValueError, TypeError):
        return 1


router = APIRouter()


@router.get("/analyses/{id}/explore", response_class=HTMLResponse)
def get_explore(
    id: int,
    request: Request,
    db: Session = Depends(get_session),
):
    if _gate_closed():
        raise HTTPException(status_code=404, detail=PAGE_NOT_FOUND_MSG)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", status_code=303)

    analysis = db.scalar(select(Analysis).where(Analysis.id == id))
    if analysis is None or analysis.user_id != user.id:
        raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)

    dataset = db.scalar(select(Dataset).where(Dataset.id == analysis.dataset_id))
    if dataset is None or dataset.user_id != user.id:
        raise HTTPException(status_code=404, detail=DATASET_NOT_FOUND_MSG)

    now = now_epoch()
    ref_time = analysis.started_at or analysis.created_at
    if analysis.status in ("queued", "running") and (
        (now - ref_time > STALE_RUN_S) or (now - analysis.created_at > STALE_RUN_S)
    ):
        analysis.status = "failed"
        analysis.error = STALE_RUN_ERROR_MSG
        analysis.finished_at = now
        db.commit()

    if analysis.status != "done":
        return RedirectResponse(f"/analyses/{analysis.id}", status_code=303)

    return render_explore(request, db, analysis, dataset, user=user)


def render_explore(
    request: Request,
    db: Session,
    analysis: Analysis,
    dataset: Dataset,
    *,
    user: User | None,
    share: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> HTMLResponse:
    raw_view = request.query_params.get("view", "wright")
    active_view = raw_view if raw_view in VIEWS else "wright"
    shared = share is not None

    fragment = request.query_params.get("fragment")
    if fragment is not None:
        if fragment not in FRAGMENT_VIEWS:
            raise HTTPException(status_code=404, detail=PAGE_NOT_FOUND_MSG)
        render_view = fragment
    else:
        render_view = active_view

    q_item = request.query_params.get("q_item", "")
    q_person = request.query_params.get("q_person", "")

    page_item_req = _to_positive_int(request.query_params.get("page_item", 1))
    page_person_req = _to_positive_int(request.query_params.get("page_person", 1))
    q_tab = request.query_params.get("q_tab", "")
    page_tab_req = _to_positive_int(request.query_params.get("page_tab", 1))
    page_option_req = _to_positive_int(request.query_params.get("page_option", 1))

    from_val = request.query_params.get("from")
    to_val = request.query_params.get("to")
    from_analysis = None
    to_analysis = None
    from_id = None
    to_id = None

    if shared and (from_val is not None or to_val is not None):
        raise HTTPException(status_code=404, detail=PAGE_NOT_FOUND_MSG)
    if not shared and (from_val is not None or to_val is not None):
        if from_val is None or to_val is None:
            raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)
        try:
            from_id = int(from_val)
            to_id = int(to_val)
        except (ValueError, TypeError):
            raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)

        if from_id == to_id:
            raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)

        from_analysis = db.scalar(select(Analysis).where(Analysis.id == from_id))
        if from_analysis is None or from_analysis.user_id != user.id or from_analysis.status != "done":
            raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)

        to_analysis = db.scalar(select(Analysis).where(Analysis.id == to_id))
        if to_analysis is None or to_analysis.user_id != user.id or to_analysis.status != "done":
            raise HTTPException(status_code=404, detail=ANALYSIS_NOT_FOUND_MSG)

    tables = load_tables(analysis)
    item_rows = tables.get("item_table_15.1.csv", [])
    person_rows = tables.get("person_table.csv", [])
    summary_rows = tables.get("summary_table.csv", [])
    wright_rows = tables.get("wright_map_measure.csv", [])
    option_raw = tables.get("option_table_15.3.csv", [])
    stored_subsubtes = tables.get("subsubtes_summary.csv", [])
    stored_tabulasi = tables.get("tabulasi_summary.csv", [])
    tab_item_raw = tables.get("tabulasi_item.csv", [])

    rekap: dict[str, str] = {}
    for row in summary_rows:
        if len(row) >= 3:
            k = f"{row[0]} {row[1]}".strip()
            rekap[k] = row[2]

    tab_params = "&".join(f"{k}={quote(str(v))}" for k, v in request.query_params.multi_items() if k != "view")

    params = json.loads(analysis.params_json) if analysis.params_json else {}
    misfit_val = params.get("misfit", 1.5)
    if misfit_val is None:
        misfit_val = 1.5
    misfit_threshold = format_threshold(misfit_val)
    misfit_value = float(misfit_val)
    anchors = params.get("anchors")
    anchor_band = _anchor_band(anchors)
    marks = {} if shared else _marked_ids(db, user.id)

    context: dict[str, Any] = {
        "user": None if shared else user,
        "dataset": dataset,
        "analysis": analysis,
        "status": analysis.status,
        "engine_ref": analysis.engine_ref,
        "elapsed_ms": analysis.elapsed_ms,
        "retention_days": RETENTION_DAYS,
        "rekap": rekap,
        "params": params,
        "misfit_threshold": misfit_threshold,
        "active_view": active_view,
        "render_view": render_view,
        "views": list(VIEWS),
        "tab_params": tab_params,
        "q_item": q_item,
        "q_person": q_person,
        "page_item": page_item_req,
        "page_person": page_person_req,
        "from": from_id,
        "to": to_id,
        "wright_error": None,
        "hist_json": None,
        "hist_ctx": None,
        "hist_error": None,
        "item_ctx": None,
        "person_ctx": None,
        "summary_headers": [],
        "summary_rows": [],
        "sum_headers": [],
        "sum_data": [],
        "compare_ctx": None,
        "q_tab": q_tab,
        "page_tab": page_tab_req,
        "page_option": page_option_req,
        "option_headers": [],
        "option_paged": None,
        "subsubtes_headers": [],
        "subsubtes_rows": [],
        "subsubtes_missing": True,
        "tabulasi_headers": [],
        "tabulasi_rows": [],
        "tabulasi_missing": True,
        "tab_item_ctx": None,
        "clean_audit": None,
        "n_misfit": 0,
        "n_item": 0,
        "mark_state": None if shared else _mark_state(marks, dataset.id, analysis.id),
        "can_mark": False if shared else analysis.user_id == user.id,
        "anchor_band": anchor_band,
        "is_anchored": bool(anchors) and not (anchor_band is not None and anchor_band["used"] == 0),
        "delete_lists": _delete_lists_from_params(params),
    }
    context["explore_path"] = (
        (share.get("path") or f"/s/{share['token']}") if shared else f"/analyses/{analysis.id}/explore"
    )

    if fragment is None:
        try:
            payload = build_wright_payload(wright_rows, item_rows, person_rows)
            payload["misfit_threshold"] = misfit_threshold
            payload["misfit_value"] = misfit_value
            context["payload_json"] = _json_island(payload)
        except (ExplorerDataError, ValueError, IndexError, KeyError):
            context["wright_error"] = WRIGHT_ERROR_MSG

    if render_view == "butir":
        item_headers = item_rows[:2] if len(item_rows) >= 2 else []
        item_data = item_rows[2:] if len(item_rows) >= 2 else []
        filtered_items = filter_rows(item_data, q_item, (0, 13))
        item_paged = paginate(filtered_items, page_item_req)
        context["item_ctx"] = {
            "headers": item_headers,
            "rows": item_paged.rows,
            "count": len(filtered_items),
            "paged": item_paged,
        }
        context["page_item"] = item_paged.page

    elif render_view == "partisipan":
        visible_persons, _dropped = redact_person_rows(person_rows) if shared else (person_rows, [])
        person_headers = visible_persons[:2] if len(visible_persons) >= 2 else []
        person_data = visible_persons[2:] if len(visible_persons) >= 2 else []
        filtered_persons = filter_rows(person_data, q_person, (0,) if shared else (0, 13))
        person_paged = paginate(filtered_persons, page_person_req)
        context["person_ctx"] = {
            "headers": person_headers,
            "rows": person_paged.rows,
            "count": len(filtered_persons),
            "paged": person_paged,
        }
        context["page_person"] = person_paged.page
        try:
            histogram = build_person_histogram(build_wright_payload(wright_rows, item_rows, person_rows))
            context["hist_json"] = _json_island(histogram)
            context["hist_ctx"] = {
                "total": histogram["total"],
                "bins": len(histogram["bins"]),
                "step": histogram["step"],
            }
        except (ExplorerDataError, ValueError, IndexError, KeyError, TypeError):
            context["hist_error"] = HIST_ERROR_MSG

    elif render_view == "ringkasan":
        summary_headers = summary_rows[:1] if summary_rows else []
        sum_headers = (
            summary_rows[:2]
            if (len(summary_rows) >= 2 and summary_rows[1] == ["", "", ""])
            else summary_headers
        )
        sum_data = (
            summary_rows[2:]
            if (len(summary_rows) >= 2 and summary_rows[1] == ["", "", ""])
            else (summary_rows[1:] if len(summary_rows) >= 1 else [])
        )
        context["summary_headers"] = summary_headers
        context["summary_rows"] = summary_rows
        context["sum_headers"] = sum_headers
        context["sum_data"] = sum_data
        clean_audit = _clean_audit(person_rows, rekap)
        n_misfit = 0
        n_item = 0
        if len(item_rows) >= 3:
            infit_idx = _infit_mnsq_column(item_rows)
            if infit_idx != -1:
                item_data_rows = item_rows[2:]
                for r in item_data_rows:
                    if infit_idx < len(r):
                        try:
                            infit = float(r[infit_idx])
                        except (ValueError, TypeError):
                            continue  # deleted item: blank statistics, not part of ITEM COUNT
                        n_item += 1
                        if infit >= misfit_value:
                            n_misfit += 1
        context["clean_audit"] = clean_audit
        context["n_misfit"] = n_misfit
        context["n_item"] = n_item

    elif render_view == "opsi":
        option_headers = option_raw[:2] if len(option_raw) >= 2 else []
        option_data = option_raw[2:] if len(option_raw) >= 2 else []
        context["option_headers"] = option_headers
        context["option_paged"] = paginate(option_data, page_option_req)

    elif render_view == "subsubtes":
        context["subsubtes_headers"] = stored_subsubtes[:1]
        context["subsubtes_rows"] = stored_subsubtes[1:]
        context["subsubtes_missing"] = not stored_subsubtes

    elif render_view == "tabulasi":
        context["tabulasi_headers"] = stored_tabulasi[:1]
        context["tabulasi_rows"] = stored_tabulasi[1:]
        context["tabulasi_missing"] = not stored_tabulasi
        item_data = tab_item_raw[1:] if tab_item_raw else []
        filtered = filter_rows(item_data, q_tab, (0, 1, 3, 4, 5))
        paged = paginate(filtered, page_tab_req)
        context["tab_item_ctx"] = {
            "headers": tab_item_raw[:1] if tab_item_raw else [],
            "rows": paged.rows,
            "count": len(filtered),
            "paged": paged,
        }
        context["page_tab"] = paged.page

    elif render_view == "bandingkan":
        options_stmt = (
            select(Analysis.id, Analysis.dataset_id, Analysis.created_at, Dataset.filename)
            .join(Dataset, Analysis.dataset_id == Dataset.id)
            .where(Analysis.user_id == (user.id if user is not None else -1), Analysis.status == "done")
            .order_by(Analysis.created_at.desc(), Analysis.id.desc())
        )
        done_analyses = db.execute(options_stmt).all()
        options = [
            {
                "id": row.id,
                "dataset_id": row.dataset_id,
                "dataset_filename": row.filename,
                "created_at": row.created_at,
                "created_at_label": datetime.datetime.fromtimestamp(row.created_at).strftime("%Y-%m-%d %H:%M"),
                "mark_label": {
                    "dipakai": "Dipakai",
                    "arsip": "Arsip",
                }.get(_mark_state(marks, row.dataset_id, row.id), ""),
            }
            for row in done_analyses
        ]
        if shared:
            options = []
            empty_reason = COMPARE_SHARED_MSG
        else:
            empty_reason = COMPARE_EMPTY_REASON_MSG if len(options) < 2 else None

        if from_analysis is not None and to_analysis is not None:
            from_dataset = db.scalar(select(Dataset).where(Dataset.id == from_analysis.dataset_id))
            to_dataset = db.scalar(select(Dataset).where(Dataset.id == to_analysis.dataset_id))
            from_fn = from_dataset.filename if from_dataset else ""
            to_fn = to_dataset.filename if to_dataset else ""

            from_time = datetime.datetime.fromtimestamp(from_analysis.created_at).strftime("%Y-%m-%d %H:%M")
            to_time = datetime.datetime.fromtimestamp(to_analysis.created_at).strftime("%Y-%m-%d %H:%M")
            statement = f"Membandingkan Analisis #{from_id} ({from_time}) dengan Analisis #{to_id} ({to_time})."

            if from_id == analysis.id:
                items_from = item_rows
                rekap_from = rekap
            else:
                tables_from = load_tables(from_analysis)
                items_from = tables_from.get("item_table_15.1.csv", [])
                summary_from = tables_from.get("summary_table.csv", [])
                rekap_from = {}
                for r in summary_from:
                    if len(r) >= 3:
                        rekap_from[f"{r[0]} {r[1]}".strip()] = r[2]

            if to_id == analysis.id:
                items_to = item_rows
                rekap_to = rekap
            else:
                tables_to = load_tables(to_analysis)
                items_to = tables_to.get("item_table_15.1.csv", [])
                summary_to = tables_to.get("summary_table.csv", [])
                rekap_to = {}
                for r in summary_to:
                    if len(r) >= 3:
                        rekap_to[f"{r[0]} {r[1]}".strip()] = r[2]

            means = {
                "from": rekap_from.get("ITEM MEASURE MEAN", ""),
                "to": rekap_to.get("ITEM MEASURE MEAN", ""),
            }

            over_se = request.query_params.get("over_se") is not None
            cmp_result = build_compare_pairs(items_from, items_to)
            if over_se:
                kept = [i for i, flag in enumerate(cmp_result["over_se"]) if flag]
            else:
                kept = list(range(len(cmp_result["pairs"])))
            cmp_pairs = [cmp_result["pairs"][i] for i in kept]
            cmp_payload = {
                "schema": 1,
                "from_id": from_id,
                "to_id": to_id,
                "from_label": f"Analisis #{from_id} ({from_fn})",
                "to_label": f"Analisis #{to_id} ({to_fn})",
                "over_se_only": over_se,
                "pairs": cmp_pairs,
            }
            cmp_data_json = _json_island(cmp_payload)

            context["compare_ctx"] = {
                "options": options,
                "from_id": from_id,
                "to_id": to_id,
                "from_dataset_filename": from_fn,
                "to_dataset_filename": to_fn,
                "statement": statement,
                "means": means,
                "matched": cmp_result["matched"],
                "unmatched_from": cmp_result["unmatched_from"],
                "unmatched_to": cmp_result["unmatched_to"],
                "key_used": cmp_result["key_used"],
                "caveat": COMPARE_CAVEAT_MSG,
                "empty_reason": empty_reason,
                "over_se_only": over_se,
                "n_pairs_total": len(cmp_result["pairs"]),
                "n_over_se": sum(1 for flag in cmp_result["over_se"] if flag),
                "pairs": cmp_pairs,
                "cmp_data_json": cmp_data_json,
            }
        else:
            context["compare_ctx"] = {
                "options": options,
                "from_id": None,
                "to_id": None,
                "from_dataset_filename": None,
                "to_dataset_filename": None,
                "statement": None,
                "means": None,
                "matched": 0,
                "unmatched_from": 0,
                "unmatched_to": 0,
                "key_used": None,
                "caveat": COMPARE_CAVEAT_MSG,
                "empty_reason": empty_reason,
                "over_se_only": False,
                "n_pairs_total": 0,
                "n_over_se": 0,
                "pairs": [],
                "cmp_data_json": None,
            }

    context["share_mode"] = shared
    context["share"] = share
    context["owner_share"] = None if shared else owner_share_info(db, analysis.id)
    context.setdefault("share_new_url", None)
    context.setdefault("share_error", None)
    if extra:
        context.update(extra)

    template_name = "explore/fragment.html" if fragment is not None else "explore.html"
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=context,
        status_code=200,
    )
