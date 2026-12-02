from datetime import date

from partly.pipeline.normalize import (
    address_key, name_key, normalize_phone, parse_baths, parse_beds, parse_date, parse_money,
    parse_money_range, split_unit,
)


def test_money():
    assert parse_money("$1,900.00") == 1900
    assert parse_money("$475") == 475
    assert parse_money("n/a") is None
    assert parse_money_range("$475.00 - $1,900.00") == (475, 1900)
    assert parse_money_range("$380.00") == (380, 380)
    assert parse_money_range("") == (None, None)


def test_beds_baths():
    assert parse_beds("3 beds") == 3
    assert parse_beds("Studio") == 0
    assert parse_baths("2 full, 1 half baths") == 2.5
    assert parse_baths("1 full, 0 half") == 1
    assert parse_baths("3.5 Bath") == 3.5


def test_dates():
    assert parse_date("08-01-2027") == date(2027, 8, 1)
    assert parse_date("Available August 2027") == date(2027, 8, 1)
    assert parse_date("Not Available") is None
    assert parse_date("Now") is None


def test_split_unit():
    assert split_unit("130 E Woodruff Ave Apt 1C ~ Renovated") == ("130 E Woodruff Ave", "1C")
    assert split_unit("2233 Neil Avenue Unit I") == ("2233 Neil Avenue", "I")
    assert split_unit("45 Saint Botolph St #G") == ("45 Saint Botolph St", "G")
    assert split_unit("2240 NEIL AVENUE") == ("2240 NEIL AVENUE", None)
    assert split_unit("198 East 16th Avenue C2") == ("198 East 16th Avenue", "C2")
    assert split_unit("12 W 9th Ave B10") == ("12 W 9th Ave", "B10")
    assert split_unit("1695 North Fourth Street") == ("1695 North Fourth Street", None)
    assert split_unit("100 Main St W") == ("100 Main St W", None)
    assert split_unit("40 E Lane Ave 1BR") == ("40 E Lane Ave 1BR", None)


def test_address_key_equivalence():
    assert address_key("27 East Patterson Avenue", None) == address_key("27 E. Patterson Ave", None)
    assert address_key("2233 Neil Avenue", "I") == address_key("2233 NEIL AVE", "i")
    assert address_key("2233 Neil Avenue", "I") != address_key("2233 Neil Avenue", "E")


def test_names_and_phones():
    assert name_key("S&G Properties, LLC") == name_key("S and G Properties")
    assert normalize_phone("Local: 614-395-1993") == "614-395-1993"
    assert normalize_phone("+1 (614) 291 8000") == "614-291-8000"
    assert normalize_phone("123") is None


def test_unit_keywords_must_be_whole_words():
    # Regression: "Stewart" was split as street "55 E" + unit "WART".
    assert split_unit("55 E Stewart Ave") == ("55 E Stewart Ave", None)
    assert split_unit("100 Steelwood Rd") == ("100 Steelwood Rd", None)
    assert split_unit("12 Unity Ave") == ("12 Unity Ave", None)
    assert split_unit("9 Roomsford Ln") == ("9 Roomsford Ln", None)
    assert split_unit("9 Aptos Way") == ("9 Aptos Way", None)
    # Real unit keywords still work, including with punctuation.
    assert split_unit("55 E Stewart Ave Apt. 2") == ("55 E Stewart Ave", "2")
    assert split_unit("100 Steelwood Rd Ste 300") == ("100 Steelwood Rd", "300")
    assert split_unit("12 Unity Ave Unit B") == ("12 Unity Ave", "B")


def test_placeholder_names():
    from partly.pipeline.normalize import is_placeholder_name

    for name in ["*Landlord Not Listed", "Landlord not listed", "Not provided", "Unknown", "N/A", "na",
                 "  ", "", None, "---", "*anything the portal marks", "Owner not available"]:
        assert is_placeholder_name(name), name
    for name in ["S&G Properties", "Unknown Properties LLC", "N/A Rentals Co", "Not Listed Realty Group",
                 "Pella Company", "Nate's Properties"]:
        assert not is_placeholder_name(name), name
