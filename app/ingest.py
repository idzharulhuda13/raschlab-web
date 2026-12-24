"""Dataset ingestion, preview, and commitment routes.

Template context contract:

datasets.html:
  - request: Request
  - user: User (current authenticated user)
  - datasets: list[Dataset] (user datasets, newest first)
  - error: str | None (Indonesian error message if upload or validation failed)

dataset_detail.html:
  - request: Request
  - user: User (current authenticated user)
  - dataset: Dataset (dataset database record)
  - status: str ('staged' or 'ready')
  - summary: dict (parsed summary JSON: shape, tokens, missing counts)
  - mapping: dict (token to canonical class mapping, or PRN key/codes)
  - item_labels: list[str] (item column labels)
  - distinct_tokens: list[tuple[str, int]] (token strings and counts)
  - unassigned_tokens: list[str] (tokens lacking mapping assignment)
  - missing_per_item: list[int] (missing counts per item column)
  - total_missing: int (sum of missing counts across all items)
  - preview_rows: list[list[str]] (first 10 rows, first 12 columns)
  - preview_person_labels: list[str] (first 10 respondent identifiers)
  - preview_item_labels: list[str] (first 12 item labels)
  - has_more_rows: bool (True when n_persons > 10)
  - more_rows_count: int (n_persons - 10 when positive)
  - has_more_cols: bool (True when n_items > 12)
  - more_cols_count: int (n_items - 12 when positive)
  - all_missing_items: list[str] (items with 100% missing values)
  - key: str (PRN answer key string)
  - codes: str (PRN valid response code set)
  - extra_missing: str (PRN additional missing characters)
  - error: str | None (Indonesian error message if commit blocked)
"""

import gzip
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from app.auth import _current_user, _gate_closed, templates
from app.db import get_session
from app.models import Dataset, User
from app.parsers import (
    DEFAULT_MISSING_TOKENS,
    count_all_missing_persons,
    default_mapping,
    distinct_tokens,
    implausible_item_columns,
    missing_per_item,
    parse_control,
    parse_delimited,
    parse_prn,
    parse_xlsx,
    validate_mapping,
)
from app.ratelimit import check_limit
from app.analysis import (
    AnalysisError,
    _is_missing_token,
    build_matrix_gzip,
    latest_done_analysis,
    reject_changed_reading,
    validate_control_directives,
)
from app.security import now_epoch
from app.storage import (
    MAX_CELLS,
    MAX_UPLOAD_BYTES,
    StorageError,
    compress,
    decompress,
)

router = APIRouter()

# Upper bound on the token rows the dataset page renders. A response matrix holds a
# handful of codes; anything beyond this is an unrecognised identity column, and the
# page must stay small rather than enumerate thousands of identifiers.
TOKEN_RENDER_CAP: int = 64

CHUNK_SIZE: int = 1024 * 1024  # 1 MiB


async def _read_upload_bounded(
    upload: UploadFile,
    max_bytes: int = MAX_UPLOAD_BYTES,
    error_message: str | None = None,
) -> bytes:
    buf = bytearray()
    while True:
        chunk = await upload.read(CHUNK_SIZE)
        if not chunk:
            break
        buf.extend(chunk)
        if len(buf) > max_bytes:
            msg = (
                error_message
                if error_message is not None
                else f"Ukuran berkas melebihi batas maksimal ({max_bytes} bytes)."
            )
            raise StorageError(msg)
    return bytes(buf)


def _format_error(exc: Exception) -> str:
    msg = str(exc)
    if "MAX_UPLOAD_BYTES" in msg or "melebihi batas" in msg:
        return "Ukuran berkas melebihi batas maksimal 16 MB."
    if "MAX_CELLS" in msg:
        limit = f"{MAX_CELLS:,}".replace(",", ".")
        observed = msg.rpartition("found ")[2].split(" ")[0]
        if observed.isdigit():
            found = f"{int(observed):,}".replace(",", ".")
            return f"Berkas memuat {found} sel, melebihi batas maksimal {limit} sel."
        return f"Jumlah sel berkas melebihi batas maksimal {limit} sel."
    if isinstance(exc, (AnalysisError, ValueError, StorageError)):
        return f"Berkas tidak valid: {msg}"
    return "Terjadi kesalahan saat memproses berkas. Pastikan format berkas sesuai."


def _user_datasets(db: Session, user_id: int) -> list[Dataset]:
    stmt = (
        select(Dataset)
        .where(Dataset.user_id == user_id)
        # The list shows sizes only; loading every stored file here would cost up to 16 MB per row.
        .options(defer(Dataset.raw_gzip), defer(Dataset.matrix_gzip), defer(Dataset.summary_json))
        .order_by(Dataset.created_at.desc(), Dataset.id.desc())
    )
    return list(db.execute(stmt).scalars().all())


def _suggest_token(token: Any) -> str:
    # "1,0" and "1.0" are how spreadsheets and pandas spell the scores 1 and 0.
    s = re.sub(r"^([01])[.,]0+$", r"\1", str(token).strip())
    if s == "1" or s.upper() == "B":
        return "correct"
    if s == "0" or s.upper() == "A":
        return "incorrect"
    # Anything else that is not a blank marker is an answer the user must classify. Preselecting
    # "missing" would drop those answers, also from a file scored with a typed key.
    return "missing" if s.lower() in DEFAULT_MISSING_TOKENS else ""


def _build_dataset_context(
    request: Request,
    user: User,
    dataset: Dataset,
    error: str | None = None,
    unassigned_tokens: list[str] | None = None,
    mapping: dict[str, str] | None = None,
) -> dict[str, Any]:
    summary = json.loads(dataset.summary_json) if dataset.summary_json else {}
    if mapping is None:
        if dataset.status == "staged":
            stored_mapping = {}
            raw_m = json.loads(dataset.mapping_json) if dataset.mapping_json else {}
            mapping = {k: v for k, v in raw_m.items() if k in ("key", "codes", "extra_missing")}
        else:
            stored_mapping = json.loads(dataset.mapping_json) if dataset.mapping_json else {}
            mapping = stored_mapping
    else:
        stored_mapping = mapping

    item_labels = json.loads(dataset.item_labels_json) if dataset.item_labels_json else []

    ctrl = summary.get("control", {})
    key = str(ctrl.get("KEY1", "")).strip() or mapping.get("key", "")
    codes = str(ctrl.get("CODES", "")).strip() or mapping.get("codes", "") or "ABCDE"
    extra_missing = mapping.get("extra_missing", "")

    key_detected = bool(
        summary.get("key_row_detected")
        or (ctrl and "KEY1" in ctrl)
        or key
    )

    distinct_dict = summary.get("distinct_tokens", {})

    # A stored summary may predate the identity-column guard; never hand the template
    # more tokens than it can render, or the response blows past the platform limit.
    distinct_items = list(distinct_dict.items())
    tokens_total = len(distinct_items)
    tokens_truncated = tokens_total > TOKEN_RENDER_CAP
    if tokens_truncated:
        distinct_items = distinct_items[:TOKEN_RENDER_CAP]

    suggested: dict[str, str] = {}
    if not key_detected:
        for token, _ in distinct_items:
            if token not in stored_mapping and (cls := _suggest_token(token)):
                suggested[token] = cls

    if dataset.status == "staged" and key_detected:
        mapping = {k: v for k, v in mapping.items() if k in ("key", "codes", "extra_missing")}

    if unassigned_tokens is None:
        if dataset.kind == "delimited":
            effective = dict(suggested)
            effective.update(mapping)
            unassigned_tokens = validate_mapping(distinct_dict.keys(), effective)
        else:
            unassigned_tokens = []

    if tokens_truncated:
        unassigned_tokens = unassigned_tokens[:TOKEN_RENDER_CAP]

    missing_counts = summary.get("missing_per_item", [])
    total_missing = summary.get("total_missing", sum(missing_counts))
    all_missing_items = [
        item_labels[i]
        for i, m in enumerate(missing_counts)
        if m == dataset.n_persons and i < len(item_labels)
    ]

    return {
        "user": user,
        "dataset": dataset,
        "status": dataset.status,
        "summary": summary,
        "mapping": mapping,
        "suggested": suggested,
        "item_labels": item_labels,
        "distinct_tokens": distinct_items,
        "tokens_total": tokens_total,
        "tokens_truncated": tokens_truncated,
        "unassigned_tokens": unassigned_tokens,
        "missing_per_item": missing_counts,
        "total_missing": total_missing,
        "all_missing_items": all_missing_items,
        "preview_rows": summary.get("preview_rows", []),
        "preview_person_labels": summary.get("preview_person_labels", []),
        "preview_item_labels": item_labels[:12],
        "has_more_rows": dataset.n_persons > 10,
        "more_rows_count": max(0, dataset.n_persons - 10),
        "has_more_cols": dataset.n_items > 12,
        "more_cols_count": max(0, dataset.n_items - 12),
        "key": key,
        "codes": codes,
        "extra_missing": extra_missing,
        "error": error,
    }


@router.get("/datasets", response_class=HTMLResponse)
def get_datasets(request: Request, db: Session = Depends(get_session)):
    if _gate_closed():
        return RedirectResponse("/", 303)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", 303)

    return templates.TemplateResponse(
        request=request,
        name="datasets.html",
        context={"user": user, "datasets": _user_datasets(db, user.id), "max_cells": MAX_CELLS, "error": None},
        status_code=200,
    )


@router.post("/datasets")
async def post_datasets(
    request: Request,
    data: UploadFile = File(...),
    con: UploadFile | None = File(None),
    db: Session = Depends(get_session),
):
    if _gate_closed():
        return RedirectResponse("/", 303)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", 303)

    allowed, retry_after = check_limit(
        "upload:" + str(user.id), 20, 3600
    )
    if not allowed:
        return templates.TemplateResponse(
            request=request,
            name="datasets.html",
            context={
                "user": user,
                "datasets": _user_datasets(db, user.id),
                "max_cells": MAX_CELLS,
                "error": "Batas unggah tercapai (maksimal 20 berkas per jam). Silakan coba lagi nanti.",
            },
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )

    try:
        filename = (data.filename or "").strip()
        if not filename:
            raise ValueError("Nama berkas tidak boleh kosong.")

        suffix = Path(filename).suffix.lower()
        if suffix not in (".csv", ".xlsx", ".prn"):
            raise ValueError("Format berkas tidak didukung. Gunakan CSV, XLSX, atau PRN.")

        data_bytes = await _read_upload_bounded(
            data,
            max_bytes=MAX_UPLOAD_BYTES,
            error_message=f"Ukuran berkas melebihi batas maksimal ({MAX_UPLOAD_BYTES} bytes).",
        )
        if not data_bytes:
            raise ValueError("Berkas yang diunggah kosong.")

        if suffix in (".csv", ".xlsx"):
            kind = "delimited"
            fmt = suffix.lstrip(".")
            parsed = parse_delimited(data_bytes) if suffix == ".csv" else parse_xlsx(data_bytes)
            n_persons = len(parsed.person_labels)
            n_items = len(parsed.item_labels)
            if n_persons == 0 or n_items == 0:
                raise ValueError("Tabel data tidak memuat baris data atau kolom butir yang valid.")

            offenders = implausible_item_columns(parsed)
            if offenders:
                detail = ", ".join(
                    f"'{label}' ({distinct} nilai berbeda)" for label, distinct, _ in offenders[:3]
                )
                raise ValueError(
                    f"Kolom {detail} berisi nilai yang hampir semuanya berbeda, jadi kolom itu "
                    "bukan kolom butir. Kolom butir harus berisi kode jawaban (mis. A-E). "
                    "Beri nama kolom identitas peserta dengan id/username/peserta, atau hapus kolom tersebut."
                )

            item_labels = parsed.item_labels
            key_from_row = list(parsed.key) if parsed.key else None
            key_row_detected = bool(key_from_row)
            tokens_dict = distinct_tokens(parsed)
            mapping = default_mapping(tokens_dict.keys())
            if key_from_row:
                mapping["key"] = "".join(key_from_row)
            missing_counts = missing_per_item(parsed, mapping=mapping)
            all_missing_persons = count_all_missing_persons(parsed, mapping=mapping)
            preview_rows = [row[:12] for row in parsed.rows[:10]]
            preview_persons = parsed.person_labels[:10]
            parsed_control = None
            if con is not None and (con.filename or "").strip():
                con_bytes = await _read_upload_bounded(
                    con,
                    max_bytes=MAX_UPLOAD_BYTES,
                    error_message="Ukuran berkas kontrol melebihi batas maksimal.",
                )
                if not con_bytes:
                    raise ValueError("Berkas kontrol Winsteps (.CON) kosong.")
                parsed_control = parse_control(con_bytes)

            honoured = {}
            if parsed_control:
                data_tokens = [
                    str(t).strip()
                    for t in tokens_dict.keys()
                    if str(t).strip()
                    and mapping.get(t) != "missing"
                    and str(t).strip().lower() not in DEFAULT_MISSING_TOKENS
                ]
                data_codes = "".join(sorted(set(data_tokens))) or "A"
                honoured = validate_control_directives(parsed_control, n_items, data_codes)
                if "KEY1" in honoured:
                    mapping["key"] = honoured["KEY1"]
                    key_row_detected = True
                if "CODES" in honoured:
                    mapping["codes"] = honoured["CODES"]

            summary_control = honoured if honoured else None
        else:
            kind = "winsteps"
            fmt = "prn"
            if con is None or not (con.filename or "").strip():
                raise ValueError("Berkas kontrol Winsteps (.CON) wajib disertakan untuk format PRN.")
            con_bytes = await _read_upload_bounded(
                con,
                max_bytes=MAX_UPLOAD_BYTES,
                error_message="Ukuran berkas kontrol melebihi batas maksimal.",
            )
            if not con_bytes:
                raise ValueError("Berkas kontrol Winsteps (.CON) kosong.")
            control = parse_control(con_bytes)
            parsed = parse_prn(data_bytes, control)
            n_persons = len(parsed.person_labels)
            n_items = int(control.get("NI") or (len(parsed.rows[0]) if parsed.rows else 0))
            if n_persons == 0 or n_items == 0:
                raise ValueError("Berkas PRN tidak memuat data baris responden yang valid.")
            item_labels = [f"I{i+1:02d}" for i in range(n_items)]
            tokens_dict = distinct_tokens(parsed)
            mapping = {
                "key": str(control.get("KEY1", "")),
                "codes": str(control.get("CODES", "ABCDE")),
            }
            key_row_detected = bool(mapping["key"].strip())
            missing_counts = missing_per_item(parsed, codes=control.get("CODES"))
            all_missing_persons = count_all_missing_persons(parsed, codes=control.get("CODES"))
            preview_rows = [list(row[:12]) for row in parsed.rows[:10]]
            preview_persons = parsed.person_labels[:10]
            summary_control = control

        summary = {
            "n_persons": n_persons,
            "n_items": n_items,
            "item_labels": item_labels,
            "distinct_tokens": tokens_dict,
            "missing_per_item": missing_counts,
            "total_missing": sum(missing_counts),
            "all_missing_persons_count": all_missing_persons,
            "preview_rows": preview_rows,
            "preview_person_labels": preview_persons,
            "key_row_detected": key_row_detected,
        }
        if summary_control is not None:
            summary["control"] = summary_control

        dataset = Dataset(
            user_id=user.id,
            filename=filename,
            kind=kind,
            format=fmt,
            status="staged",
            n_persons=n_persons,
            n_items=n_items,
            item_labels_json=json.dumps(item_labels),
            mapping_json=json.dumps(mapping),
            summary_json=json.dumps(summary),
            raw_gzip=compress(data_bytes),
            raw_bytes=len(data_bytes),
            created_at=now_epoch(),
            committed_at=None,
        )
        db.add(dataset)
        db.commit()
        return RedirectResponse(f"/datasets/{dataset.id}?msg={quote('uploaded')}", status_code=303)

    except Exception as exc:
        db.rollback()
        return templates.TemplateResponse(
            request=request,
            name="datasets.html",
            context={
                "user": user,
                "datasets": _user_datasets(db, user.id),
                "max_cells": MAX_CELLS,
                "error": _format_error(exc),
            },
            status_code=200,
        )


@router.get("/datasets/{id}", response_class=HTMLResponse)
def get_dataset(id: int, request: Request, db: Session = Depends(get_session)):
    if _gate_closed():
        return RedirectResponse("/", 303)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", 303)

    dataset = db.execute(select(Dataset).where(Dataset.id == id)).scalar_one_or_none()
    if dataset is None or dataset.user_id != user.id:
        raise HTTPException(status_code=404, detail="Dataset tidak ditemukan.")

    context = _build_dataset_context(request, user, dataset)
    context["latest_analysis"] = latest_done_analysis(db, dataset.id)
    return templates.TemplateResponse(
        request=request,
        name="dataset_detail.html",
        context=context,
        status_code=200,
    )


@router.post("/datasets/{id}/commit")
async def post_dataset_commit(id: int, request: Request, db: Session = Depends(get_session)):
    if _gate_closed():
        return RedirectResponse("/", 303)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", 303)

    dataset = db.execute(select(Dataset).where(Dataset.id == id)).scalar_one_or_none()
    if dataset is None or dataset.user_id != user.id:
        raise HTTPException(status_code=404, detail="Dataset tidak ditemukan.")

    if dataset.status == "ready":
        return RedirectResponse(f"/datasets/{dataset.id}", status_code=303)

    form = await request.form()
    summary = json.loads(dataset.summary_json) if dataset.summary_json else {}

    if dataset.kind == "delimited":
        submitted_mapping: dict[str, str] = {}
        i = 0
        while f"t{i}" in form:
            t_val = str(form.get(f"t{i}"))
            m_val = str(form.get(f"m{i}", "")).strip()
            if m_val:
                submitted_mapping[t_val] = m_val
            i += 1

        ctrl = summary.get("control", {})
        existing_mapping = json.loads(dataset.mapping_json) if dataset.mapping_json else {}
        # The field on the page is prefilled from the file, so what it holds at submit is the decision,
        # an emptied field included.
        answer_key = str(
            form["key"] if "key" in form else ctrl.get("KEY1") or existing_mapping.get("key", "")
        ).strip()
        if answer_key and len(answer_key) != dataset.n_items:
            error_msg = (
                f"Panjang kunci jawaban ({len(answer_key)}) tidak sama dengan jumlah butir "
                f"({dataset.n_items})."
            )
            context = _build_dataset_context(
                request, user, dataset, error=error_msg, mapping=submitted_mapping
            )
            context["mapping"] = submitted_mapping
            context["key"] = answer_key
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        distinct_dict = summary.get("distinct_tokens", {})
        if not submitted_mapping:
            for token in distinct_dict.keys():
                if token in form:
                    val = str(form.get(token, "")).strip()
                    if val:
                        submitted_mapping[token] = val
                elif f"mapping[{token}]" in form:
                    val = str(form.get(f"mapping[{token}]", "")).strip()
                    if val:
                        submitted_mapping[token] = val

        if len(distinct_dict) > TOKEN_RENDER_CAP:
            error_msg = (
                f"Berkas ini memuat {len(distinct_dict)} nilai berbeda di kolom butir, jadi kolom "
                "identitas peserta kemungkinan besar terbaca sebagai kolom butir. Unggah ulang berkas "
                "dengan nama kolom identitas yang dikenali (mis. id, username, peserta), atau hapus kolom itu."
            )
            context = _build_dataset_context(
                request, user, dataset, error=error_msg, mapping=submitted_mapping
            )
            context["mapping"] = submitted_mapping
            context["key"] = answer_key
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        unassigned = validate_mapping(distinct_dict.keys(), submitted_mapping) if not answer_key else []
        if unassigned:
            shown = ", ".join(unassigned[:20])
            if len(unassigned) > 20:
                shown = f"{shown}, ... dan {len(unassigned) - 20} token lainnya"
            error_msg = f"Ada token yang belum dipetakan: {shown}."
            context = _build_dataset_context(
                request,
                user,
                dataset,
                error=error_msg,
                unassigned_tokens=unassigned,
                mapping=submitted_mapping,
            )
            context["mapping"] = submitted_mapping
            context["key"] = answer_key
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        raw_bytes = decompress(dataset.raw_gzip)

        try:
            parsed = parse_xlsx(raw_bytes) if dataset.format == "xlsx" else parse_delimited(raw_bytes)
            reject_changed_reading(dataset, parsed)
            item_labels = parsed.item_labels

            final_mapping = submitted_mapping
            if answer_key:
                # With a key only "no response" is decided per token; store exactly what the matrix
                # does, so the counts and the committed page cannot disagree with the analysis.
                missing_tokens = [t for t in distinct_dict if _is_missing_token(t, submitted_mapping)]
                ignored = [t for t in missing_tokens if submitted_mapping.get(t) in ("correct", "incorrect")]
                if ignored:
                    shown = ", ".join(t or "(string kosong)" for t in ignored)
                    raise AnalysisError(
                        f"Token {shown} selalu dibaca sebagai data hilang bila kunci jawaban dipakai, "
                        "jadi tidak bisa dihitung Benar atau Salah. Pilih Data Hilang untuk token itu."
                    )
                final_mapping = dict.fromkeys(missing_tokens, "missing")
                if ctrl.get("KEY1"):
                    ctrl = {**ctrl, "KEY1": answer_key}
                    data_codes = "".join(sorted(t for t in distinct_dict if t not in final_mapping))
                    validate_control_directives(ctrl, dataset.n_items, data_codes)
            else:
                # Without a key the matrix is re-encoded to its own letters, which the control
                # file's CODES and MISSCORE do not describe.
                ctrl = {}
            missing_counts = missing_per_item(parsed, mapping=final_mapping)
            summary["missing_per_item"] = missing_counts
            summary["total_missing"] = sum(missing_counts)
            summary["all_missing_persons_count"] = count_all_missing_persons(
                parsed, mapping=final_mapping
            )
            matrix_gzip = build_matrix_gzip(
                kind="delimited",
                person_labels=parsed.person_labels,
                item_labels=item_labels,
                rows=parsed.rows,
                mapping=submitted_mapping,
                control=ctrl,
                key=answer_key or None,
            )
            if "control" in summary:
                if answer_key and not ctrl.get("CODES"):
                    # The matrix may have folded letter case; the directives must name the same letters.
                    stored = json.loads(gzip.decompress(matrix_gzip))
                    if ctrl.get("KEY1"):
                        ctrl["KEY1"] = stored["key"]
                    misscore = str(ctrl.get("MISSCORE") or "")
                    if misscore and set(misscore.upper()) <= set(stored["codes"] + stored["key"]):
                        ctrl["MISSCORE"] = misscore.upper()
                summary["control"] = ctrl
        except (AnalysisError, StorageError, ValueError) as exc:
            error_msg = str(exc) if isinstance(exc, AnalysisError) else _format_error(exc)
            context = _build_dataset_context(
                request, user, dataset, error=error_msg, mapping=submitted_mapping
            )
            context["mapping"] = submitted_mapping
            context["key"] = answer_key
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        if answer_key:
            final_mapping["key"] = answer_key
        if "CODES" in ctrl:
            final_mapping["codes"] = str(ctrl["CODES"]).strip()
        elif str(form.get("codes", "")).strip():
            final_mapping["codes"] = str(form.get("codes", "")).strip()
        elif existing_mapping.get("codes"):
            final_mapping["codes"] = str(existing_mapping["codes"]).strip()
        dataset.mapping_json = json.dumps(final_mapping)
        dataset.summary_json = json.dumps(summary)
        dataset.status = "ready"
        dataset.committed_at = now_epoch()
        dataset.matrix_gzip = matrix_gzip
        db.commit()
        return RedirectResponse(f"/datasets/{dataset.id}?msg={quote('committed')}", status_code=303)

    else:
        control = dict(summary.get("control", {}))
        key = str(form.get("key", "")).strip() or str(control.get("KEY1", ""))
        codes = str(form.get("codes", "")).strip() or str(control.get("CODES", "ABCDE"))
        extra_missing = str(form.get("extra_missing", "")).strip()

        if len(key) != dataset.n_items:
            error_msg = (
                f"Panjang kunci jawaban ({len(key)}) tidak sama dengan jumlah butir ({dataset.n_items})."
            )
            context = _build_dataset_context(request, user, dataset, error=error_msg)
            context["key"] = key
            context["codes"] = codes
            context["extra_missing"] = extra_missing
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        control["KEY1"] = key
        control["CODES"] = codes
        final_mapping = {"key": key, "codes": codes}
        if extra_missing:
            final_mapping["extra_missing"] = extra_missing

        try:
            parsed = parse_prn(decompress(dataset.raw_gzip), control)
            missing_counts = missing_per_item(parsed, codes=codes, extra_missing=extra_missing)
            summary["missing_per_item"] = missing_counts
            summary["total_missing"] = sum(missing_counts)
            summary["all_missing_persons_count"] = count_all_missing_persons(
                parsed, codes=codes, extra_missing=extra_missing
            )
            summary["control"] = control
            item_labels = (
                json.loads(dataset.item_labels_json)
                if dataset.item_labels_json
                else [f"I{i+1:02d}" for i in range(dataset.n_items)]
            )
            matrix_gzip = build_matrix_gzip(
                kind="winsteps",
                person_labels=parsed.person_labels,
                item_labels=item_labels,
                rows=parsed.rows,
                mapping=final_mapping,
                control=control,
            )
        except (AnalysisError, StorageError, ValueError) as exc:
            error_msg = str(exc) if isinstance(exc, AnalysisError) else _format_error(exc)
            context = _build_dataset_context(request, user, dataset, error=error_msg)
            context["key"] = key
            context["codes"] = codes
            context["extra_missing"] = extra_missing
            return templates.TemplateResponse(
                request=request,
                name="dataset_detail.html",
                context=context,
                status_code=422,
            )

        dataset.mapping_json = json.dumps(final_mapping)
        dataset.summary_json = json.dumps(summary)
        dataset.status = "ready"
        dataset.committed_at = now_epoch()
        dataset.matrix_gzip = matrix_gzip
        db.commit()
        return RedirectResponse(f"/datasets/{dataset.id}?msg={quote('committed')}", status_code=303)


@router.post("/datasets/{id}/discard")
def post_dataset_discard(id: int, request: Request, db: Session = Depends(get_session)):
    if _gate_closed():
        return RedirectResponse("/", 303)
    user = _current_user(request, db)
    if user is None:
        return RedirectResponse("/login", 303)

    dataset = db.execute(select(Dataset).where(Dataset.id == id)).scalar_one_or_none()
    if dataset is None or dataset.user_id != user.id:
        raise HTTPException(status_code=404, detail="Dataset tidak ditemukan.")

    db.delete(dataset)
    db.commit()
    return RedirectResponse(f"/datasets?msg={quote('discarded')}", status_code=303)