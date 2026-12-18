import pytest

from argus.settings import Settings


def test_env_prefix_and_module_list(monkeypatch, tmp_path):
    monkeypatch.setenv("ARGUS_SCRATCH_DIR", str(tmp_path))
    monkeypatch.setenv("ARGUS_ENABLED_MODULES", '["file_export"]')
    s = Settings()
    assert s.scratch_dir == tmp_path and s.enabled_modules == frozenset({"file_export"})


def test_secret_read_by_name_and_masked(tmp_path):
    value = "opaque-value-1"
    (tmp_path / "src-1-token").write_text(value + "\n", encoding="utf-8")
    s = Settings(secrets_dir=tmp_path)
    secret = s.read_secret("src-1-token")
    assert secret.get_secret_value() == value
    assert value not in repr(secret) and value not in repr(s)


@pytest.mark.parametrize("name", ["../x", "a/b", ".hidden", ""])
def test_secret_names_cannot_escape_secrets_dir(tmp_path, name):
    with pytest.raises(ValueError):
        Settings(secrets_dir=tmp_path).read_secret(name)


def test_missing_secret_raises_without_value(tmp_path):
    with pytest.raises(FileNotFoundError):
        Settings(secrets_dir=tmp_path).read_secret("absent-1")


def test_frameworks_dir_is_a_mount_setting(monkeypatch, tmp_path):
    assert Settings().frameworks_dir.as_posix() == "/var/argus/frameworks"
    monkeypatch.setenv("ARGUS_FRAMEWORKS_DIR", str(tmp_path))
    assert Settings().frameworks_dir == tmp_path
