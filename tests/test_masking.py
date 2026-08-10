"""PII masking is the public-repo safety net — test it hard."""

from shared.logging import mask_payload, mask_pii


def test_dob_masked():
    assert mask_pii("born 1985-03-12, ok?") == "born 1985-**-**, ok?"


def test_any_iso_date_masked():
    assert mask_pii("first payment 2026-09-01") == "first payment 2026-**-**"


def test_account_digit_runs_keep_last4():
    assert mask_pii("account 12344821") == "account ***4821"
    assert mask_pii("last4 is 4821") == "last4 is ***4821"


def test_short_digit_runs_untouched():
    assert mask_pii("pay $400 in 3 months") == "pay $400 in 3 months"


def test_masking_is_idempotent():
    once = mask_pii("dob 1985-03-12 acct 4821")
    assert mask_pii(once) == once
    assert once == "dob 1985-**-** acct ***4821"


def test_masked_date_year_not_remasked():
    assert mask_pii("1985-**-**") == "1985-**-**"


def test_payload_masked_recursively():
    payload = {
        "args": {"dob": "1990-11-02", "last4": "7310"},
        "list": ["account 99997310", 42, 2400.0],
    }
    masked = mask_payload(payload)
    assert masked["args"]["dob"] == "1990-**-**"
    assert masked["args"]["last4"] == "***7310"
    assert masked["list"][0] == "account ***7310"
    assert masked["list"][1] == 42 and masked["list"][2] == 2400.0


def test_slash_and_dot_dates_masked():
    assert mask_pii("born 03/12/1985") == "born 1985-**-**"
    assert mask_pii("born 12.03.1985") == "born 1985-**-**"
    assert mask_pii("born 1985/03/12") == "born 1985-**-**"


def test_month_name_dates_masked():
    assert mask_pii("born March 12, 1985") == "born 1985-**-**"
    assert mask_pii("born March 12th 1985") == "born 1985-**-**"
    assert mask_pii("born 12 March 1985") == "born 1985-**-**"
    assert mask_pii("my birthday is March 12") == "my birthday is **-**"


def test_separated_digit_runs_masked():
    assert mask_pii("digits 4 8 2 1 ok") == "digits *** ok"
    assert mask_pii("digits 4-8-2-1 ok") == "digits *** ok"
    assert mask_pii("account 48-21") == "account ***"
    assert mask_pii("account 48 21") == "account ***"


def test_dict_keys_masked():
    masked = mask_payload({"dob 1985-03-12": "x"})
    assert list(masked) == ["dob 1985-**-**"]


def test_sensitive_numeric_values_masked_but_metrics_kept():
    masked = mask_payload({"account_last4": 4821, "latency_ms": 1234.5, "tokens": 4821})
    assert masked["account_last4"] == "***"
    assert masked["latency_ms"] == 1234.5
    assert masked["tokens"] == 4821  # non-PII key: metrics stay exact
