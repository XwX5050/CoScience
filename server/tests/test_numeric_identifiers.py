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
