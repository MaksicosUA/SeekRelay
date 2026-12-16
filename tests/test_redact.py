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
