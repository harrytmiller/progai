import pytest

from booking_system.validation import (ValidationError, from_minutes, parse_date,
                                       parse_int, parse_time, to_minutes, validate_email,
                                       validate_password, validate_reason,
                                       validate_university_id)


@pytest.mark.parametrize("good", ["a@b.co", "First.Last@uni.ac.uk"])
def test_valid_emails_are_lowercased(good):
    assert validate_email(good) == good.lower()


@pytest.mark.parametrize("bad", ["", "no-at-sign", "a@b", "a b@c.com"])
def test_invalid_emails_rejected(bad):
    with pytest.raises(ValidationError):
        validate_email(bad)


def test_university_id_must_be_seven_digits():
    assert validate_university_id(" 1234567 ") == "1234567"
    for bad in ["123456", "12345678", "u123456", ""]:
        with pytest.raises(ValidationError):
            validate_university_id(bad)


def test_password_rules():
    assert validate_password("Campus-Booking-2026")
    for bad in ["short1", "allletters", "1234567890", "password1234", "abcdefg1"]:
        with pytest.raises(ValidationError):
            validate_password(bad)


def test_password_cannot_contain_your_name_or_email():
    with pytest.raises(ValidationError, match="name or email"):
        validate_password("aliceinwonder99", email="alice@uni.ac.uk")
    with pytest.raises(ValidationError, match="name or email"):
        validate_password("Hughes-2026-room", full_name="Mark Hughes")


def test_time_parsing_and_conversion():
    assert parse_time("09:30") == "09:30"
    assert to_minutes("09:30") == 570
    assert from_minutes(570) == "09:30"
    for bad in ["9:30", "24:00", "12:60", "noon"]:
        with pytest.raises(ValidationError):
            parse_time(bad)


def test_date_parsing():
    assert parse_date("2026-11-19").isoformat() == "2026-11-19"
    with pytest.raises(ValidationError):
        parse_date("19/11/2026")


def test_int_bounds():
    assert parse_int("5", "People", 1, 10) == 5
    with pytest.raises(ValidationError):
        parse_int("0", "People", 1)
    with pytest.raises(ValidationError):
        parse_int("abc", "People")


def test_reason_must_come_from_list():
    assert validate_reason("Individual study")
    with pytest.raises(ValidationError):
        validate_reason("Party")
