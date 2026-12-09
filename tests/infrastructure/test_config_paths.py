"""Configuration storage uses platform defaults or an explicit override."""
from pathlib import Path
from unittest.mock import Mock

import pytest

from omnibci.application.configuration.errors import ConfigProfileValidationError
from omnibci.infrastructure import config_paths
from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository


@pytest.mark.parametrize("override", [None, ""])
def test_platform_default_is_used_without_nonempty_override(tmp_path, monkeypatch, override):
    if override is None:
        monkeypatch.delenv("OMNIBCI_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("OMNIBCI_CONFIG_DIR", override)
    platform_path = tmp_path / "platform-config" / "OmniBCI"
    platform_default = Mock(return_value=platform_path)
    monkeypatch.setattr(config_paths, "user_config_path", platform_default)

    assert config_paths.config_root() == platform_path
    platform_default.assert_called_once_with("OmniBCI", appauthor=False, roaming=False)
    assert not platform_path.exists()


def test_absolute_override_is_resolved_without_creating_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(tmp_path / "unused" / ".." / "config"))

    assert config_paths.config_root() == tmp_path / "config"
    assert list(tmp_path.iterdir()) == []


def test_override_expands_user_directory(monkeypatch):
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", "~/omnibci-config-path-test")

    assert config_paths.config_root() == (Path.home() / "omnibci-config-path-test").resolve()


def test_relative_override_is_rejected(monkeypatch):
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", "relative/config")

    with pytest.raises(ConfigProfileValidationError, match="OMNIBCI_CONFIG_DIR must be an absolute path"):
        config_paths.config_root()


def test_repository_uses_override_and_explicit_root_precedence(tmp_path, monkeypatch):
    override = tmp_path / "shared"
    explicit = tmp_path / "explicit"
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(override))

    assert TomlConfigurationRepository().root == override
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", "invalid-relative-override")
    assert TomlConfigurationRepository(explicit).root == explicit
    assert list(tmp_path.iterdir()) == []


def test_resolve_config_path_converts_portable_relative_path(tmp_path: Path):
    resolved = config_paths.resolve_config_path(
        "fixtures/session/train.cnt",
        base_dir=tmp_path,
    )

    assert resolved == (tmp_path / "fixtures" / "session" / "train.cnt").resolve()


def test_resolve_config_path_preserves_absolute_path(tmp_path: Path):
    absolute = tmp_path / "train.cnt"

    assert config_paths.resolve_config_path(absolute) == absolute.resolve()


def test_resolve_config_path_defaults_relative_paths_to_config_root(tmp_path: Path, monkeypatch):
    config_dir = tmp_path / "config"
    other_cwd = tmp_path / "other-cwd"
    other_cwd.mkdir()
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_dir))
    monkeypatch.chdir(other_cwd)

    assert config_paths.resolve_config_path("recordings/train.cnt") == (
        config_dir / "recordings" / "train.cnt"
    ).resolve()


def test_path_resolution_base_dir_prefers_override_and_rejects_relative(tmp_path: Path, monkeypatch):
    config_dir = tmp_path / "config"
    dev_dir = tmp_path / "dev-project"
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("OMNIBCI_PATH_BASE_DIR", raising=False)
    assert config_paths.path_resolution_base_dir() == config_dir.resolve()

    monkeypatch.setenv("OMNIBCI_PATH_BASE_DIR", "")
    assert config_paths.path_resolution_base_dir() == config_dir.resolve()

    monkeypatch.setenv("OMNIBCI_PATH_BASE_DIR", str(dev_dir))
    assert config_paths.path_resolution_base_dir() == dev_dir.resolve()

    monkeypatch.setenv("OMNIBCI_PATH_BASE_DIR", "relative/dev")
    with pytest.raises(ConfigProfileValidationError, match="OMNIBCI_PATH_BASE_DIR must be an absolute path"):
        config_paths.path_resolution_base_dir()


def test_resolve_schema_paths_recursively_and_preserves_empty_and_omitted(tmp_path: Path):
    base = tmp_path / "node-config"
    absolute = (tmp_path / "abs" / "fixed.bin").resolve()
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "primary_path": {"type": "string", "format": "path"},
            "abs_path": {"type": "string", "format": "path"},
            "optional_empty": {"type": "string", "format": "path", "minLength": 0},
            "omitted_path": {"type": "string", "format": "path"},
            "plain_text": {"type": "string"},
            "nested": {
                "type": "object",
                "properties": {
                    "weights_path": {"type": "string", "format": "path"},
                    "label": {"type": "string"},
                },
            },
            "path_list": {
                "type": "array",
                "items": {"type": "string", "format": "path"},
            },
            "entries": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "asset": {"type": "string", "format": "path"},
                        "note": {"type": "string"},
                    },
                },
            },
        },
    }
    parameters = {
        "primary_path": "recordings/subject.cnt",
        "abs_path": str(absolute),
        "optional_empty": "",
        "plain_text": "recordings/not-a-path",
        "nested": {"weights_path": "models/weights.bin", "label": "models/weights.bin"},
        "path_list": ["data/a.cnt", ""],
        "entries": [{"asset": "assets/cue.png", "note": "assets/cue.png"}],
    }
    snapshot = {
        "primary_path": "recordings/subject.cnt",
        "abs_path": str(absolute),
        "optional_empty": "",
        "plain_text": "recordings/not-a-path",
        "nested": {"weights_path": "models/weights.bin", "label": "models/weights.bin"},
        "path_list": ["data/a.cnt", ""],
        "entries": [{"asset": "assets/cue.png", "note": "assets/cue.png"}],
    }

    resolved = config_paths.resolve_schema_paths(schema, parameters, base_dir=base)

    assert parameters == snapshot
    assert resolved["primary_path"] == str((base / "recordings" / "subject.cnt").resolve())
    assert resolved["abs_path"] == str(absolute)
    assert resolved["optional_empty"] == ""
    assert "omitted_path" not in resolved
    assert resolved["plain_text"] == "recordings/not-a-path"
    assert resolved["nested"] == {
        "weights_path": str((base / "models" / "weights.bin").resolve()),
        "label": "models/weights.bin",
    }
    assert resolved["path_list"] == [str((base / "data" / "a.cnt").resolve()), ""]
    assert resolved["entries"] == [
        {"asset": str((base / "assets" / "cue.png").resolve()), "note": "assets/cue.png"},
    ]


@pytest.mark.parametrize("parameters", [
    {"primary_path": "   "},
    {"nested": {"weights_path": " \t\n "}},
    {"path_list": ["ok.cnt", "   "]},
])
def test_resolve_schema_paths_rejects_whitespace_only_at_any_depth(tmp_path: Path, parameters):
    schema = {
        "type": "object",
        "properties": {
            "primary_path": {"type": "string", "format": "path"},
            "nested": {
                "type": "object",
                "properties": {"weights_path": {"type": "string", "format": "path"}},
            },
            "path_list": {"type": "array", "items": {"type": "string", "format": "path"}},
        },
    }
    with pytest.raises(ValueError, match="whitespace-only"):
        config_paths.resolve_schema_paths(schema, parameters, base_dir=tmp_path)
