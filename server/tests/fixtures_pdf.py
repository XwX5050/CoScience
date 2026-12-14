"""Synthetic six-paper corpus used for automated regression.

IMPORTANT: these PDFs are generated locally for regression/CI only. They are not
the licensed real-paper acceptance fixture required by the design doc §14.3, and
performance numbers measured on them are labelled as synthetic in the manifest.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass

from reportlab.lib.pagesizes import A3, A4, landscape
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont
from reportlab.pdfgen import canvas

FONT = "STSong-Light"
pdfmetrics.registerFont(UnicodeCIDFont(FONT))


@dataclass
class PaperSpec:
    no: str
    title: str
    authors: str
    year: int
    doi: str
    sample: str
    effect: str
    topic_cn: str
    topic_en: str


SPECS = [
    PaperSpec("P1", "Immediate Feedback and Learning Outcomes in Undergraduate Courses", "Li Wei, Zhang Min", 2021, "10.1000/cos.2021.001", "128 名学生", "0.42", "即时反馈", "immediate feedback"),
    PaperSpec("P2", "Feedback Levels and Self-Regulated Learning: A Quasi-Experiment", "Chen Hao, Wang Lu", 2022, "10.1000/cos.2022.002", "96 名学生", "0.31", "反馈层级", "feedback levels"),
    PaperSpec("P3", "Peer Assessment Accuracy in Large Lectures", "Liu Yang, Zhao Qian", 2020, "10.1000/cos.2020.003", "212 名学生", "0.18", "同伴评价", "peer assessment"),
    PaperSpec("P4", "Retrieval Practice and Delayed Transfer", "Sun Yue, Zhou Rui", 2023, "10.1000/cos.2023.004", "74 名学生", "0.27", "提取练习", "retrieval practice"),
    PaperSpec("P5", "Rubric-Based Grading and Student Motivation", "Wu Jing, Xu Kai", 2019, "10.1000/cos.2019.005", "150 名学生", "0.22", "评分量规", "rubric grading"),
    PaperSpec("P6", "Generative AI Feedback: Promise and Boundary Conditions", "He Ning, Tang Yi", 2024, "10.1000/cos.2024.006", "60 名学生", "0.35", "生成式反馈", "generative feedback"),
]


def _paragraphs(spec: PaperSpec) -> list[tuple[str, str]]:
    return [
        ("Abstract", f"本研究考察{spec.topic_cn}对学习效果的影响。采用准实验设计，样本为{spec.sample}，效应量为 {spec.effect}。结果显示{spec.topic_cn}在特定条件下有效，但边界条件仍需讨论。"),
        ("1 Introduction", f"{spec.topic_en} has been widely discussed in higher education. 本文的研究问题是：{spec.topic_cn}在真实课程中是否稳定提升学习效果。已有研究多集中于短期测验，长期迁移证据有限。"),
        ("2 Methods", f"研究采用准实验设计，共招募{spec.sample}，分为实验组与对照组。测量工具包括前测、后测与延迟测验。数据分析使用混合效应模型，控制课程与教师效应。"),
        ("3 Results", f"结果显示实验组后测成绩提升，效应量为 {spec.effect}。在延迟测验中效果有所衰减。{spec.topic_cn}与先前成绩存在交互作用。"),
        ("4 Discussion", f"结果表明{spec.topic_cn}的作用依赖于实施质量与反馈的具体层级。与既有文献相比，本研究的贡献在于提供了真实课堂中的量化证据。"),
        ("5 Limitations", "本研究局限包括：样本来自单一院校，随访周期较短，未完全控制教师差异。结论的适用范围应限定在相似课程情境。"),
        ("References", "Smith J. (2018). Feedback in higher education. Journal of Learning, 12(3), 45-67. Brown K. (2019). Assessment and motivation. Review of Education, 7(1), 1-30."),
    ]


def build_paper(path: pathlib.Path, spec: PaperSpec) -> pathlib.Path:
    c = canvas.Canvas(str(path), pagesize=A4, invariant=1, pageCompression=1)
    c.setTitle(spec.title)
    c.setAuthor(spec.authors)
    width, height = A4
    y = height - 70
    c.setFont(FONT, 16)
    c.drawString(60, y, spec.title[:70])
    y -= 24
    c.setFont(FONT, 10)
    c.drawString(60, y, f"{spec.authors} | {spec.year} | DOI: {spec.doi}")
    y -= 28
    c.setFont(FONT, 11)
    for heading, body in _paragraphs(spec):
        if y < 90:
            c.showPage()
            y = height - 70
            c.setFont(FONT, 11)
        c.setFont(FONT, 12)
        c.drawString(60, y, heading)
        y -= 18
        c.setFont(FONT, 10.5)
        words = body
        line = ""
        for char in words:
            if pdfmetrics.stringWidth(line + char, FONT, 10.5) > width - 120:
                c.drawString(60, y, line)
                y -= 15
                if y < 70:
                    c.showPage()
                    y = height - 70
                    c.setFont(FONT, 10.5)
                line = char
            else:
                line += char
        if line:
            c.drawString(60, y, line)
            y -= 15
        y -= 10
    c.save()
    return path


def build_corpus(directory: pathlib.Path) -> list[pathlib.Path]:
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for spec in SPECS:
        path = directory / f"{spec.no}_{spec.topic_en.replace(' ', '_')}.pdf"
        paths.append(build_paper(path, spec))
    return paths


if __name__ == "__main__":
    import sys

    target = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "fixtures/papers")
    for p in build_corpus(target):
        print(p)


SENTENCE = "Feedback and practice shape durable learning in realistic classroom settings."


def _text_page_pdf(path: pathlib.Path, pages: int = 2) -> pathlib.Path:
    c = canvas.Canvas(str(path), pagesize=A4, invariant=1)
    width, height = A4
    for page in range(pages):
        c.setFont("Helvetica", 14)
        c.drawString(60, height - 70, "Synthetic probe corpus")
        c.setFont("Helvetica", 10.5)
        y = height - 100
        for line in range(22):
            c.drawString(60, y, f"{SENTENCE} Page {page + 1} line {line + 1}.")
            y -= 14
        c.showPage()
    c.save()
    return path


def _rasterised_page_pdf(source: pathlib.Path, page_index: int, path: pathlib.Path, dpi: int = 200) -> pathlib.Path:
    import io

    import pypdfium2 as pdfium
    from pypdf import PdfReader, PdfWriter

    document = pdfium.PdfDocument(str(source))
    try:
        image = document[page_index].render(scale=dpi / 72.0).to_pil()
    finally:
        document.close()
    buffer = io.BytesIO()
    image.save(buffer, format="PDF", resolution=dpi)
    reader = PdfReader(io.BytesIO(buffer.getvalue()))
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    with path.open("wb") as handle:
        writer.write(handle)
    return path


def build_mixed_text_scan_blank_pdf(directory: pathlib.Path | None = None) -> pathlib.Path:
    """Two text pages, one full-page raster scan and one blank page."""
    from pypdf import PdfReader, PdfWriter

    directory = directory or pathlib.Path.cwd()
    directory.mkdir(parents=True, exist_ok=True)
    text_pdf = _text_page_pdf(directory / "mixed_text_source.pdf")
    scan_pdf = _rasterised_page_pdf(text_pdf, 0, directory / "mixed_scan_page.pdf")
    text_reader = PdfReader(str(text_pdf))
    scan_reader = PdfReader(str(scan_pdf))
    writer = PdfWriter()
    writer.add_page(text_reader.pages[0])
    writer.add_page(text_reader.pages[1])
    writer.add_page(scan_reader.pages[0])
    writer.add_blank_page(width=A4[0], height=A4[1])
    target = directory / "mixed_text_scan_blank.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


def build_mixed_scan_pdf(directory: pathlib.Path | None = None) -> pathlib.Path:
    """P2 pages 0-1 with page 2 replaced by a 200 dpi full-page image.

    The rasterised page keeps P2 page 3's original text layer as OCR ground
    truth in tests while the new PDF exposes no text for it.
    """
    from pypdf import PdfReader, PdfWriter

    directory = directory or pathlib.Path.cwd()
    directory.mkdir(parents=True, exist_ok=True)
    root = pathlib.Path(__file__).resolve().parents[2]
    source = root / "fixtures" / "open-papers" / "P2_generic_feedback_children.pdf"
    scan_pdf = _rasterised_page_pdf(source, 2, directory / "p2_page3_scan.pdf")
    source_reader = PdfReader(str(source))
    scan_reader = PdfReader(str(scan_pdf))
    writer = PdfWriter()
    writer.add_page(source_reader.pages[0])
    writer.add_page(source_reader.pages[1])
    writer.add_page(scan_reader.pages[0])
    target = directory / "mixed_scan.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


def build_rotated_pdf(directory: pathlib.Path, rotation: int) -> pathlib.Path:
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import NameObject, NumberObject

    base = _text_page_pdf(directory / f"probe_base_{rotation}.pdf", pages=1)
    reader = PdfReader(str(base))
    page = reader.pages[0]
    page[NameObject("/Rotate")] = NumberObject(rotation)
    writer = PdfWriter()
    writer.add_page(page)
    target = directory / f"probe_rotated_{rotation}.pdf"
    with target.open("wb") as handle:
        writer.write(handle)
    return target


def build_mixed_orientation_pdf(path: pathlib.Path | None = None) -> pathlib.Path:
    """Deterministic mixed-size PDF: page 1 A4 portrait + page 2 A3 landscape with text layer."""
    target = path or (pathlib.Path(__file__).resolve().parents[2] / "fixtures" / "papers" / "P7_mixed_orientation.pdf")
    target.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(target), invariant=1, pageCompression=1)
    c.setTitle("Mixed Orientation Reader Layout Fixture")
    c.setAuthor("CoScience Synthetic Fixtures")

    p1_w, p1_h = A4
    c.setPageSize((p1_w, p1_h))
    c.setFont("Helvetica-Bold", 16)
    c.drawString(60, p1_h - 70, "Mixed Orientation Layout Study: Page 1 Portrait")
    c.setFont("Helvetica", 10.5)
    y = p1_h - 108
    for line in (
        "Abstract: This portrait A4 page evaluates fit-width scaling and margin gutter layout.",
        "Feedback timing and specificity shape durable learning across realistic undergraduate courses.",
        "Page one contains deterministic sentences for selection, evidence anchoring, and annotation checks.",
    ):
        c.drawString(60, y, line)
        y -= 18
    c.showPage()

    p2_w, p2_h = landscape(A3)
    c.setPageSize((p2_w, p2_h))
    c.setFont("Helvetica-Bold", 16)
    c.drawString(60, p2_h - 70, "Mixed Orientation Layout Study: Page 2 A3 Landscape")
    c.setFont("Helvetica", 10.5)
    y = p2_h - 108
    for line in (
        "Results and Wide Table Discussion: Landscape A3 pages require independent per-page fit-width calculation.",
        "Under 1024px desktop viewports, available width minus 266px gutter drops below 480px so margin cards stack below the page.",
        "Under 1440px and 1920px desktop viewports, side-by-side margin cards remain inside the content container without horizontal overflow.",
        "Landscape annotation target sentence: Per-page scaling keeps wide sheets legible without clipping the right margin.",
    ):
        c.drawString(60, y, line)
        y -= 18
    c.showPage()

    c.save()
    return target
