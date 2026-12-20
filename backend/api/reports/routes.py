from __future__ import annotations

from io import BytesIO
from typing import Literal

from docx import Document
from fastapi import APIRouter, HTTPException, Query, Request, Response
from starlette.concurrency import run_in_threadpool

from ..dependencies import ActiveSession
from ..imports import package
from ..schemas import QueryResponse
from .layouts import TYPES, ordered, pdf, slides
from .renderers import MIME, describe, document, fill_template, spreadsheet

router = APIRouter()


@router.get("/api/reports/{report_id}.{extension}")
def download(report_id: str, extension: Literal["xlsx", "docx", "pdf", "pptx"], request: Request,
             session: ActiveSession, chart: int = Query(default=0, ge=0), layout: str = "daily", custom: bool = False):
    store = request.app.state.runtime.datasets[session.dataset].store
    context = session.context()
    snapshot = store.get_result(report_id, context=context)
    if not snapshot or snapshot.source_tool != "report_snapshot":
        raise HTTPException(404, "Отчёт недоступен в этой сессии.")
    report = QueryResponse.model_validate(snapshot.metadata["response"])
    views = report.publication.charts
    if chart >= max(1, len(views)):
        raise HTTPException(422, "Нет такого графика.")
    tables = [store.get_result(rid, context=context) for rid in report.table_ids]
    if not all(tables):
        raise HTTPException(404, "Одна из исходных таблиц недоступна.")
    if layout not in TYPES:
        raise HTTPException(422, "Неизвестный вид отчёта.")
    view = views[chart] if views else None
    if extension == "xlsx":
        content = spreadsheet(report, tables, view)
    elif extension == "docx":
        template = session.uploads.get("template") if custom else None
        if custom and not template:
            raise HTTPException(422, "Сначала загрузите шаблон.")
        content = document(report, tables, view, layout, template)
    else:
        scope, finding, method, _ = describe(report, tables, view)
        builder = pdf if extension == "pdf" else slides
        content = builder(report, tables, scope, finding, method, ordered(report, view, layout), layout)
    return Response(content, media_type=MIME[extension], headers={
        "Content-Disposition": f'attachment; filename="ShopFloor-{report_id[-8:]}.{extension}"',
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/api/report-template")
async def upload_template(request: Request, session: ActiveSession):
    raw = await package(request, "word")
    return await run_in_threadpool(read_template, raw, session)


def read_template(raw, session):
    try:
        doc = Document(BytesIO(raw))
        fields = fill_template(doc, dict.fromkeys(("title", "period", "summary", "method", "origin"), ""))
        if not fields or not all(k in doc.styles for k in ("Normal", "Title", "Heading 2")):
            raise ValueError()
    except Exception:
        message = "Добавьте в DOCX поле {{summary}} одним стилем. Нужны стандартные стили Word."
        raise HTTPException(422, message) from None
    with session.lock:
        session.uploads["template"] = raw
    return {"fields": fields}
