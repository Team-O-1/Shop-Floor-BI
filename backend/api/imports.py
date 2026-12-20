from datetime import date, datetime
from io import BytesIO
from math import isfinite
import re
from uuid import uuid4
from zipfile import ZipFile

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from starlette.concurrency import run_in_threadpool

from backend.analytics.audit.period import groups
from backend.analytics.calculations import percent
from backend.tools._query_helpers import resolve_authorized_scope
from backend.tools.base import ScopeRequest, ToolError
from .dependencies import ActiveSession
from .schemas import InputModel

router = APIRouter(prefix="/api/imports", tags=["Workspace"])
NAMES = {
    "machine_code": ("станок", "№ станка", "оборудование", "код станка"),
    "shift_date": ("дата", "дата смены", "дата изготовления"), "shift_type": ("смена", "тип смены"),
    "planned_qty": ("план", "план шт"), "actual_qty": ("годные", "выпуск годных", "факт", "выпуск"),
    "defect_qty": ("брак", "количество брака"), "downtime_min": ("простой мин", "простой минут"),
    "staff": ("сотрудники", "персонал чел"), "material": ("остаток шт", "заготовки шт"),
    "ordered_qty": ("заказано", "заказано шт"), "repair_cost": ("стоимость ремонта", "ремонт руб"),
}
KEYS = ("machine_code", "shift_date", "shift_type")


class Mapping(InputModel):
    id: str
    columns: dict[str, int] = Field(max_length=12)


def norm(label):
    return re.sub(r"[^a-zа-я0-9]", "", str(label).strip().lower().replace("ё", "е"))


async def package(request, kind):
    raw = bytearray()
    async for block in request.stream():
        if len(raw)+len(block) > 4000000:
            raise HTTPException(422, "Файл должен быть меньше 4 МБ.")
        raw.extend(block)
    return await run_in_threadpool(validate_package, bytes(raw), kind)


def validate_package(raw, kind):
    from defusedxml.ElementTree import fromstring
    try:
        with ZipFile(BytesIO(raw)) as z:
            if len(z.filelist) > 400 or sum(f.file_size for f in z.filelist) > 16000000:
                raise ValueError()
            root = "xl/workbook.xml" if kind == "excel" else "word/document.xml"
            if root not in z.namelist():
                raise ValueError()
            for item in z.filelist:
                path = item.filename.lower()
                if any(k in path for k in ("vba", "embeddings/", "activex", "externallinks", "altchunk", "..")):
                    raise ValueError()
                if path.endswith(".rels"):
                    if any(link.get("TargetMode") == "External" for link in fromstring(z.read(item))):
                        raise ValueError()
                elif path.endswith(".xml"):
                    tree = fromstring(z.read(item))
                    if kind == "word" and any(n.tag.endswith(("}instrText", "}fldSimple", "}altChunk"))
                                              for n in tree.iter()):
                        raise ValueError()
        return bytes(raw)
    except Exception:
        raise HTTPException(422, "Нужен обычный файл Office без макросов, внешних ссылок и активных полей.") from None


@router.post("/preview")
async def preview(request: Request, session: ActiveSession):
    raw = await package(request, "excel")
    return await run_in_threadpool(read_sheet, raw, session)


def read_sheet(raw, session):
    from openpyxl import load_workbook
    book = None
    try:
        book = load_workbook(BytesIO(raw), read_only=True, keep_links=False, data_only=False)
        if len(book.worksheets) != 1:
            raise ValueError()
        sheet = book.active
        if (sheet.max_column or 0) > 40 or (sheet.max_row or 0) > 2001:
            raise ValueError()
        sheet.reset_dimensions()
        rows = []
        for i, row in enumerate(sheet.iter_rows(max_col=41)):
            if i > 2000 or row[-1].value is not None or any(c.data_type in ("f", "e") for c in row):
                raise ValueError()
            cells = [c.value for c in row[:-1]]
            if any(len(str(x)) > 120 for x in cells):
                raise ValueError()
            rows.append(cells)
        if len(rows) < 2:
            raise ValueError()
        headers = [str(x or "") for x in rows[0]]
        while headers and not headers[-1]:
            headers.pop()
        if not headers or not all(headers):
            raise ValueError()
    except Exception:
        raise HTTPException(422, "Нужен один лист с заголовками, до 40 столбцов и 2 000 строк без формул.") from None
    finally:
        if book is not None:
            book.close()
    guesses = {}
    for key, names in NAMES.items():
        matches = [i for i, label in enumerate(headers) if norm(label) in {norm(n) for n in (key, *names)}]
        if len(matches) == 1:
            guesses[key] = matches[0]
    uid = uuid4().hex
    with session.lock:
        session.uploads["preview"] = (uid, rows[1:], headers)
    from hashlib import sha256
    fingerprint = sha256(str(headers).encode()).hexdigest()
    return dict(id=uid, headers=headers, columns=guesses, count=len(rows)-1,
                sample=rows[1][:len(headers)], fingerprint=fingerprint)


def parse(row, columns):
    mapped = {k: row[i] for k, i in columns.items()}
    code = str(mapped["machine_code"]).strip().upper()
    if not re.fullmatch("S-[0-9]{3}", code):
        raise ValueError()
    day = mapped["shift_date"]
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, str) and "." in day:
        day = datetime.strptime(day, "%d.%m.%Y").date()
    shift = {"день": "day", "дневная": "day", "ночь": "night", "ночная": "night", "day": "day", "night": "night"}
    data = dict(machine_code=code, shift_date=date.fromisoformat(str(day)).isoformat(),
                shift_type=shift[str(mapped["shift_type"]).strip().lower()])
    for k in mapped.keys()-data.keys():
        number = float(str(mapped[k]).replace(",", "."))
        if not isfinite(number) or not 0 <= number <= 10**9 or k != "repair_cost" and not number.is_integer():
            raise ValueError()
        data[k] = number
    return data


@router.post("/confirm")
def confirm(body: Mapping, request: Request, session: ActiveSession):
    with session.lock:
        preview = session.uploads.get("preview")
        cols = body.columns
        if not preview or preview[0] != body.id or not set(KEYS) < cols.keys() <= NAMES.keys() or (
            len(set(cols.values())) != len(cols) or not all(0 <= i < len(preview[2]) for i in cols.values())
        ):
            raise HTTPException(422, "Выберите станок, дату, смену и хотя бы один показатель из разных столбцов.")
        files = session.uploads.setdefault("files", [])
        if len(files) >= 6:
            raise HTTPException(422, "В сессии доступно до шести файлов. Очистите импорт.")
        data, machines, seen = [], set(), set()
        for i, row in enumerate(preview[1], 2):
            if all(x is None for x in row):
                continue
            try:
                r = parse(row, cols)
                key = tuple(r[k] for k in KEYS)
                if key in seen:
                    raise ValueError()
                seen.add(key)
                machines.add(r["machine_code"])
                data.append(dict(r, file_number=len(files)+1, file_row=i))
            except (ValueError, KeyError, TypeError):
                raise HTTPException(422, f"Строка {i}. Проверьте числа, дату, смену и уникальность среза.") from None
        if not data or len(machines) > 50:
            raise HTTPException(422, "Нужны строки для 1–50 станков.")
        db = request.app.state.runtime.datasets[session.dataset].database
        try:
            for code in machines:
                resolve_authorized_scope(session.context(), ScopeRequest(machine_code=code), db=db)
        except ToolError:
            raise HTTPException(422, "Станок вне области доступа.") from None
        files.append(data)
        session.uploads.pop("preview")
        return {"files": len(files), "rows": len(data)}


@router.post("/clear")
def clear(session: ActiveSession):
    with session.lock:
        session.uploads.pop("files", None)
        session.uploads.pop("preview", None)
    return {"files": 0}


def analyze_import(work):
    files = work.session.uploads.get("files", [])
    if not files:
        raise ValueError("Нажмите «Прикрепить Excel» рядом с полем чата и подтвердите столбцы.")
    merged = []
    for key, batch in groups(sum(files, []), *KEYS).items():
        result = dict(zip(KEYS, key))
        for r in batch:
            for col in r.keys()-set(KEYS)-{"file_row", "file_number"}:
                if col in result and result[col] != r[col]:
                    raise ValueError(f"Расхождение для {' '.join(key)} по полю {col}. Сверьте исходные файлы.")
                result[col] = r[col]
        result["file_count"] = len(batch)
        good, bad, plan = (result.get(k) for k in ("actual_qty", "defect_qty", "planned_qty"))
        result["defect_rate_pct"] = percent(bad, good+bad) if None not in (good, bad) else None
        result["gap_qty"] = plan-good if None not in (plan, good) else None
        result["shift_name"] = key[1]+(" День" if key[2] == "day" else " Ночь")
        merged.append(result)
    columns = list(dict.fromkeys(k for r in merged for k in r))
    rows = [{k: r.get(k) for k in columns} for r in merged]
    rows.sort(key=lambda r: (r["gap_qty"] is None, -(r["gap_qty"] or 0)))
    dates = [r["shift_date"] for r in rows]
    work.period = f"Пользовательские файлы · {min(dates)} — {max(dates)}"
    table = work.add("import_summary", "Сверка файлов", rows, "Связь по станку, дате и типу смены. "
                     "Одно значение показателя на срез. Пустое поле означает отсутствие данных.")
    for i, file in enumerate(files):
        work.add("import_file", f"Файл {i+1}", file)
    work.step("Сверка файлов", table)
    work.finding("Импорт", f"Файлов {len(files)}, сочетаний станка и смены {len(rows)}.", table)
    if any(r["file_count"] != len(files) for r in rows):
        work.notes.append("Наборы смен в файлах различаются. Сопоставлены только совпадающие ключи.")
    if rows[0]["gap_qty"] is not None:
        r = rows[0]
        work.finding("Максимум плана минус факт",
                     f"{r['machine_code']} · {r['shift_name']} — {r['gap_qty']:g} шт.", table)
    for field, caption in (("staff", "Персонал"), ("material", "Материалы"), ("downtime_min", "Простой")):
        pairs = [(r[field], r["gap_qty"]) for r in rows if r.get(field) is not None and r["gap_qty"] is not None]
        if len(pairs) >= 5 and all(len(set(col)) > 1 for col in zip(*pairs)):
            from statistics import correlation
            work.finding(caption, f"Корреляция с дефицитом {correlation(*zip(*pairs)):.2f} по {len(pairs)} сменам. "
                         "Связь не устанавливает причину.", table)
