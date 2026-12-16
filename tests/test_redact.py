from __future__ import annotations

import time

import pytest

from seekrelay import PIIGuard

from .test_pii import HOSTILE_INPUTS

CASES = [
    (
        "email-and-phone",
        "Write to info@example.com or call +380 44 123 4567.",
        "Write to [EMAIL] or call [PHONE].",
    ),
    ("card", "Card 4111 1111 1111 1111 exp 12/27, cvv 123", "Card [CARD] exp 12/27, cvv 123"),
    ("iban-groups", "IBAN: UA21 3223 1300 0002 6007 2335 6600 1 ok", "IBAN: [IBAN] ok"),
    ("iban-compact", "compact UA213223130000026007233566001 end", "compact [IBAN] end"),
    (
        "tax-id",
        "\u0406\u041f\u041d 3184710691 \u0442\u0443\u0442",
        "\u0406\u041f\u041d [TAX_ID] \u0442\u0443\u0442",
    ),
    (
        "tokens",
        "token tvly-abcdefghijklmnop1234 and ghp_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa end",
        "token [SECRET] and [SECRET] end",
    ),
    ("password-value", "DB_PASSWORD=Hunter2!xyz; next", "DB_PASSWORD=[SECRET]; next"),
    (
        "private-key",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA1234567890abcdef\nxxxx\n"
        "-----END RSA PRIVATE KEY-----\nafter",
        "[SECRET]\nafter",
    ),
    (
        "bracketed",
        "mail: info [at] example.com, ivan(dot)petrenko[at]ukr.net.",
        "mail: [EMAIL], [EMAIL].",
    ),
    ("invisible", "in\u200bfo@exa\u200bmple.com", "[EMAIL]"),
    (
        "not-addresses",
        "logo@2x.png and git@github.com:x and @handle",
        "logo@2x.png and git@github.com:x and @handle",
    ),
    ("versions", "python 3.12.1 and 3.13", "python 3.12.1 and 3.13"),
    ("sharp-s", "Stra\xdfe UA21 3223 1300 0002 6007 2335 6600 1", "Stra\xdfe [IBAN]"),
    ("mailto", "[Email us](mailto:info@x.com?subject=Hi)", "[Email us](mailto:[EMAIL]?subject=Hi)"),
    ("url-password", "https://user:Passw0rd1@host.com/", "https://user:[SECRET]/"),
    ("newlines-kept", "line one\r\nmail a@b.co\n\tend", "line one\nmail [EMAIL]\n\tend"),
    ("nothing", "no personal data here", "no personal data here"),
]
NO_PHONES = "call +380 44 123 4567, mail [EMAIL]"

LABELS = ["[EMAIL]", "[CARD]", "[IBAN]", "[PHONE]", "[TAX_ID]", "[SECRET]"]

SKIP_SCAN_IDS = {"not-addresses", "versions", "nothing"}


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_redact(case: tuple[str, str, str]) -> None:
    assert PIIGuard(detect_phones=True).redact(case[1]) == case[2]


def test_phones_only_with_detect_phones() -> None:
    assert PIIGuard().redact("call +380 44 123 4567, mail a@b.co") == NO_PHONES


def test_switched_off_kinds_stay() -> None:
    assert PIIGuard(detect_emails=False).redact("a@b.co") == "a@b.co"
    assert PIIGuard(detect_cards=False).redact("4111 1111 1111 1111") == "4111 1111 1111 1111"


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_redact_is_idempotent(case: tuple[str, str, str]) -> None:
    g = PIIGuard(detect_phones=True)
    once = g.redact(case[1])
    assert g.redact(once) == once


def test_labels_are_not_found_again() -> None:
    for label in LABELS:
        assert PIIGuard(detect_phones=True).redact(label) == label


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_scan_finds_nothing_after_redact(case: tuple[str, str, str]) -> None:
    if case[0] in SKIP_SCAN_IDS:
        pytest.skip("no PII in this case")
    g = PIIGuard(detect_phones=True)
    assert g.scan(g.redact(case[1])) == []


@pytest.mark.parametrize("text", list(HOSTILE_INPUTS.values()), ids=list(HOSTILE_INPUTS))
def test_hostile_input_stays_fast(text: str) -> None:
    g = PIIGuard(detect_phones=True)
    started = time.perf_counter()
    g.redact(text)
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Numbers in a web address are ids, dates and file names.
        (
            "[Report](https://ex.example/news/2024-01-15-123456) and https://w.example/web/20120509123456/x",
            "[Report](https://ex.example/news/2024-01-15-123456) and https://w.example/web/20120509123456/x",
        ),
        ("ISBN 978-0-19-512345-6, ISBN: 0-19-512345-X, ISSN 1234-5678", None),
        ("Notes 1 2 3 4 5 6 7 8 9 10 11 12", None),
        ("May 19 20 21 22 23 24 25 26 27 28", None),
        # A phone in the text next to them is still masked, as is a phone link.
        (
            "https://ex.example/1234567890 call +380 44 123 4567",
            "https://ex.example/1234567890 call [PHONE]",
        ),
        ("[Call](tel:+380441234567)", "[Call](tel:[PHONE])"),
        ("8 800 555 35 35 or 01 23 45 67 89", "[PHONE] or [PHONE]"),
        # Cards in a page: in one piece or in groups of four.
        ("4111 1111 1111 1111 and 4111111111111111", "[CARD] and [CARD]"),
    ],
)
def test_numbers_that_only_look_like_personal_data_stay(text: str, expected: str | None) -> None:
    assert PIIGuard(detect_phones=True).redact(text) == (text if expected is None else expected)


def test_a_query_is_still_checked_for_spaced_out_card_digits() -> None:
    spaced = "4 1 1 1 1 1 1 1 1 1 1 1 1 1 1 1"
    assert PIIGuard().scan(spaced) == ["payment_card"]
    assert PIIGuard().redact(spaced) == spaced  # in a page such a run is a list of numbers
