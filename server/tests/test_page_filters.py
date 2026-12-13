"""Page- and block-level evidence filters (FIDELITY37).

Cover pages, explicit section headings and running furniture are excluded from
evidence candidates, while short English body text and page-top body sentences
stay usable. The filters never key on text length alone.
"""

from app.services.page_filters import (
    PagePosition,
    cover_page,
    running_furniture,
    title_like,
    usable_evidence,
)


def test_cover_page_requires_no_abstract_and_two_markers() -> None:
    assert cover_page("引用本文：张三. DOI: 10.1234/abc. 在线阅读 您可能感兴趣的其他文章")
    assert not cover_page("摘要：本文研究反馈。引用本文 DOI 在线阅读")
    assert not cover_page("Introduction. This paper studies feedback.")


def test_title_like_only_matches_explicit_headings() -> None:
    assert title_like("Discussion")
    assert title_like("4. Conclusion")
    assert title_like("Materials and Methods")
    assert title_like("3.2 Experimental Setup")
    assert title_like("Limitations and future work")
    assert title_like("摘要")
    assert title_like("结论。")
    assert not title_like("Data availability")
    assert not title_like("N = 87 participants")
    assert not title_like("Feedback improves learning.")
    assert not title_like("87")


def test_short_english_body_is_not_filtered_by_length() -> None:
    assert usable_evidence("text", None, None, "Feedback improves learning.")
    assert usable_evidence("text", "body", "abstract", "Feedback improves learning.")
    assert usable_evidence("text", None, "body", "共 96 名儿童参与。")


def test_legacy_figure_caption_and_headings_are_filtered() -> None:
    assert not usable_evidence("figure_caption", None, None, "Figure 1. Learning curves.")
    assert not usable_evidence("text", "header", None, "Human and Machine Learning")
    assert not usable_evidence("text", None, None, "Discussion")
    assert not usable_evidence("text", None, "references", "Smith J. 2020.")


def test_running_furniture_requires_repeat_and_same_edge_band() -> None:
    header = PagePosition(
        0,
        "Human and Machine Learning",
        (0.1, 0.02, 0.9, 0.04),
        800.0,
        "Human and Machine Learning\nBody text.",
    )
    repeated = PagePosition(
        1,
        "Human and Machine Learning",
        (0.1, 0.03, 0.9, 0.05),
        800.0,
        "Human and Machine Learning\nOther body.",
    )
    body = PagePosition(
        1,
        "This is the first body sentence.",
        (0.1, 0.2, 0.9, 0.25),
        800.0,
        "Header\nThis is the first body sentence.",
    )
    assert running_furniture(header.text, [header, repeated, body])
    assert not running_furniture(body.text, [header, repeated, body])


def test_running_furniture_does_not_drop_a_page_start_body_sentence() -> None:
    first = PagePosition(
        0,
        "Feedback improves learning.",
        (0.1, 0.1, 0.9, 0.15),
        800.0,
        "Feedback improves learning.\nMore body.",
    )
    second = PagePosition(
        1,
        "Feedback improves learning.",
        (0.1, 0.1, 0.9, 0.15),
        800.0,
        "Feedback improves learning.\nOther body.",
    )
    assert not running_furniture("Feedback improves learning.", [first, second])


def test_running_furniture_uses_explicit_rule_without_bbox() -> None:
    first = PagePosition(0, "https://doi.org/10.1234/abcd", None, None, "https://doi.org/10.1234/abcd")
    second = PagePosition(1, "https://doi.org/10.1234/abcd", None, None, "https://doi.org/10.1234/abcd")
    assert running_furniture("https://doi.org/10.1234/abcd", [first, second])
    assert not running_furniture("A repeated body sentence without bbox.", [first, second])


def test_running_furniture_rejects_mixed_edge_and_body_repetitions() -> None:
    edge = PagePosition(
        0,
        "Repeated sentence.",
        (0.1, 0.02, 0.9, 0.04),
        800.0,
        "Repeated sentence.\nBody text.",
    )
    body = PagePosition(
        1,
        "Repeated sentence.",
        (0.1, 0.2, 0.9, 0.25),
        800.0,
        "Repeated sentence.\nBody text.",
    )
    assert not running_furniture("Repeated sentence.", [edge, body])


def test_running_furniture_is_scoped_to_one_document() -> None:
    first = PagePosition(
        0,
        "Feedback improves learning.",
        (0.1, 0.02, 0.9, 0.04),
        800.0,
        "Feedback improves learning.\nBody.",
        "d1",
    )
    other_document = PagePosition(
        1,
        "Feedback improves learning.",
        (0.1, 0.02, 0.9, 0.04),
        800.0,
        "Feedback improves learning.\nBody.",
        "d2",
    )
    same_document = PagePosition(
        1,
        "Feedback improves learning.",
        (0.1, 0.03, 0.9, 0.05),
        800.0,
        "Feedback improves learning.\nBody.",
        "d1",
    )
    assert not running_furniture("Feedback improves learning.", [first, other_document], document_id="d1")
    assert running_furniture("Feedback improves learning.", [first, same_document], document_id="d1")
