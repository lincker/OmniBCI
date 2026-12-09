"""Configuration schemas are static package data and are checked before execution."""
import json

import pytest
from tests.plugin_configuration_helpers import output_payload_files
import tomlkit

from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.plugin_management.schema import PluginSchemaError, validate_parameters
from omnibci.infrastructure.plugin_management.loader import PluginLoader, PluginLoadError
from omnibci.infrastructure.plugin_management.catalog import (
    PluginCatalog, PluginRoot, vendor_plugins_dir,
)
from omnibci.infrastructure.plugin_management.manifest import PluginManifestError
from omnibci.domain.ports.effector import ActionCommand
from omnibci.sdk import Effector, Prediction


SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"gain": {"type": "number", "minimum": 0, "default": 1}},
    "required": ["gain"],
}


def package(tmp_path, **configuration):
    manifest = {"manifest_version": 1, "package": {
        "id": "example", "publisher": "test", "version": "1", "api_version": "1",
    }, "contributions": [{
        "id": "output", "kind": "effector", "entrypoint": "output:Output",
        "configuration": configuration or {"schema": "default.schema.json", "schema_version": 1},
    }]}
    for name, contents in output_payload_files(manifest).items():
        (tmp_path / name).write_text(contents)
    (tmp_path / "manifest.toml").write_text(tomlkit.dumps(manifest), encoding="utf-8")
    (tmp_path / "default.schema.json").write_text(json.dumps(SCHEMA), encoding="utf-8")
    return PluginCatalog({"effector": lambda: [PluginRoot(tmp_path, "user", 0)]})


def test_all_builtins_own_valid_defaults_for_their_required_parameters():
    catalog = PluginCatalog({"effector": lambda: [PluginRoot(vendor_plugins_dir(), "builtin", 100)]})
    count = 0
    for kind in ("acquisition", "decoder", "filter", "epoch_detector", "effector", "paradigm", "trigger"):
        for plugin in catalog.list_contributions(kind):
            assert plugin.configuration_version == 1
            values = validate_parameters(plugin.configuration_schema, {})
            assert set(plugin.configuration_schema.get("required", [])) <= set(values)
            assert set(values) <= set(plugin.configuration_schema["properties"])
            count += 1
    assert count == 13


@pytest.mark.parametrize("alias", ["file_reader", "neuroscan_curry8_reader"])
def test_observed_sources_preserve_optional_expectations_without_an_invented_baseline(alias):
    catalog = PluginCatalog({"effector": lambda: [PluginRoot(vendor_plugins_dir(), "builtin", 100)]})
    schema = catalog.resolve_selection("acquisition", PluginSelection(f"omnibci.{alias}", "default", "0.1.0")).configuration_schema
    defaults = validate_parameters(schema, {})
    assert not {"sample_rate", "channel_count"} & defaults.keys()
    saved = validate_parameters(schema, {"sample_rate": 500, "channel_count": 33})
    assert saved["sample_rate"] == 500
    assert saved["channel_count"] == 33


def test_scan45_retains_required_stream_dimensions_and_defaults():
    catalog = PluginCatalog({"effector": lambda: [PluginRoot(vendor_plugins_dir(), "builtin", 100)]})
    schema = catalog.resolve_selection("acquisition", PluginSelection("omnibci.neuroscan_scan45_reader", "default", "0.1.0")).configuration_schema
    assert {"sample_rate", "channel_count"} <= set(schema["required"])
    defaults = validate_parameters(schema, {})
    assert defaults["sample_rate"] == 1000
    assert defaults["channel_count"] == 10


def test_curry8_labels_are_optional_and_preserve_all_native_rows():
    schema = PluginCatalog().resolve_selection("acquisition", PluginSelection("omnibci.neuroscan_curry8_reader", "default", "0.1.0")).configuration_schema
    assert "channel_labels" not in validate_parameters(schema, {})
    labels = ["PZ", "PO5", "PO3", "POZ", "PO4", "PO6", "O1", "OZ", "O2", "Trigger"]
    assert validate_parameters(schema, {"channel_count": 10, "channel_labels": labels})["channel_labels"] == labels
    assert validate_parameters(schema, {"channel_labels": ["", "OZ", "OZ", "Trigger"]})["channel_labels"] == [
        "", "OZ", "OZ", "Trigger",
    ]


@pytest.mark.parametrize("labels", ["OZ,Trigger", None, ["OZ", 1], [True, "Trigger"]])
def test_curry8_labels_require_an_array_of_strings(labels):
    schema = PluginCatalog().resolve_selection("acquisition", PluginSelection("omnibci.neuroscan_curry8_reader", "default", "0.1.0")).configuration_schema
    with pytest.raises(PluginSchemaError, match="channel_labels.*must be"):
        validate_parameters(schema, {"channel_labels": labels})


@pytest.mark.parametrize("alias", ["file_reader", "neuroscan_curry8_reader", "neuroscan_scan45_reader"])
def test_acquisition_schemas_use_channel_count_and_reject_the_old_parameter(alias):
    schema = PluginCatalog().resolve_selection("acquisition", PluginSelection(f"omnibci.{alias}", "default", "0.1.0")).configuration_schema
    assert "channel_count" in schema["properties"]
    assert "channel_number" not in schema["properties"]
    assert validate_parameters(schema, {"channel_count": 33})["channel_count"] == 33
    with pytest.raises(PluginSchemaError, match="channel_number"):
        validate_parameters(schema, {"channel_number": 33})


@pytest.mark.parametrize("configuration", [
    {"schema": "../outside.json", "schema_version": 1},
    {"schema": "/outside.json", "schema_version": 1},
    {"schema": "C:\\outside.json", "schema_version": 1},
    {"schema": "missing.json", "schema_version": 1},
    {"schema": "default.schema.json", "schema_version": True},
    {"schema": "default.schema.json"},
])
def test_invalid_schema_declaration_blocks_package(tmp_path, configuration):
    catalog = package(tmp_path, **configuration)
    with pytest.raises(PluginManifestError, match="configuration"):
        catalog.resolve_selection("effector", PluginSelection("test.example", "output", "1"))


@pytest.mark.parametrize("content", [
    '{"type":"object","type":"object"}',
    '{"type":"object","additionalProperties":false,"$ref":"https://example.com"}',
    '{"type":"number"}', '{"type":',
])
def test_malformed_schema_blocks_package(tmp_path, content):
    catalog = package(tmp_path)
    (tmp_path / "default.schema.json").write_text(content, encoding="utf-8")
    with pytest.raises(PluginManifestError, match="configuration"):
        catalog.resolve_selection("effector", PluginSelection("test.example", "output", "1"))


def test_schema_symlink_is_rejected(tmp_path):
    catalog = package(tmp_path)
    schema = tmp_path / "default.schema.json"
    schema.rename(tmp_path / "real.json")
    schema.symlink_to(tmp_path / "real.json")
    with pytest.raises(PluginManifestError, match="symlinks"):
        catalog.resolve_selection("effector", PluginSelection("test.example", "output", "1"))


def test_invalid_parameters_fail_before_plugin_code_runs(tmp_path, monkeypatch):
    selected = package(tmp_path).resolve_selection("effector", PluginSelection("test.example", "output", "1"))
    monkeypatch.setattr(PluginLoader, "load_entrypoint", lambda *a: pytest.fail("imported"))
    with pytest.raises(PluginLoadError, match="gain"):
        PluginLoader.instantiate(selected, Effector, parameters={"gain": True})


TRIAL_SCHEMA = {
    "type": "object",
    "properties": {"event_id": {"type": "integer", "minimum": 0, "maximum": 40}},
    "required": ["event_id"],
    "additionalProperties": False,
}


def _payload_binding(slot, kind, alias):
    from omnibci.application.configuration.models import ProfileBinding
    from omnibci.domain.target_mapping import TargetMapping
    from tests.plugin_configuration_helpers import builtin_selection

    descriptor = PluginCatalog().resolve_selection(kind, builtin_selection(kind, alias))
    return ProfileBinding(
        slot, kind, None, descriptor.selection, {},
        target_mapping=TargetMapping() if kind == "effector" else None,
    ).to_dict()


def _parse_trial_package(tmp_path, kind, trial_schema):
    from omnibci.infrastructure.plugin_management.manifest import parse_manifest
    from tests.infrastructure.test_package_installer import _manifest

    document = _manifest()
    contribution = document["contributions"][0]
    contribution["kind"] = kind
    if trial_schema is not None:
        contribution["trial_schema"] = trial_schema
    if kind == "effector":
        contribution["actions"] = [{"action_id": "run", "label": "Run"}]
    return parse_manifest(document, tmp_path, source="user", precedence=0, host_version="1.0.0")


def test_paradigm_trial_schema_path_is_static_local_role_declaration(tmp_path):
    (tmp_path / "trial.json").write_text(json.dumps(TRIAL_SCHEMA))
    (tmp_path / "driver.py").write_text("raise AssertionError('Static validation imported code')\n")
    descriptor, = _parse_trial_package(tmp_path, "paradigm", "trial.json")
    assert descriptor.trial_schema == TRIAL_SCHEMA


@pytest.mark.parametrize("declaration", [None, "", 1, {"trial": "trial.json"}])
def test_paradigm_requires_a_string_trial_schema_declaration(tmp_path, declaration):
    (tmp_path / "trial.json").write_text(json.dumps(TRIAL_SCHEMA))
    with pytest.raises(PluginManifestError, match="trial_schema"):
        _parse_trial_package(tmp_path, "paradigm", declaration)


def test_trial_schema_rejects_path_format(tmp_path):
    bad_trial = {
        "type": "object",
        "properties": {"cue_file": {"type": "string", "format": "path"}},
        "additionalProperties": False,
    }
    (tmp_path / "trial.json").write_text(json.dumps(bad_trial))
    with pytest.raises(PluginManifestError, match="format"):
        _parse_trial_package(tmp_path, "paradigm", "trial.json")


def test_legacy_payload_schemas_field_is_rejected(tmp_path):
    from omnibci.infrastructure.plugin_management.manifest import parse_manifest
    from tests.infrastructure.test_package_installer import _manifest

    (tmp_path / "trial.json").write_text(json.dumps(TRIAL_SCHEMA))
    document = _manifest()
    document["contributions"][0].update(kind="paradigm", payload_schemas={"trial": "trial.json"})
    with pytest.raises(PluginManifestError, match="payload_schemas"):
        parse_manifest(document, tmp_path, source="user", precedence=0, host_version="1.0.0")


@pytest.mark.parametrize("kind", ["acquisition", "trigger", "decoder", "filter", "epoch_detector", "effector"])
def test_other_roles_cannot_declare_trial_schema(tmp_path, kind):
    (tmp_path / "trial.json").write_text(json.dumps(TRIAL_SCHEMA))
    with pytest.raises(PluginManifestError, match="trial_schema"):
        _parse_trial_package(tmp_path, kind, "trial.json")


@pytest.mark.parametrize("path,contents", [
    ("../outside.json", "{}"), ("/outside.json", "{}"), ("bad\\path.json", "{}"),
    ("missing.json", None), ("payload.json", '{"type":"object","type":"object"}'),
    ("payload.json", '{"$ref":"https://example.test/schema"}'),
    ("payload.json", " " * (1024 * 1024 + 1)),
], ids=["parent", "absolute", "backslash", "missing", "duplicate-key", "external-reference", "oversize"])
def test_trial_schema_reuses_bounded_local_schema_validation(tmp_path, path, contents):
    if contents is not None:
        (tmp_path / "payload.json").write_text(contents)
    with pytest.raises(PluginManifestError, match="trial_schema"):
        _parse_trial_package(tmp_path, "paradigm", path)


def _stimulator():
    from unittest.mock import Mock
    from omnibci.infrastructure.stimulation.stimulator import Stimulator
    from tests.plugin_configuration_helpers import prepared_snapshot

    owner = Stimulator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [
        _payload_binding("stimulation.paradigm", "paradigm", "STIMULATION_THUBCI_SSVEP_classic40"),
    ]}))
    owner._load_paradigm()
    owner.paradigm = Mock()
    owner.paradigm.present_trial.return_value = owner.paradigm.present_result.return_value = None
    return owner


def test_stimulation_dispatches_copied_trial_and_frozen_prediction():
    owner = _stimulator()
    trial = {"event_id": 0}
    owner.present_trial(trial)
    owner.paradigm.present_trial.assert_called_once_with(trial)
    assert owner.paradigm.present_trial.call_args.args[0] is not trial

    prediction = Prediction(3, confidence=0.75)
    owner.present_result(prediction)
    owner.paradigm.present_result.assert_called_once_with(prediction)


@pytest.mark.parametrize("method,value,exc_type", [
    ("present_trial", None, ValueError), ("present_trial", 1, ValueError),
    ("present_trial", {}, ValueError), ("present_trial", {"event_id": True}, ValueError),
    ("present_trial", {"event_id": -1}, ValueError), ("present_trial", {"event_id": 41}, ValueError),
    ("present_trial", {"event_id": 1, "revision": "private"}, ValueError),
    ("present_result", 3, TypeError), ("present_result", None, TypeError),
    ("present_result", {"target_id": 3}, TypeError), ("present_result", {"target_id": -1}, TypeError),
])
def test_stimulation_rejects_bad_payloads_before_the_plugin_callback(method, value, exc_type):
    owner = _stimulator()
    with pytest.raises(exc_type):
        getattr(owner, method)(value)
    assert not owner.paradigm.mock_calls


@pytest.mark.parametrize("method,value", [("present_trial", {"event_id": 1}), ("present_result", Prediction(2))])
def test_stimulation_callbacks_must_return_none(method, value):
    owner = _stimulator()
    getattr(owner.paradigm, method).return_value = False
    with pytest.raises(TypeError, match="None"):
        getattr(owner, method)(value)


@pytest.mark.parametrize("command,exc_type", [
    (None, TypeError), ({}, TypeError), ({"action": "move_up"}, TypeError),
    (ActionCommand(action_id="undeclared"), ValueError),
])
def test_effector_rejects_bad_commands_before_execute(command, exc_type):
    from unittest.mock import Mock
    from omnibci.infrastructure.actuation.actuator import Actuator
    from tests.plugin_configuration_helpers import prepared_snapshot

    owner = Actuator(settings_snapshot=prepared_snapshot({"PLUGINS.bindings": [_payload_binding("actuation.effector", "effector", "logger")]}))
    owner.setup()
    callback = owner.effector.execute = Mock(return_value=None)
    try:
        with pytest.raises(exc_type):
            owner.execute(command)
        callback.assert_not_called()
    finally:
        owner.teardown()


def test_optional_decoding_values_are_omitted_from_device_payload_when_absent():
    from omnibci.application.commands.actuation_commands import validate_actuation_command
    from tests.actuation_helpers import actuation_payload

    command = validate_actuation_command(actuation_payload(
        {"target_id": 1, "event_id": None, "confidence": None}, command_id="command-7", issued_at=3.0))
    assert command.parameters == {"target_id": 1}
    assert command.command_id == "command-7" and command.issued_at == 3.0


@pytest.mark.parametrize("factory_name", ["StartStimTrialCommand", "StartTrialRequest"])
@pytest.mark.parametrize("values", [
    {}, {"trial_params": [1]}, {"trial_params": [None]}, {"trial_params": []},
    {"n_trials": True, "trial_params": [{}]}, {"n_trials": "1", "trial_params": [{}]},
    {"n_trials": 1.5, "trial_params": [{}]}, {"n_trials": 0, "trial_params": []},
    {"n_trials": 2, "trial_params": [{}]}, {"trial_params": [{"x": float("nan")}]},
    {"trial_params": [{"x": "x" * (1024 * 1024)}]},
])
def test_trial_batch_requires_bounded_explicit_json_objects(factory_name, values):
    from omnibci.application.commands.stimulation_commands import StartStimTrialCommand
    from omnibci.presentation.schemas.stimulation import StartTrialRequest

    factory = StartStimTrialCommand if factory_name == "StartStimTrialCommand" else StartTrialRequest
    with pytest.raises((TypeError, ValueError)):
        factory(**values)


@pytest.mark.parametrize("factory_name", ["StartStimTrialCommand", "StartTrialRequest"])
def test_trial_batch_preserves_arbitrary_plugin_objects_without_borrowing_input(factory_name):
    from omnibci.application.commands.stimulation_commands import StartStimTrialCommand
    from omnibci.presentation.schemas.stimulation import StartTrialRequest

    factory = StartStimTrialCommand if factory_name == "StartStimTrialCommand" else StartTrialRequest
    parameters = [{"flashes": [1, 3]}, {"flashes": [2, 4]}]
    command = factory(n_trials=2, trial_params=parameters)
    parameters[0]["flashes"].append(9)
    assert command.trial_params == [{"flashes": [1, 3]}, {"flashes": [2, 4]}]
