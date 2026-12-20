from io import BytesIO
from pathlib import Path
from textwrap import wrap

NAVY = "#132E4B"
BLUE = "#245BD6"
TEAL = "#00796C"
ORANGE = "#BD591D"
TYPES = {
    "summary": ("Оперативная сводка", "Какие решения нужны сегодня"),
    "daily": ("Итоги производства", "Выполнение плана и отклонения"),
    "engineering": ("Расследование", "Хронология, гипотезы и проверка"),
    "quality": ("Контроль качества", "Причины и повторяемость брака"),
    "equipment": ("Состояние оборудования", "Загрузка, простои и меры"),
    "finance": ("Экономический отчёт", "Затраты, риски и допущения"),
    "meeting": ("Протокол планёрки", "Вопросы, ответственные и сроки"),
}
TOPICS = {"quality": ("брак", "парето", "контрольн"), "equipment": ("загруз", "просто", "эффект"),
          "finance": ("марж", "стоимост", "затрат", "руб"), "engineering": ("потер", "резерв", "поминут")}


def ordered(report, primary, layout):
    charts = list(report.publication.charts)
    if primary:
        charts.sort(key=lambda c: c != primary)
    if layout in TOPICS:
        charts.sort(key=lambda c: not any(k in c.title.lower() for k in TOPICS[layout]))
    return charts[:1] if layout == "summary" else charts


def role_findings(report, finding, layout):
    priorities = {
        "summary": ("Покрытие", "Максимальный разрыв", "Условная программа", "Учебный риск следующей смены"),
        "quality": ("Контроль качества", "Наибольшая доля брака", "Баланс этой смены"),
        "equipment": ("Учебный риск следующей смены", "Максимум простоя", "Меры с контрольной группой",
                      "Проверка по минутам"),
        "engineering": ("Максимальный разрыв", "Баланс этой смены", "Проверка по минутам"),
        "meeting": ("Максимальный разрыв", "Риски заказов худшей смены", "Повторяющееся отставание"),
        "finance": ("Условная программа", "Первый резерв", "Риски заказов худшей смены"),
    }
    if layout not in priorities:
        return finding
    by_label = {f.label: f.value for f in report.facts}
    selected = [f"{key} — {by_label[key]}" for key in priorities[layout] if key in by_label]
    if not selected:
        return finding
    remaining = [line for line in finding.splitlines() if line.strip() not in selected]
    return "\n".join([*selected, *remaining])


def origin(tables, dataset):
    from backend.demo_data import CASE_TITLES
    if tables[0].source_tool == "import_summary":
        return "Данные из загруженных файлов"
    if tables[0].source_tool == "journal":
        return "Личный журнал · комментарии сотрудников"
    return "Синтетические данные · " + CASE_TITLES[dataset]


def font_path():
    for path in ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/System/Library/Fonts/Supplemental/Arial.ttf",
                 "/Library/Fonts/Arial.ttf", "C:/Windows/Fonts/arial.ttf"):
        if Path(path).exists():
            return path
    from reportlab import __file__ as lib
    return str(Path(lib).parent / "fonts" / "Vera.ttf")


def image(view):
    from PIL import Image, ImageDraw, ImageFont
    points = view.points[:10]
    width, height = 1500, 172+len(points)*86
    im = Image.new("RGB", (width, height), "#F3F7FC")
    draw = ImageDraw.Draw(im)
    medium = ImageFont.truetype(font_path(), 28)
    small = ImageFont.truetype(font_path(), 23)
    draw.text((34, 20), f"{view.title} · {view.unit}", font=medium, fill=NAVY)
    colors = [BLUE, TEAL, ORANGE]
    for i, label in enumerate(view.series):
        draw.text((34+475*i, 71), label[:31], font=small, fill=colors[i % 3])
    values = [v for p in points for v in p.values if v is not None]
    low, high = min([0, *values]), max([0, *values])
    scale = 745 / (high-low or 1)
    zero = 530-low*scale
    for i, point in enumerate(points):
        y = 124+86*i
        draw.text((34, y), point.label[:32], font=small, fill=NAVY)
        for j, value in enumerate(point.values):
            top = y+20*j
            if value is not None:
                edge = zero+scale*value
                draw.rectangle((min(edge, zero), top, max(edge, zero), top+11), fill=colors[j % 3])
            draw.text((1310, top-7), "—" if value is None else str(value).replace(".", ","),
                      font=small, fill=colors[j % 3])
    if len(points) < len(view.points):
        draw.text((34, height-39), f"Первые 10 из {len(view.points)} · полный ряд в Excel", font=small, fill=NAVY)
    stream = BytesIO()
    im.save(stream, format="PNG")
    stream.seek(0)
    return stream


def slides(report, tables, scope, finding, method, views, layout):
    from pptx import Presentation
    from pptx.dml.color import RGBColor
    from pptx.util import Inches, Pt
    deck = Presentation()
    deck.slide_width, deck.slide_height = Inches(13.333), Inches(7.5)

    def label(slide, x, y, w, h, text, size, color=NAVY):
        frame = slide.shapes.add_textbox(Inches(x), Inches(y), Inches(w), Inches(h)).text_frame
        frame.word_wrap = True
        frame.text = text
        for p in frame.paragraphs:
            p.font.name = "Arial"
            p.font.size = Pt(size)
            p.font.color.rgb = RGBColor.from_string(color[1:])
            p.font.bold = size >= 24

    def page(title):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        label(slide, .55, .28, 12, .4, "SHOP FLOOR BI     /     " + TYPES[layout][0], 14, TEAL)
        label(slide, .55, .76, 12, .68, title[:56], 26)
        label(slide, .55, 6.87, 12, .5, f"{origin(tables, report.dataset)}     •     {len(deck.slides):02}", 12)
        return slide

    def pages(title, text):
        lines = [line for p in text.splitlines() for line in wrap(p, 81)]
        for i in range(0, len(lines), 9):
            slide = page(title)
            label(slide, .55, 1.65, 12.1, 4.9, "\n".join(lines[i:i+9]), 17)
    finding = role_findings(report, finding, layout)
    pages(report.publication.title, scope+"\n"+finding.replace("**", ""))
    for v in views:
        slide = page(v.title)
        pic = slide.shapes.add_picture(image(v), Inches(.6), Inches(1.54), width=Inches(12))
        if pic.height > Inches(4.65):
            pic.width = int(pic.width*Inches(4.65)/pic.height)
            pic.height = Inches(4.65)
            pic.left = int((deck.slide_width-pic.width)/2)
        label(slide, .55, 6.38, 12, .4, "Источник · "+v.result_id, 11)
    pages("Как проверяли", method+"\n"+"\n".join(report.publication.checks))
    pages("Решения планёрки", "Действие     /     Ответственный     /     Срок     /     Проверка через 3 и 10 смен")
    out = BytesIO()
    deck.save(out)
    return out.getvalue()


def pdf(report, tables, scope, finding, method, views, layout):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.lib.utils import simpleSplit
    out = BytesIO()
    font = TTFont("BI", font_path())
    pdfmetrics.registerFont(font)
    page = Canvas(out, pagesize=(595, 842))
    page.setTitle(report.publication.title)

    def start():
        page.setFillColor(NAVY)
        page.rect(0, 766, 595, 76, fill=1, stroke=0)
        page.setFillColor("white")
        page.setFont("BI", 13)
        page.drawString(38, 799, "SHOP FLOOR BI     /     "+TYPES[layout][0])
        page.setFillColor(TEAL)
        page.setFont("BI", 8)
        page.drawString(38, 25, origin(tables, report.dataset))
        page.drawRightString(555, 25, str(page.getPageNumber()))
        return 733

    y = start()

    def paragraph(text, size=10, color=NAVY, limit=None):
        nonlocal y
        if ord("₽") not in font.face.charWidths:
            text = text.replace("₽.", "руб.").replace("₽", "руб.")
        lines = simpleSplit(text, "BI", size, 515)
        if limit and len(lines) > limit:
            lines = lines[:limit]
            lines[-1] = lines[-1].rstrip()[:-2] + "…"
        for line in lines:
            if y < 53:
                page.showPage()
                y = start()
            page.setFillColor(color)
            page.setFont("BI", size)
            page.drawString(38, y, line)
            y -= size*1.48
        y -= 9

    finding = role_findings(report, finding, layout)
    brief = layout == "summary"
    paragraph(report.publication.title, 17 if brief else 19, limit=1 if brief else None)
    paragraph(scope, 10, TEAL, limit=2 if brief else None)
    paragraph(finding.replace("**", ""), limit=6 if brief and views else 18 if brief else None)
    for v in views:
        pic = ImageReader(image(v))
        w, h = pic.getSize()
        height = h*515/w
        if y-height < 70:
            page.showPage()
            y = start()
        page.drawImage(pic, 38, y-height, width=515, height=height)
        y -= height+13
        paragraph("Источник · "+v.result_id, 8, TEAL)
    if brief:
        paragraph("Ограничения и допущения", 12)
        paragraph(method or "Методика приведена в таблицах расчёта.", 9, limit=3)
        paragraph(f"Сводка сокращена · источников {len(tables)} · полный расчёт доступен в Excel", 8, TEAL)
        page.save()
        return out.getvalue()
    paragraph("Проверка и ограничения", 14)
    paragraph(method+"\n"+"\n".join(report.publication.checks))
    paragraph("Источники", 13)
    for t in tables:
        paragraph(f"{t.metadata.get('title', t.source_tool)} · {len(t.rows)} строк · {t.result_id}", 8)
    paragraph("Ответственный __________________   Срок ____________   Подпись ____________", 10)
    page.save()
    return out.getvalue()
