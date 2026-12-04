import pytest

from roh.config import ConfigError, load_settings


def test_the_shipped_configuration_loads(settings):
    assert settings.institution.name == "Harrowfield Institute of Technology"
    assert len(settings.institution.affiliation_names) == 9
    assert [d.name for d in settings.departments][:2] == ["Civil Engineering", "Computing"]
    assert settings.openalex.snapshot == "s3://openalex/data/jsonl/works"
    assert settings.crossref.api_base == "https://api.crossref.org"
    assert settings.linkage.accept == 0.90


def test_env_values_and_defaults(tmp_path, monkeypatch):
    path = tmp_path / "c.yaml"
    path.write_text(
        "institution: {name: X, ror_ids: [https://ror.org/0abcdef00]}\n"
        "sources: {crossref: {api_base: 'https://api.test/'}}\n"
        "storage: {database_url: 'env:ROH_TEST_DB', work_dir: 'env:ROH_TEST_DIR'}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("ROH_TEST_DB", "postgresql://localhost/x")
    monkeypatch.delenv("ROH_TEST_DIR", raising=False)
    settings = load_settings(path)
    assert settings.database_url == "postgresql://localhost/x"
    assert str(settings.work_dir) == "state"
    assert settings.crossref.api_base == "https://api.test"
    assert settings.repository.endpoint is None


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("institution: {}", "institution.name"),
        ("institution: {name: X}", "at least one"),
        ("institution: {name: X, ror_ids: oops}", "list of strings"),
        ("institution: {name: X, ror_ids: [a]}\nlinkage: {accept: 0.5, review: 0.8}", "thresholds"),
        ("institution: {name: X, ror_ids: [a]}\ndepartments: [{match: [a]}]", "needs a name"),
        ("- just a list", "mapping"),
    ],
)
def test_invalid_configuration(tmp_path, text, message):
    path = tmp_path / "c.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ConfigError, match=message):
        load_settings(path)


def test_missing_file(tmp_path):
    with pytest.raises(ConfigError, match="not found"):
        load_settings(tmp_path / "nope.yaml")
