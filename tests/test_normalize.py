import pytest

from roh.normalize import (
    blocking_tokens,
    content_hash,
    find_doi,
    fold,
    language_code,
    normalize_doi,
    openalex_id,
    ror_id,
    surname_key,
    title_key,
    tokens,
)


@pytest.mark.parametrize(
    "value",
    [
        "10.5555/HIT-J.2024.001",
        "https://doi.org/10.5555/hit-j.2024.001",
        "http://dx.doi.org/10.5555/hit-j.2024.001",
        "doi:10.5555/hit-j.2024.001",
        "DOI: 10.5555/hit-j.2024.001",
        "info:doi/10.5555/hit-j.2024.001",
        "urn:doi:10.5555/hit-j.2024.001",
        "https://doi.org/10.5555%2Fhit-j.2024.001",
        "  10.5555/hit-j.2024.001  ",
    ],
)
def test_normalize_doi_accepts_the_forms_sources_use(value):
    assert normalize_doi(value) == "10.5555/hit-j.2024.001"


@pytest.mark.parametrize(
    "value", [None, "", "not a doi", "10.12/too-short-prefix", "https://example.test/x"]
)
def test_normalize_doi_rejects_non_dois(value):
    assert normalize_doi(value) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://doi.org/10.5555/abc.1.", "10.5555/abc.1"),
        ("info:eu-repo/semantics/altIdentifier/doi/10.5555/abc.2", "10.5555/abc.2"),
        ("(see 10.5555/abc.3)", "10.5555/abc.3"),
        (
            "10.1002/(SICI)1097-4636(199706)35:4<417::AID-JBM2>3.0.CO;2-H",
            "10.1002/(sici)1097-4636(199706)35:4<417::aid-jbm2>3.0.co;2-h",
        ),
        ("<https://doi.org/10.5555/abc.4>", "10.5555/abc.4"),
        ("10.5555/abc(2024)", "10.5555/abc(2024)"),
        ("no identifier here", None),
    ],
)
def test_find_doi_in_free_text(text, expected):
    assert find_doi(text) == expected


def test_fold_removes_latin_accents_markup_and_punctuation():
    assert fold("Über die <i>Stabilität</i> von Perowskit-Solarzellen!") == (
        "uber die stabilitat von perowskit solarzellen"
    )
    assert fold("Søren Łukasz Æsir straße") == "soren lukasz aesir strasse"
    assert fold("Crème &amp; brûlée") == "creme brulee"


def test_strip_markup_keeps_words_whole():
    from roh.normalize import strip_markup

    assert strip_markup("Über <i>Perowskit</i>-Solarzellen") == "Über Perowskit-Solarzellen"
    assert strip_markup("H<sub>2</sub>O &amp; CO<jats:sub>2</jats:sub>") == "H2O & CO2"
    assert strip_markup("Title<jats:p>Body</jats:p>") == "Title Body"
    assert strip_markup(None) == ""


def test_fold_keeps_japanese_voicing_marks_and_unifies_widths():
    # ガ and カ are different words in Japanese; the voicing mark must stay.
    assert fold("ガラス") != fold("カラス")
    # Half-width katakana and full-width ASCII are normalised (NFKC).
    assert fold("ｺﾝｸﾘｰﾄ") == fold("コンクリート")
    assert fold("ＡＢＣ　１２３") == "abc 123"


def test_fold_cyrillic_short_i_folds_like_other_accents():
    assert fold("Моделирование морозного пучения") == "моделирование морозного пучения"
    assert fold("Кафедра строительства, Харроуфилдский") == "кафедра строительства харроуфилдскии"


def test_tokens_split_cjk_runs_into_bigrams():
    assert tokens(title_key("城市更新")) == ["城市", "市更", "更新"]
    assert tokens(title_key("再生骨材コンクリート")) == [
        "再生",
        "生骨",
        "骨材",
        "材コ",
        "コン",
        "ンク",
        "クリ",
        "リー",
        "ート",
    ]
    assert tokens(title_key("BIM导入")) == ["bim", "导入"]
    assert tokens(title_key("the the a")) == ["the", "a"]


def test_blocking_tokens_prefer_long_informative_words():
    title = tokens(title_key("A study of the corrosion of steel in 2024"))
    assert blocking_tokens(title) == ["corrosion", "steel", "study"]
    assert blocking_tokens(tokens(title_key("城市更新"))) == ["城市", "市更", "更新"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Author 4, Test", "author 4"),
        ("Test Author 4", "author 4"),
        ("Jane Q. Doe", "doe"),
        ("John Smith Jr.", "smith"),
        ("Chandra Nair III", "nair"),
        ("Müller, Jörg", "muller"),
        ("山田太郎", "山田太郎"),
        ("", None),
        (None, None),
    ],
)
def test_surname_key(name, expected):
    assert surname_key(name) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("en", "en"),
        ("en-GB", "en"),
        ("EN_us", "en"),
        ("eng", "en"),
        ("jpn", "ja"),
        ("ger", "de"),
        ("zho", "zh"),
        ("fre", "fr"),
        ("xyz", None),
        ("", None),
        (None, None),
    ],
)
def test_language_code(value, expected):
    assert language_code(value) == expected


def test_identifiers():
    assert ror_id("https://ror.org/0harrow00/") == "0harrow00"
    assert ror_id("0HARROW00") == "0harrow00"
    assert openalex_id("https://openalex.org/i9000000001") == "I9000000001"
    assert openalex_id("W1") == "W1"


def test_content_hash_ignores_key_order():
    assert content_hash({"a": 1, "b": [1, 2]}) == content_hash({"b": [1, 2], "a": 1})
    assert content_hash({"a": 1}) != content_hash({"a": 2})
