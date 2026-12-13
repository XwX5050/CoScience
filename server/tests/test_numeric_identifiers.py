"""Numeric support checks must not treat identifier digits as measurements.

Regression: a paper whose title parsed to a UUID had the digit runs inside that
UUID (053, 4302) flagged as unsupported measurements, which marked the summary
sentence needs_review and failed the whole verify step.
"""

from app.services.numeric import verify_numbers


def test_uuid_digits_are_not_measurements() -> None:
    text = "8e02236d-053f-4302-8a1d-0e2550afc78f 关注：摘要：在海量遥感数据背景下"
    report = verify_numbers(text, ["在海量遥感数据背景下 传统模式 无法满足"])
    assert report.ok, [issue.token for issue in report.issues]


def test_long_hex_hash_digits_are_not_measurements() -> None:
    text = "文件哈希 3f2504e04f8911d39a0c0305e82c3301 用于定位文件"
    assert verify_numbers(text, []).ok


def test_real_unsupported_number_still_flagged() -> None:
    assert not verify_numbers("样本为999名儿童", ["Participants were 96 children"]).ok
    assert not verify_numbers("结果为97", ["结果为96"]).ok


def test_supported_number_still_passes() -> None:
    assert verify_numbers("样本为96名儿童", ["Participants were 96 children"]).ok


def test_glued_measurements_are_recovered_on_evidence_side() -> None:
    glued = ["datasetswithupto10,000samplesand500features"]
    assert verify_numbers("10,000 samples and 500 features", glued).ok
    assert verify_numbers("500 features", ["datasetswithupto500features"]).ok


def test_model_versions_are_not_measurements() -> None:
    assert verify_numbers(
        "CatBoost 9 and XGBoost 7 were compared on 10,000 samples.",
        ["CatBoost9 and XGB7 on 10,000 samples"],
    ).ok


def test_model_version_skip_does_not_hide_a_real_count() -> None:
    assert not verify_numbers(
        "CatBoost 9 and XGBoost 7 were compared on 10,000 samples.",
        ["CatBoost9 and XGB7 on 9,000 samples"],
    ).ok


def test_small_scale_facts_are_still_checked() -> None:
    assert verify_numbers("共三组，每组 7 分。", ["共三组，每组 7 分。"]).ok
    assert not verify_numbers("共三组，每组 7 分。", ["共两组，每组 6 分。"]).ok
    assert not verify_numbers("The study used 7 groups.", ["The study used 6 groups."]).ok


def test_doi_and_uuid_are_not_measurements() -> None:
    assert verify_numbers("doi:10.1234/abcd", ["doi:10.1234/abcd"]).ok
    assert verify_numbers("8e02236d-053f-4302-8a1d-0e2550afc78f", []).ok


def test_real_unsupported_count_still_fails() -> None:
    assert not verify_numbers("999 samples", ["96 samples"]).ok


def test_idiomatic_shifen_is_not_a_measurement() -> None:
    assert verify_numbers("这一方法十分重要。", []).ok
    assert verify_numbers("这一方法十分重要。", ["研究采用了对照设计。"]).ok


def test_adverbial_shifen_does_not_hide_real_numbers() -> None:
    assert not verify_numbers("这一方法十分重要，共三组。", ["研究采用对照设计。"]).ok


def test_digit_point_scale_is_still_checked() -> None:
    assert verify_numbers("采用 7 分量表。", ["采用 7 分量表。"]).ok
    assert not verify_numbers("采用 7 分量表。", ["采用 5 分量表。"]).ok


def test_shifen_duration_and_fraction_are_checked() -> None:
    assert not verify_numbers("干预持续十分钟。", ["干预持续九分钟。"]).ok
    assert not verify_numbers("该比例为十分之一。", ["该比例为五分之一。"]).ok
    assert verify_numbers("干预持续十分钟。", ["干预持续十分钟。"]).ok


def test_common_adverbial_shifen_is_not_a_measurement() -> None:
    assert verify_numbers("这一方法十分有效。", []).ok
    assert verify_numbers("这一方法十分明确。", []).ok
    assert verify_numbers("这一方法十分重要。", []).ok


def test_real_shifen_quantities_are_still_checked() -> None:
    assert not verify_numbers("干预持续十分钟。", ["干预持续九分钟。"]).ok
    assert not verify_numbers("该比例为十分之一。", ["该比例为五分之一。"]).ok
    assert not verify_numbers("评分十分。", ["评分九分。"]).ok
    assert not verify_numbers("满分十分。", ["满分九分。"]).ok
    assert verify_numbers("评分十分。", ["评分十分。"]).ok
    assert verify_numbers("满分十分。", ["满分十分。"]).ok


def test_score_prefix_with_adverb_shifen_is_clean() -> None:
    assert verify_numbers("评分十分重要。", []).ok
    assert verify_numbers("评分十分有效。", []).ok
    assert verify_numbers("得分十分关键。", []).ok
    assert verify_numbers("总分十分明确。", []).ok


def test_model_version_exemption_requires_no_unit() -> None:
    assert not verify_numbers("BERT 3组。", ["BERT 2组。"]).ok
    assert not verify_numbers("CatBoost 9 participants", ["CatBoost 8 participants"]).ok
    assert verify_numbers("BERT 3组。", ["BERT 3组。"]).ok
    assert not verify_numbers("GPT 9 million tokens.", ["GPT 8 million tokens."]).ok
    assert verify_numbers("GPT 9 million tokens.", ["GPT 9 million tokens."]).ok
    assert verify_numbers(
        "CatBoost 9 and XGBoost 7 were compared on 10,000 samples.",
        ["CatBoost9 and XGB7 on 10,000 samples"],
    ).ok


def test_compound_chinese_numbers_are_checked() -> None:
    assert not verify_numbers("共二十组。", ["共十组。"]).ok
    assert not verify_numbers("共二十一名儿童。", ["共十一名儿童。"]).ok
    assert not verify_numbers("共十五名儿童。", ["共五名儿童。"]).ok
    assert verify_numbers("共二十组。", ["共二十组。"]).ok
    assert verify_numbers("共二十一名儿童。", ["共二十一名儿童。"]).ok
    assert verify_numbers("共十五名儿童。", ["共十五名儿童。"]).ok


def test_unsupported_chinese_number_is_not_silently_verified() -> None:
    report = verify_numbers("共一百组。", ["共一百组。"])
    assert not report.ok
    assert any("无法完整核验" in issue.reason for issue in report.issues)


def test_version_metadata_exemption_requires_no_unit() -> None:
    assert not verify_numbers("Version 9 participants.", ["Version 8 participants."]).ok
    assert not verify_numbers("version 9 million tokens.", ["version 8 million tokens."]).ok
    assert verify_numbers("Version 9 participants.", ["Version 9 participants."]).ok
    assert verify_numbers("version 9 million tokens.", ["version 9 million tokens."]).ok
    assert verify_numbers("Version 9.", []).ok


def test_long_unsupported_chinese_number_is_never_silently_verified() -> None:
    assert not verify_numbers("共一百二十三万四千名儿童。", ["共一名儿童。"]).ok
    report = verify_numbers("共一百二十三万四千名儿童。", ["共一百二十三万四千名儿童。"])
    assert not report.ok
    assert any("无法完整核验" in issue.reason for issue in report.issues)
