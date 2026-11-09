from intake.names import account_numbers_compatible, compare_person, normalize_date, normalize_org, parse_person


def test_parse_variants_and_ocr_suffix():
    expected = parse_person("John D. Smith III")
    for variant in ["SMITH III, JOHN D.", "John D Smith Ill", "JOHN D SMITH III"]:
        assert parse_person(variant) == expected


def test_missing_suffix_is_only_compatible():
    verdict, notes = compare_person(parse_person("JOHN D.SMITH"), parse_person("John D. Smith III"))
    assert verdict == "compatible" and any("suffix" in n for n in notes)


def test_different_suffix_or_middle_is_incompatible():
    assert compare_person(parse_person("John D Smith Jr"), parse_person("John D Smith III"))[0] == "incompatible"
    assert compare_person(parse_person("John A Smith"), parse_person("John D Smith"))[0] == "incompatible"
    assert compare_person(parse_person("Jordan A Smith"), parse_person("Jane S Smith"))[0] == "incompatible"


def test_masked_account_numbers():
    assert account_numbers_compatible("XXX-XX000-2", "222-00000-2")
    assert not account_numbers_compatible("XXX-XX000-2", "XXX-XX000-3")
    assert not account_numbers_compatible("1T 19511 39", "4T 19521 39")
    assert not account_numbers_compatible("XXXX", "1234")


def test_org_normalisation_strips_registration_noise():
    assert normalize_org("SMITH CHILDREN IRREV TR DTD 12/19/2014 JORDAN A SMITH TTEE")[0] == \
        normalize_org("The Smith Children Irrevocable Trust")[0]
    assert normalize_org("Smith Investment Company, LP")[1] == "LP"


def test_dates():
    assert normalize_date("April 12, 2019") == "2019-04-12"
    assert normalize_date("12/19/2014") == "2014-12-19"
    assert normalize_date("garbage") is None
