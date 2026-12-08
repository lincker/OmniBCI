"""Plugin API v1 construction, built-in contribution loading, and decoder input runtime."""
from dataclasses import replace
import inspect
import json
from pathlib import Path
import sys
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest
import tomlkit

from omnibci import sdk
from omnibci.application.configuration.models import ProfileBinding
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.plugin_management.schema import validate_parameters
from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput, compile_processing_plan
from omnibci.domain.decoder_input import DecoderChannelRequirements
from omnibci.domain.ports.acquisition import SignalSource, TriggerEmitter
from omnibci.domain.ports.algorithm import Decoder, EpochDetector, Filter
from omnibci.domain.ports.effector import Effector
from omnibci.domain.ports.paradigm import Paradigm
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
from omnibci.infrastructure.plugin_management.catalog import PluginCatalog, PluginRoot, vendor_plugins_dir
from omnibci.infrastructure.plugin_management.loader import PluginLoadError, PluginLoader
from omnibci.infrastructure.plugin_management.manifest import PluginManifestError
from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin
from omnibci.infrastructure.plugins.acquisition.neuroscan.curry8.curry8 import Curry8DataReader, Curry8Metadata
from omnibci.infrastructure.signal_processing.signal_configuration import mapped_input
from tests.plugin_configuration_helpers import builtin_selection, prepared_snapshot

CAPABILITIES = [
    ("acquisition", "file_reader", SignalSource),
    ("acquisition", "neuroscan_scan45_reader", SignalSource),
    ("acquisition", "neuroscan_curry8_reader", SignalSource),
    ("trigger", "neuroscan_scan45_trigger", TriggerEmitter),
    ("trigger", "neuroscan_curry8_trigger", TriggerEmitter),
    ("decoder", "THUBCI_SSVEP_classic40CCA", Decoder),
    ("decoder", "THUBCI_SSVEP_classic40FBCCA", Decoder),
    ("epoch_detector", "DEFAULT_EPOCH_DETECTOR", EpochDetector),
    ("filter", "BASELINE_CORRECTION", Filter),
    ("paradigm", "STIMULATION_THUBCI_SSVEP_classic40", Paradigm),
    ("effector", "logger", Effector),
]

PROCESSING = {"filter", "decoder", "epoch_detector"}


def input_signal():
    return SignalInfo(sample_rate=250, channels=(
        ChannelDescriptor(0, "Oz", channel_id="oz", signal_type="eeg"),
    ))


@pytest.fixture
def catalog():
    return PluginCatalog({
        "acquisition": lambda: [PluginRoot(vendor_plugins_dir(), "builtin", 100)],
    })


def test_sdk_has_only_the_twenty_nine_v1_exports():
    assert sdk.API_VERSION == "1"
    assert set(sdk.__all__) == {
        "API_VERSION",
        "SignalSource", "Filter", "Decoder", "EpochDetector", "Paradigm", "TriggerEmitter",
        "Effector", "PluginContext", "ProcessingContext",
        "FilterInfo", "DecodeInfo", "FrameInfo", "ParadigmCapabilities",
        "SignalInfo", "ChannelDescriptor", "SourceChunk", "SourceObservation", "SourceCheckpoint",
        "Prediction", "Abstention", "DecodeResult", "EpochBoundary", "ActionCommand",
        "RenderSurface", "Color", "Rect", "TextureHandle", "TriggerOutput",
    }
    for name in ("PluginParameters", "SignalChunk", "Renderer", "FilterContext"):
        assert not hasattr(sdk, name)


@pytest.mark.parametrize("kind,alias,port", CAPABILITIES)
def test_builtin_exact_selection_loads_its_domain_port_and_constructor_signature(catalog, monkeypatch, tmp_path, kind, alias, port):
    descriptor = catalog.resolve_selection(kind, builtin_selection(kind, alias))
    assert descriptor.package.manifest_version == 1
    assert descriptor.api_version == "1"
    assert descriptor in catalog.list_contributions(kind)
    assert catalog.resolve_selection(kind, descriptor.selection) == descriptor
    if kind == "trigger":
        monkeypatch.setattr(sys, "platform", "win32")
    implementation = PluginLoader.load_entrypoint(descriptor, port)
    assert issubclass(implementation, port)
    params = list(inspect.signature(implementation).parameters.values())
    assert len(params) == 1
    assert params[0].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD
    assert params[0].default is inspect.Parameter.empty

    parameters = validate_parameters(descriptor.configuration_schema, {})
    if alias == "file_reader":
        parameters["data_file_path"] = str(tmp_path / "recording.cnt")
    kwargs = {"parameters": parameters}
    if kind in PROCESSING:
        kwargs["input_signal"] = input_signal()
    instance = PluginLoader.instantiate(descriptor, port, **kwargs)
    assert isinstance(instance, port)


@pytest.mark.parametrize("kind,alias,port", CAPABILITIES)
def test_host_does_not_pass_its_revision_or_upstream_signal(monkeypatch, kind, alias, port):
    descriptor = PluginCatalog().resolve_selection(kind, builtin_selection(kind, alias))
    slot = {"acquisition": "acquisition.source", "trigger": "stimulation.trigger",
            "paradigm": "stimulation.paradigm", "effector": "actuation.effector",
            "decoder": "processing.decoder", "epoch_detector": "processing.epoch_detector",
            "filter": "processing.filter.00000000-0000-0000-0000-000000000001"}[kind]
    binding = ProfileBinding(slot, kind, None, descriptor.selection, {},
                             configuration_version=descriptor.configuration_version)
    snapshot = {"PLUGINS.bindings": [binding.to_dict()], "ACQUISITION.sample_rate": 1000,
                "CONFIG.module_revisions": {"role": "private-revision"}}
    loader = Mock()
    if kind == "trigger":
        monkeypatch.setattr(sys, "platform", "win32")
    snapshot = prepared_snapshot(snapshot)
    kwargs = {"input_signal": input_signal()} if kind in PROCESSING else {}
    load_configured_plugin(snapshot, slot, kind, port, loader=loader, **kwargs)
    assert set(loader.instantiate.call_args.kwargs) == {"parameters"} | set(kwargs)
    if kwargs:
        assert loader.instantiate.call_args.kwargs["input_signal"] is kwargs["input_signal"]


def test_loader_provides_the_selected_resource_path_and_copies_only_parameters(monkeypatch):
    descriptor = PluginCatalog().resolve_selection("effector", builtin_selection("effector", "logger"))
    descriptor = replace(descriptor, package=replace(descriptor.package, api_version="1"),
                         configuration_schema=None)
    constructor = Mock()
    monkeypatch.setattr(PluginLoader, "load_entrypoint", Mock(return_value=constructor))
    parameters = {"items": [1, 2]}
    PluginLoader.instantiate(descriptor, sdk.Effector, parameters=parameters)
    assert constructor.call_args.kwargs == {}
    assert len(constructor.call_args.args) == 1
    context = constructor.call_args.args[0]
    assert isinstance(context, sdk.PluginContext) and not isinstance(context, sdk.ProcessingContext)
    assert isinstance(context.resource_root, Path)
    assert context.resource_root == descriptor.location
    context.parameters["items"].append(3)
    assert parameters == {"items": [1, 2]}


@pytest.mark.parametrize("kind,kwargs", [
    ("decoder", {"parameters": {}}),
    ("decoder", {"parameters": {}, "input_signal": None}),
    ("effector", {"parameters": {}, "input_signal": input_signal()}),
    ("effector", {"parameters": {}, "context": object()}),
    ("effector", {"parameters": {}, "resource_root": Path("/tmp")}),
])
def test_invalid_role_inputs_are_rejected_before_import(monkeypatch, kind, kwargs):
    alias = "logger" if kind == "effector" else "THUBCI_SSVEP_classic40CCA"
    descriptor = PluginCatalog().resolve_selection(kind, builtin_selection(kind, alias))
    descriptor = replace(descriptor, package=replace(descriptor.package, api_version="1"))
    load = Mock(side_effect=AssertionError("Invalid inputs must fail before import"))
    monkeypatch.setattr(PluginLoader, "load_entrypoint", load)
    with pytest.raises(PluginLoadError):
        PluginLoader.instantiate(descriptor, sdk.Effector if kind == "effector" else sdk.Decoder, **kwargs)
    load.assert_not_called()


@pytest.mark.parametrize("value", [None, {}])
def test_runtime_requires_prepared_input_even_without_channel_requirements(value):
    descriptor = PluginCatalog().resolve_selection("filter", builtin_selection("filter", "BASELINE_CORRECTION"))
    slot = "processing.filter.00000000-0000-0000-0000-000000000001"
    binding = ProfileBinding(slot, "filter", None, descriptor.selection, {})
    loader = Mock()
    with pytest.raises(PluginLoadError, match="prepared input"):
        load_configured_plugin({"PLUGINS.bindings": [binding.to_dict()]}, slot, "filter", sdk.Filter,
                               input_signal=value, loader=loader)
    loader.instantiate.assert_not_called()


def test_constructor_size_limit_includes_schema_defaults(monkeypatch):
    descriptor = PluginCatalog().resolve_selection("effector", builtin_selection("effector", "logger"))
    descriptor = replace(descriptor, configuration_schema={
        "type": "object", "additionalProperties": False,
        "properties": {"huge": {"type": "string", "default": "x" * (1024 * 1024)}},
    })
    load = Mock(side_effect=AssertionError("Oversize inputs must fail before import"))
    monkeypatch.setattr(PluginLoader, "load_entrypoint", load)
    with pytest.raises(PluginLoadError, match="1 MiB"):
        PluginLoader.instantiate(descriptor, sdk.Effector, parameters={})
    load.assert_not_called()


def _custom_descriptor(tmp_path, body="self.parameters = context.parameters; self.resource_root = context.resource_root", *, schema=None):
    config_block = ""
    if schema is not None:
        (tmp_path / "config.schema.json").write_text(json.dumps(schema), encoding="utf-8")
        config_block = '        [contributions.configuration]\n        schema = "config.schema.json"\n        schema_version = 1\n'
    (tmp_path / "manifest.toml").write_text(dedent('''
        manifest_version = 1
        [package]
        id = "example"
        publisher = "test"
        version = "1.0.0"
        api_version = "1"
        [[contributions]]
        id = "output"
        kind = "effector"
        entrypoint = "output:Output"
        [[contributions.actions]]
        action_id = "run"
        label = "Run"
    ''') + dedent(config_block), encoding="utf-8")
    (tmp_path / "output.py").write_text(dedent(f'''
        from omnibci.sdk import Effector
        class Output(Effector):
            def __init__(self, context):
                {body}
            def setup(self): pass
            def teardown(self): pass
            def execute(self, command): pass
            def quiesce(self): pass
    '''), encoding="utf-8")
    cat = PluginCatalog({"effector": lambda: [PluginRoot(tmp_path, "user", 0)]})
    return cat.resolve_selection("effector", PluginSelection("test.example", "output", "1.0.0"))


def test_api_one_needs_no_registry_alias_and_copies_parameters(tmp_path):
    selected = _custom_descriptor(tmp_path, schema={
        "type": "object",
        "properties": {"mapping": {"type": "array", "items": {"type": "integer"}}},
        "additionalProperties": False,
    })
    parameters = {"mapping": [1, 2]}
    plugin = PluginLoader.instantiate(selected, Effector, parameters=parameters)
    plugin.parameters["mapping"].append(3)
    assert parameters == {"mapping": [1, 2]}
    assert plugin.resource_root == tmp_path


@pytest.mark.parametrize("kwargs", [
    {}, {"parameters": {}, "context": {}},
    {"parameters": []},
    {"parameters": {"value": float("nan")}},
    {"parameters": {}, "unexpected": True},
    {"parameters": {"values": (1, 2)}}, {"parameters": {1: "value"}},
    {"parameters": {"huge": "x" * (1024 * 1024)}},
])
def test_invalid_constructor_inputs_fail_before_import(tmp_path, monkeypatch, kwargs):
    selected = _custom_descriptor(tmp_path)
    monkeypatch.setattr(PluginLoader, "load_entrypoint", lambda *a: pytest.fail("imported"))
    with pytest.raises(PluginLoadError):
        PluginLoader.instantiate(selected, Effector, **kwargs)


def test_constructor_error_is_not_retried(tmp_path):
    marker = tmp_path / "attempts"
    selected = _custom_descriptor(tmp_path, body=(
        f"from pathlib import Path; p = Path({str(marker)!r}); "
        "p.write_text(p.read_text() + 'x' if p.exists() else 'x'); "
        "raise TypeError('plugin bug')"
    ))
    with pytest.raises(PluginLoadError, match="plugin bug"):
        PluginLoader.instantiate(selected, Effector, parameters={})
    assert marker.read_text() == "x"


@pytest.mark.parametrize("device", ["scan45", "curry8"])
def test_trigger_platform_is_independent_from_acquisition(catalog, monkeypatch, device):
    trigger = catalog.resolve_selection("trigger", builtin_selection("trigger", f"neuroscan_{device}_trigger"))
    reader = catalog.resolve_selection("acquisition", builtin_selection("acquisition", f"neuroscan_{device}_reader"))
    assert trigger.package == reader.package
    assert trigger.supports_platform("win32")
    for host in ("darwin", "linux"):
        assert reader.supports_platform(host)
        assert not trigger.supports_platform(host)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(PluginLoader, "_prepare_module", lambda *a: pytest.fail("imported"))
    with pytest.raises(PluginLoadError, match="not supported on linux"):
        PluginLoader.load_entrypoint(trigger, TriggerEmitter)


def test_package_and_contribution_platforms_both_apply(catalog):
    trigger = catalog.resolve_selection("trigger", builtin_selection("trigger", "neuroscan_scan45_trigger"))
    restricted = replace(trigger, package=replace(trigger.package, platforms=("linux",)))
    assert not any(restricted.supports_platform(host) for host in ("darwin", "linux", "win32"))


@pytest.mark.parametrize("platforms", [[], "win32", ["windows"], ["linux", "linux"], [1]])
@pytest.mark.parametrize("section", ["package", "contribution"])
def test_malformed_platforms_reject_package(tmp_path, platforms, section):
    package = {"id": "example", "publisher": "test", "version": "1", "api_version": "1"}
    contribution = {"id": "reader", "kind": "acquisition", "entrypoint": "reader:Reader"}
    (package if section == "package" else contribution)["platforms"] = platforms
    (tmp_path / "manifest.toml").write_text(tomlkit.dumps({
        "manifest_version": 1, "package": package, "contributions": [contribution],
    }), encoding="utf-8")
    cat = PluginCatalog({"acquisition": lambda: [PluginRoot(tmp_path, "user", 0)]})
    with pytest.raises(PluginManifestError, match="platforms"):
        cat.resolve_selection("acquisition", PluginSelection("test.example", "reader", "1"))


def test_selected_paradigm_can_read_its_pack_without_executing_package_initializers(catalog):
    descriptor = catalog.resolve_selection("paradigm", builtin_selection("paradigm", "STIMULATION_THUBCI_SSVEP_classic40"))
    implementation = PluginLoader.load_entrypoint(descriptor, Paradigm)
    path = sys.modules[implementation.__module__]._frame_pack_path(descriptor.location)
    assert Path(path) == descriptor.location / "resource" / "classic40_ssvep.ofp"
    assert path.stat().st_size > 0


@pytest.mark.parametrize("kind,subpath", [
    ("filter", "algorithms/filters"), ("epoch_detector", "algorithms/epoch"),
])
def test_category_root_can_itself_be_a_package(kind, subpath):
    root = vendor_plugins_dir() / subpath
    cat = PluginCatalog({kind: lambda: [PluginRoot(root, "builtin", 100)]})
    assert len(cat.list_contributions(kind)) == 1


def _configured_decoder_input(monkeypatch, requirements, outputs=("O1",), *, signal_type="eeg"):
    source = SignalInfo(sample_rate=250, channels=(
        ChannelDescriptor(0, "O1", signal_type=signal_type, unit="uV", channel_id="channel-0"),
        ChannelDescriptor(1, "Oz", signal_type="eeg", unit="uV", channel_id="channel-1"),
        ChannelDescriptor(2, "M1", signal_type="eeg", unit="uV", channel_id="channel-2"),
    ))
    ids = {channel.name: channel.channel_id for channel in source.channels}
    inputs = ProcessingInput(outputs=tuple(ChannelBinding(name, ids[name]) for name in outputs))
    selection = PluginSelection("test.decoder", "default", "1")
    binding = ProfileBinding("processing.decoder", "decoder", None, selection, {}, processing_input=inputs)
    snapshot = {"PLUGINS.bindings": [binding.to_dict()]}
    plan = compile_processing_plan(source, inputs)
    descriptor = SimpleNamespace(channel_requirements=requirements,
                                 api_version="1", configuration_version=1)
    monkeypatch.setattr("omnibci.infrastructure.plugin_management.runtime.resolve_configured_plugin",
                        lambda snapshot, slot, kind: (descriptor, {}))
    return snapshot, mapped_input(plan)


@pytest.mark.parametrize("requirements, fields", [
    (DecoderChannelRequirements(required_names=("Oz",)), {}),
    (DecoderChannelRequirements(min_count=2), {}),
    (DecoderChannelRequirements(signal_type="eeg"), {"signal_type": "eog"}),
    (DecoderChannelRequirements(required_names=("M1",)), {}),
])
def test_invalid_final_input_never_constructs_decoder(monkeypatch, requirements, fields):
    snapshot, context = _configured_decoder_input(monkeypatch, requirements, **fields)
    loader = Mock()
    with pytest.raises(PluginLoadError):
        load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                               input_signal=context, loader=loader)
    loader.instantiate.assert_not_called()


def test_required_names_allow_extra_channels_and_profile_order(monkeypatch):
    requirements = DecoderChannelRequirements(signal_type="eeg", min_count=2, required_names=("O1",))
    snapshot, context = _configured_decoder_input(monkeypatch, requirements, outputs=("Oz", "O1"))
    loader = Mock()
    result = load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                                    input_signal=context, loader=loader)
    assert result is loader.instantiate.return_value
    assert [channel.name for channel in loader.instantiate.call_args.kwargs["input_signal"].channels] == ["Oz", "O1"]


def test_declared_requirements_cannot_run_without_verified_channel_metadata(monkeypatch):
    snapshot, _ = _configured_decoder_input(monkeypatch, DecoderChannelRequirements(signal_type="eeg"))
    loader = Mock()
    with pytest.raises(PluginLoadError, match="prepared input"):
        load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                               input_signal=None, loader=loader)
    loader.instantiate.assert_not_called()


def test_processing_plugin_receives_its_prepared_signal(monkeypatch):
    snapshot, signal = _configured_decoder_input(monkeypatch, None)
    loader = Mock()
    load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                           input_signal=signal, loader=loader)
    loader.instantiate.assert_called_once()


@pytest.mark.asyncio
async def test_curry_unknown_types_require_processing_declaration_before_builtin_cca():
    reader = Curry8DataReader(sdk.PluginContext(parameters={}, resource_root=Path(__file__).parent))
    reader._is_connected = True
    reader._metadata = Curry8Metadata(803, 3, 500, 4, False, False, ("C3", "C4", "Trigger"))
    reader._load_metadata = AsyncMock(side_effect=lambda: setattr(reader, "_metadata", Curry8Metadata(803, 3, 500, 4, False, False, ("C3", "C4", "Trigger"))))
    observation = await reader.observe()
    raw_metadata = observation.native_text
    source = observation.signal_info
    assert "channel_types" not in raw_metadata
    assert all(channel.signal_type == "unknown" for channel in source.channels)
    cat = PluginCatalog()
    definition = cat.resolve_selection("decoder", builtin_selection("decoder", "THUBCI_SSVEP_classic40CCA"))
    undeclared = ProcessingInput()
    binding = ProfileBinding("processing.decoder", "decoder", None, definition.selection,
                             {"window_duration": 1.0, "offset_time": 0}, processing_input=undeclared)
    snapshot = prepared_snapshot({"PLUGINS.bindings": [binding.to_dict()]})
    with pytest.raises(PluginLoadError, match="eeg"):
        load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                               input_signal=mapped_input(compile_processing_plan(source, undeclared)))

    declared = ProcessingInput(outputs=(ChannelBinding("Right", "channel-1", "eeg"),))
    binding = ProfileBinding("processing.decoder", "decoder", None, definition.selection,
                             binding.parameters, processing_input=declared)
    snapshot = prepared_snapshot({"PLUGINS.bindings": [binding.to_dict()]})
    plan = compile_processing_plan(source, declared)
    decoder = load_configured_plugin(snapshot, "processing.decoder", "decoder", Decoder,
                                     input_signal=mapped_input(plan))
    decoder.setup()
    decoder.begin_epoch()
    times = np.arange(501) / source.sample_rate
    signal = np.sin(2 * np.pi * 8 * times)
    from omnibci.sdk import DecodeInfo, SourceChunk
    chunk = SignalChunk(123, 1, SourceChunk(
        samples=np.vstack((np.zeros(501), signal)),
        events=np.zeros(501, dtype=np.int64),
    ))
    mapped = plan.apply(chunk)
    np.testing.assert_array_equal(mapped.data[0], signal)
    np.testing.assert_array_equal(mapped.triggers, chunk.triggers)
    assert decoder.should_decode(mapped.data)
    assert decoder.decode(mapped.data, DecodeInfo(is_final=False)).target_id == 1
    decoder.teardown()
    assert all(channel.signal_type == "unknown" for channel in source.channels)
    assert "channel_types" not in raw_metadata


def test_instantiate_resolves_default_and_nested_paths_without_mutating_binding(tmp_path, monkeypatch):
    from omnibci.application.plugin_management.execution import bindings_fingerprint
    from tests.infrastructure.test_plugin_contributions import _contribution, _write_package

    sentinel = tmp_path / "imported.flag"
    pkg_dir = _write_package(
        tmp_path / "pkg",
        publisher="acme",
        package_fields={"id": "path_demo"},
        contributions=[_contribution("out", "effector", entrypoint="driver:PathEffector", configuration={
            "schema": "configuration.schema.json", "schema_version": 1,
        })],
    )
    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "default_path": {"type": "string", "format": "path", "default": "defaults/model.bin"},
            "explicit_path": {"type": "string", "format": "path"},
            "empty_path": {"type": "string", "format": "path", "minLength": 0, "default": ""},
            "omitted_path": {"type": "string", "format": "path"},
            "nested": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "items": {"type": "array", "items": {"type": "string", "format": "path"}},
                },
            },
        },
        "required": ["explicit_path"],
    }
    (pkg_dir / "configuration.schema.json").write_text(json.dumps(schema), encoding="utf-8")
    (pkg_dir / "driver.py").write_text(dedent(f"""\
        from pathlib import Path
        from omnibci.sdk import Effector

        Path({str(sentinel)!r}).write_text("imported")

        class PathEffector(Effector):
            def __init__(self, context):
                self.parameters = context.parameters
                self.resource_root = context.resource_root
            def setup(self): pass
            def execute(self, command): pass
            def quiesce(self): pass
            def teardown(self): pass
    """), encoding="utf-8")

    catalog = PluginCatalog({"effector": lambda: [PluginRoot(pkg_dir, "user", 0)]})
    selection = PluginSelection("acme.path_demo", "out", "1.0.0")
    descriptor = catalog.resolve_selection("effector", selection)

    # Whitespace-only path must fail before any plugin import.
    with pytest.raises(PluginLoadError, match="whitespace-only"):
        PluginLoader.instantiate(descriptor, Effector, parameters={"explicit_path": "   "})
    assert not sentinel.exists()

    config_dir = tmp_path / "node-config"
    dev_dir = tmp_path / "dev-config"
    raw_params = {"explicit_path": "runs/out.log", "nested": {"items": ["a/1.bin", ""]}}
    binding = ProfileBinding("actuation.effector", "effector", None, selection, dict(raw_params))
    digest_before = bindings_fingerprint([binding.to_dict()], "actuation")

    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_dir))
    monkeypatch.delenv("OMNIBCI_PATH_BASE_DIR", raising=False)
    runtime_instance = PluginLoader.instantiate(descriptor, Effector, parameters=raw_params)
    assert sentinel.exists()
    assert raw_params == {"explicit_path": "runs/out.log", "nested": {"items": ["a/1.bin", ""]}}
    assert bindings_fingerprint([binding.to_dict()], "actuation") == digest_before
    assert runtime_instance.parameters == {
        "default_path": str((config_dir / "defaults" / "model.bin").resolve()),
        "explicit_path": str((config_dir / "runs" / "out.log").resolve()),
        "empty_path": "",
        "nested": {"items": [str((config_dir / "a" / "1.bin").resolve()), ""]},
    }
    assert "omitted_path" not in runtime_instance.parameters

    # develop overrides base directory via OMNIBCI_PATH_BASE_DIR while keeping portable binding digest identical.
    monkeypatch.setenv("OMNIBCI_PATH_BASE_DIR", str(dev_dir))
    dev_instance = PluginLoader.instantiate(descriptor, Effector, parameters=raw_params)
    assert bindings_fingerprint([binding.to_dict()], "actuation") == digest_before
    assert dev_instance.parameters["default_path"] == str((dev_dir / "defaults" / "model.bin").resolve())
    assert dev_instance.parameters["explicit_path"] == str((dev_dir / "runs" / "out.log").resolve())


def test_plugin_logging_maps_synthetic_prefix_to_readable_package_version_and_host(tmp_path, caplog):
    import logging
    from queue import Queue
    import threading
    from omnibci.infrastructure.acquisition.logging import AcquisitionLogForwarder
    from omnibci.infrastructure.server_logging import ServerLogging
    from tests.infrastructure.test_plugin_contributions import _contribution, _write_package

    pkg_dir = _write_package(
        tmp_path / "log_pkg",
        publisher="acme",
        version="2.3.4",
        package_fields={"id": "noisy"},
        contributions=[
            _contribution("source", "acquisition", entrypoint="driver:LoggingSource", configuration={
                "schema": "configuration.schema.json", "schema_version": 1,
            }),
        ],
    )
    (pkg_dir / "configuration.schema.json").write_text(json.dumps({
        "type": "object", "properties": {}, "additionalProperties": False,
    }), encoding="utf-8")
    (pkg_dir / "helper.py").write_text(dedent("""\
        import logging
        import threading

        logger = logging.getLogger(__name__)

        def emit_from_helper_and_thread():
            logger.info("submodule-ready")
            thread = threading.Thread(target=lambda: logger.warning("background-note"))
            thread.start()
            thread.join(timeout=5)
    """), encoding="utf-8")
    (pkg_dir / "driver.py").write_text(dedent("""\
        import logging
        from omnibci.sdk import SignalSource
        from .helper import emit_from_helper_and_thread

        logger = logging.getLogger(__name__)

        class LoggingSource(SignalSource):
            trigger_mode = "events"
            resume_mode = "restart-only"
            def __init__(self, context):
                logger.info("main-init")
                emit_from_helper_and_thread()
            async def connect(self): pass
            async def observe(self): pass
            async def start_stream(self): pass
            async def read_chunk(self): return None
            async def stop_stream(self): pass
            async def disconnect(self): pass
    """), encoding="utf-8")

    catalog = PluginCatalog({"acquisition": lambda: [PluginRoot(pkg_dir, "user", 0)]})
    descriptor = catalog.resolve_selection("acquisition", PluginSelection("acme.noisy", "source", "2.3.4"))

    # 1. Verify caplog + ServerLogging capture readable host + package_id@version names with no internal hash.
    with caplog.at_level(logging.INFO):
        with ServerLogging({"LOGGING.file_path": str(tmp_path / "server.log")}) as server_log:
            PluginLoader.instantiate(descriptor, SignalSource, parameters={})

    captured = [(rec.name, rec.getMessage()) for rec in caplog.records
                if rec.getMessage() in {"main-init", "submodule-ready", "background-note"}]
    assert captured == [
        ("omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.driver", "main-init"),
        ("omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.helper", "submodule-ready"),
        ("omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.helper", "background-note"),
    ]
    assert not any("_omnibci_plugin_" in rec.name for rec in caplog.records)
    log_text = server_log.file_path.read_text(encoding="utf-8")
    assert "omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.driver" in log_text
    assert "omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.helper" in log_text
    assert "_omnibci_plugin_" not in log_text

    # 2. Verify AcquisitionLogForwarder forwards bridged plugin records from the acquisition worker logger subtree.
    queue = Queue(maxsize=16)
    with AcquisitionLogForwarder(queue, source_id="acme.noisy", generation="gen-1"):
        PluginLoader.instantiate(descriptor, SignalSource, parameters={})
    forwarded = []
    while not queue.empty():
        forwarded.append(queue.get_nowait())
    forwarded_names = [item["name"] for item in forwarded]
    assert "omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.driver" in forwarded_names
    assert "omnibci.infrastructure.acquisition.plugin.acme.noisy@2.3.4.helper" in forwarded_names
    assert not any("_omnibci_plugin_" in name for name in forwarded_names)
