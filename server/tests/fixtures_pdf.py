"""Synthetic six-paper corpus used for automated regression.

IMPORTANT: these PDFs are generated locally for regression/CI only. They are not
the licensed real-paper acceptance fixture required by the design doc §14.3, and
performance numbers measured on them are labelled as synthetic in the manifest.
"""

from __future__ import annotations

import pathlib
from dataclasses import dataclass

from reportlab.lib.pagesizes import A4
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
