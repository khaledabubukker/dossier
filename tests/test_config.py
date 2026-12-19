import pytest

from dossier.config import ConfigError, load_settings


def test_dotted_access(settings):
    assert settings.get("app.name")
    assert settings.get("nope.missing", "fallback") == "fallback"


def test_autonomy_must_be_safe(tmp_path):
    import yaml

    from dossier.config import REPO_ROOT
    raw = yaml.safe_load((REPO_ROOT / "config" / "settings.yaml").read_text())
    raw["domain"]["autonomy"] = "autonomous"
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="autonom"):
        load_settings(bad)


def test_secret_values_in_config_are_rejected(tmp_path):
    import yaml

    from dossier.config import REPO_ROOT
    raw = yaml.safe_load((REPO_ROOT / "config" / "settings.yaml").read_text())
    raw["secrets"] = ["OPENAI_API_KEY=sk-live-oops"]
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump(raw))
    with pytest.raises(ConfigError, match="NAMES only"):
        load_settings(bad)


def test_secrets_are_read_from_env_not_yaml(settings, monkeypatch):
    monkeypatch.setenv("SOME_KEY", "value-from-env")
    assert settings.secret("SOME_KEY") == "value-from-env"
    assert settings.secret("UNSET_KEY_XYZ") is None
