"""The public plugin boundary shares types and stays safe across spawn."""
from __future__ import annotations

import importlib
import multiprocessing as mp
import pickle
import subprocess
import sys
from dataclasses import FrozenInstanceError
from textwrap import dedent

import pytest


@pytest.mark.parametrize(("name", "module"), [
    ("SignalSource", "acquisition"), ("TriggerEmitter", "acquisition"),
    ("SourceChunk", "acquisition"),
    ("SourceObservation", "acquisition"), ("SourceCheckpoint", "acquisition"),
    ("PluginContext", "context"), ("ProcessingContext", "context"),
    ("Filter", "algorithm"), ("FilterInfo", "algorithm"), ("EpochBoundary", "algorithm"),
    ("Decoder", "algorithm"), ("DecodeInfo", "algorithm"), ("Prediction", "algorithm"),
    ("Abstention", "algorithm"), ("DecodeResult", "algorithm"),
    ("EpochDetector", "algorithm"),
    ("Paradigm", "paradigm"), ("ParadigmCapabilities", "paradigm"), ("FrameInfo", "paradigm"),
    ("Effector", "effector"), ("ActionCommand", "effector"),
    ("RenderSurface", "renderer"), ("TriggerOutput", "acquisition"),
    ("TextureHandle", "renderer"), ("Rect", "renderer"), ("Color", "renderer"),
])
def test_sdk_reexports_existing_contract_types(name, module):
    from omnibci import sdk

    domain_module = importlib.import_module(f"omnibci.domain.ports.{module}")
    assert getattr(sdk, name) is getattr(domain_module, name)


def test_sdk_exports_api_version_and_exact_twenty_nine_v1_names():
    from omnibci import sdk

    assert sdk.API_VERSION == "1"
    assert len(sdk.__all__) == 29
    assert set(sdk.__all__) == {
        "API_VERSION",
        "SignalSource", "EpochDetector", "Filter", "Decoder", "Paradigm", "TriggerEmitter", "Effector",
        "PluginContext", "ProcessingContext",
        "FilterInfo", "DecodeInfo", "FrameInfo", "ParadigmCapabilities",
        "RenderSurface", "TriggerOutput",
        "SignalInfo", "ChannelDescriptor", "SourceChunk", "SourceObservation", "SourceCheckpoint",
        "EpochBoundary", "Prediction", "Abstention", "DecodeResult", "ActionCommand",
        "Color", "Rect", "TextureHandle",
    }


@pytest.mark.parametrize("name", ["SignalInfo", "ChannelDescriptor"])
def test_sdk_reexports_signal_layout(name):
    from omnibci import sdk
    from omnibci.domain import signal_info
    assert getattr(sdk, name) is getattr(signal_info, name)


def test_sdk_import_does_not_load_host_runtime_or_optional_dependencies():
    result = subprocess.run([sys.executable, "-c", dedent("""
        import importlib.abc
        import sys

        blocked = (
            "omnibci.conf", "omnibci.application", "omnibci.infrastructure",
            "omnibci.presentation", "OpenGL", "glfw", "moderngl", "PIL", "mne",
            "fastapi", "uvicorn", "pydantic", "scipy", "sklearn", "packaging",
        )
        class RejectRuntimeImports(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if any(fullname == prefix or fullname.startswith(prefix + ".")
                       for prefix in blocked):
                    raise AssertionError("SDK imported runtime dependency: " + fullname)

        sys.meta_path.insert(0, RejectRuntimeImports())
        import omnibci.sdk
        assert omnibci.sdk.Decoder.__module__ == "omnibci.domain.ports.algorithm"
    """)], capture_output=True, text=True, timeout=30)

    assert result.returncode == 0, result.stderr


def test_signal_metadata_preserves_identity_and_immutability_through_pickle():
    from omnibci.sdk import ChannelDescriptor, SignalInfo
    channels = [ChannelDescriptor(0, "Oz", channel_id="channel-0"),
                ChannelDescriptor(1, "O1", channel_id="channel-1")]
    signal = SignalInfo(sample_rate=250, channels=channels)
    channels.append(ChannelDescriptor(2, "O2", channel_id="channel-2"))
    assert tuple(channel.name for channel in signal.channels) == ("Oz", "O1")
    assert pickle.loads(pickle.dumps(signal)) == signal
    with pytest.raises(FrozenInstanceError):
        signal.sample_rate = 1000


def _run_sdk_filter(context, output):
    import numpy as np
    from omnibci.sdk import Abstention, ActionCommand, DecodeInfo, Filter, FilterInfo, FrameInfo, SourceChunk

    class GainFilter(Filter):
        def __init__(self, ctx):
            self.gain = ctx.parameters["gain"]
            self.input_signal = ctx.input_signal

        def apply(self, data, info):
            return data * self.gain

    plugin = GainFilter(context)
    plugin.setup()
    data = plugin.apply(np.ones((2, 2)), FilterInfo(pre_trigger_data=np.zeros((2, 0))))
    plugin.teardown()
    chunk = SourceChunk(samples=np.ones((2, 3), dtype=np.float32), events=np.array([0, 1, 0], dtype=np.int64))
    records = (
        chunk,
        FilterInfo(pre_trigger_data=np.zeros((2, 0), dtype=np.float32)),
        DecodeInfo(is_final=True),
        Abstention(detail="low snr"),
        FrameInfo(elapsed_seconds=0.5),
        ActionCommand(action_id="move_up", confidence=0.8),
    )
    output.send((data.tolist(), plugin.input_signal, records))
    output.close()


@pytest.mark.integration
def test_sdk_inputs_work_across_spawn(tmp_path):
    from omnibci.sdk import ChannelDescriptor, ProcessingContext, SignalInfo
    signal = SignalInfo(sample_rate=250, channels=(
        ChannelDescriptor(0, "Oz", channel_id="oz", unit="µV"),
        ChannelDescriptor(1, "O1", channel_id="o1", unit="μV"),
    ))
    proc_ctx = ProcessingContext(parameters={"gain": 2}, resource_root=tmp_path, input_signal=signal)
    context = mp.get_context("spawn")
    incoming, outgoing = context.Pipe(duplex=False)
    process = context.Process(target=_run_sdk_filter, args=(proc_ctx, outgoing))
    try:
        process.start()
        outgoing.close()
        assert incoming.poll(15)
        data, received, records = incoming.recv()
        process.join(timeout=15)
        assert process.exitcode == 0
        assert data == [[2.0, 2.0], [2.0, 2.0]]
        assert received == signal
        assert received.sample_rate == 250.0 and type(received.sample_rate) is float
        assert [c.unit for c in received.channels] == ["uV", "uV"]
        assert records[0].samples.shape == (2, 3)
        assert records[3].detail == "low snr"
        assert records[5].action_id == "move_up"
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        if process.pid is not None:
            process.close()
        incoming.close()
        outgoing.close()


def test_minimal_abstract_method_subclasses_for_all_seven_roles(tmp_path):
    from omnibci.application.plugin_management.identity import PluginSelection
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog, PluginRoot
    from omnibci.infrastructure.plugin_management.loader import PluginLoadError, PluginLoader
    from omnibci.sdk import (
        ChannelDescriptor, Decoder, Effector, EpochDetector, Filter, Paradigm,
        PluginContext, Prediction, ProcessingContext, SignalInfo, SignalSource, TriggerEmitter,
    )

    package = tmp_path / "minimal_roles"
    package.mkdir()
    (package / "trial.schema.json").write_text('{"type": "object", "additionalProperties": false, "properties": {}}', encoding="utf-8")
    (package / "manifest.toml").write_text(dedent("""
        manifest_version = 1

        [package]
        publisher = "example"
        id = "minimal-roles"
        version = "1.0.0"
        api_version = "1"

        [[contributions]]
        id = "src"
        kind = "acquisition"
        display_name = "Min Source"
        entrypoint = "roles:MinSource"

        [[contributions]]
        id = "det"
        kind = "epoch_detector"
        display_name = "Min Detector"
        entrypoint = "roles:MinDetector"

        [[contributions]]
        id = "flt"
        kind = "filter"
        display_name = "Min Filter"
        entrypoint = "roles:MinFilter"

        [[contributions]]
        id = "dec"
        kind = "decoder"
        display_name = "Min Decoder"
        entrypoint = "roles:MinDecoder"

        [[contributions]]
        id = "par"
        kind = "paradigm"
        display_name = "Min Paradigm"
        entrypoint = "roles:MinParadigm"
        trial_schema = "trial.schema.json"

        [[contributions]]
        id = "trg"
        kind = "trigger"
        display_name = "Min Trigger"
        entrypoint = "roles:MinTrigger"

        [[contributions]]
        id = "eff"
        kind = "effector"
        display_name = "Min Effector"
        entrypoint = "roles:MinEffector"
        [[contributions.actions]]
        action_id = "go"
        label = "Go"

        [[contributions]]
        id = "custom_dec"
        kind = "decoder"
        display_name = "Custom Param Decoder"
        entrypoint = "roles:CustomParamDecoder"

        [[contributions]]
        id = "custom_eff"
        kind = "effector"
        display_name = "Custom Param Effector"
        entrypoint = "roles:CustomParamEffector"
        [[contributions.actions]]
        action_id = "go"
        label = "Go"

        [[contributions]]
        id = "failing_eff"
        kind = "effector"
        display_name = "Failing Effector"
        entrypoint = "roles:FailingEffector"
        [[contributions.actions]]
        action_id = "go"
        label = "Go"
    """).strip(), encoding="utf-8")
    (package / "roles.py").write_text(dedent("""
        from omnibci.sdk import (
            Decoder, Effector, EpochDetector, Filter, Paradigm, SignalSource, TriggerEmitter,
        )

        FAIL_CALLS = 0

        class MinSource(SignalSource):
            trigger_mode = "events"
            async def connect(self): pass
            async def observe(self): pass
            async def start_stream(self): pass
            async def read_chunk(self): return None
            async def stop_stream(self): pass
            async def disconnect(self): pass

        class MinDetector(EpochDetector):
            def detect(self, chunk): return ()

        class MinFilter(Filter):
            def apply(self, data, info): return data

        class MinDecoder(Decoder):
            def decode(self, window, info): return None

        class MinParadigm(Paradigm):
            def setup(self, capabilities): pass
            def present_trial(self, parameters): pass
            def render_frame(self, frame): pass
            def is_presenting(self): return False

        class MinTrigger(TriggerEmitter):
            def send(self, event_id): pass
            def clear(self): pass

        class MinEffector(Effector):
            def execute(self, command): pass
            def quiesce(self): pass

        class CustomParamDecoder(Decoder):
            def __init__(self, cfg):
                self.received = cfg
            def decode(self, window, info): return None

        class CustomParamEffector(Effector):
            def __init__(self, cfg):
                self.received = cfg
            def execute(self, command): pass
            def quiesce(self): pass

        class FailingEffector(Effector):
            def __init__(self, cfg):
                global FAIL_CALLS
                FAIL_CALLS += 1
                raise ValueError("hardware port missing")
            def execute(self, command): pass
            def quiesce(self): pass
    """).strip(), encoding="utf-8")

    kinds = ("acquisition", "epoch_detector", "filter", "decoder", "paradigm", "trigger", "effector")
    catalog = PluginCatalog({kind: lambda: [PluginRoot(package, "user", 0)] for kind in kinds})
    signal = SignalInfo(sample_rate=250.0, channels=(ChannelDescriptor(0, "Oz", channel_id="ch-0"),))

    def load(kind, cid, base, *, input_signal=None):
        desc = catalog.resolve_selection(kind, PluginSelection("example.minimal-roles", cid, "1.0.0"))
        kwargs = {"parameters": {}}
        if input_signal is not None:
            kwargs["input_signal"] = input_signal
        return PluginLoader.instantiate(desc, base, **kwargs)

    src = load("acquisition", "src", SignalSource)
    assert src.resume_mode == "restart-only"
    assert src.checkpoint() is None
    with pytest.raises(NotImplementedError):
        src.restore_checkpoint(None)

    det = load("epoch_detector", "det", EpochDetector, input_signal=signal)
    assert det.detect(None) == ()

    flt = load("filter", "flt", Filter, input_signal=signal)
    assert flt.setup() is None and flt.teardown() is None

    dec = load("decoder", "dec", Decoder, input_signal=signal)
    assert dec.setup() is None and dec.begin_epoch() is None and dec.teardown() is None
    assert dec.should_decode(None) is True

    par = load("paradigm", "par", Paradigm)
    assert par.required_refresh_rate_hz is None
    assert par.present_result(Prediction(1)) is None and par.teardown() is None

    trg = load("trigger", "trg", TriggerEmitter)
    assert trg.setup() is None and trg.teardown() is None

    eff = load("effector", "eff", Effector)
    assert eff.setup() is None and eff.teardown() is None

    custom_dec = load("decoder", "custom_dec", Decoder, input_signal=signal)
    assert type(custom_dec.received) is ProcessingContext
    assert custom_dec.received.input_signal == signal

    custom_eff = load("effector", "custom_eff", Effector)
    assert type(custom_eff.received) is PluginContext

    failing_desc = catalog.resolve_selection("effector", PluginSelection("example.minimal-roles", "failing_eff", "1.0.0"))
    with pytest.raises(PluginLoadError, match="hardware port missing"):
        PluginLoader.instantiate(failing_desc, Effector, parameters={})
    import sys
    failing_mod = sys.modules[custom_eff.__class__.__module__]
    assert failing_mod.FAIL_CALLS == 1


def test_paradigm_borrows_required_capabilities_only_during_setup():
    import dataclasses
    import inspect
    from omnibci import sdk
    from omnibci.sdk import Paradigm, ParadigmCapabilities

    parameters = list(inspect.signature(Paradigm.setup).parameters.values())
    assert [p.name for p in parameters] == ["self", "capabilities"]
    assert parameters[1].default is inspect.Parameter.empty
    assert [f.name for f in dataclasses.fields(ParadigmCapabilities)] == ["renderer", "trigger"]
    assert tuple(inspect.signature(Paradigm.teardown).parameters) == ("self",)
    assert tuple(inspect.signature(Paradigm.render_frame).parameters) == ("self", "frame")
    assert tuple(inspect.signature(Paradigm.present_result).parameters) == ("self", "prediction")
    assert len(sdk.__all__) == 29
    assert not hasattr(sdk, "FrameTiming")


def _find_forbidden_plugin_imports(package_dir, *, own_package_prefix: str | None = None) -> list[str]:
    import ast
    from pathlib import Path

    root = Path(package_dir).resolve()
    violations: list[str] = []

    def is_allowed_omnibci(module: str, names: tuple[str, ...] = ()) -> bool:
        if module == "omnibci.sdk" or module.startswith("omnibci.sdk."):
            return True
        if module == "omnibci" and names and all(name == "sdk" for name in names):
            return True
        if own_package_prefix and (
            module == own_package_prefix or module.startswith(own_package_prefix + ".")
        ):
            return True
        return False

    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(root)
        max_relative_level = len(relative.parts)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if (alias.name == "omnibci" or alias.name.startswith("omnibci.")) and not is_allowed_omnibci(
                        alias.name
                    ):
                        violations.append(f"{relative}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    if node.level > max_relative_level:
                        violations.append(
                            f"{relative}:{node.lineno}: relative import escapes plugin root (level={node.level})"
                        )
                    continue
                mod = node.module or ""
                if (mod == "omnibci" or mod.startswith("omnibci.")) and not is_allowed_omnibci(
                    mod, tuple(alias.name for alias in node.names)
                ):
                    violations.append(f"{relative}:{node.lineno}: from {mod} import ...")
    return violations


def test_all_builtin_plugin_files_only_import_public_sdk(tmp_path):
    from omnibci.infrastructure.plugin_management.catalog import PluginCatalog, vendor_plugins_dir

    vendor_root = vendor_plugins_dir().resolve()
    discovered_dirs = sorted({
        descriptor.location.resolve()
        for descriptor in PluginCatalog(plugin_dir=tmp_path).scan_all()
        if descriptor.source == "builtin"
    })
    manifest_dirs = sorted(path.parent.resolve() for path in vendor_root.rglob("manifest.toml"))
    assert discovered_dirs == manifest_dirs
    assert discovered_dirs

    scanned_files: set[str] = set()
    violations: list[str] = []
    for package_dir in discovered_dirs:
        rel_pkg = package_dir.relative_to(vendor_root)
        own_prefix = "omnibci.infrastructure.plugins." + ".".join(rel_pkg.parts)
        for py_file in package_dir.rglob("*.py"):
            if "__pycache__" not in py_file.parts:
                scanned_files.add(py_file.relative_to(vendor_root).as_posix())
        violations.extend(
            f"{rel_pkg.as_posix()}/{item}"
            for item in _find_forbidden_plugin_imports(package_dir, own_package_prefix=own_prefix)
        )

    # Guard against namespace-package omissions: acquisition entrypoints and helpers must be scanned.
    expected = {
        "acquisition/file/reader.py",
        "acquisition/file/adapter.py",
        "acquisition/neuroscan/curry8/curry8.py",
        "acquisition/neuroscan/curry8/trigger.py",
        "acquisition/neuroscan/scan45/scan45.py",
        "acquisition/neuroscan/scan45/_inpout.py",
    }
    assert expected <= scanned_files
    assert violations == []


def test_builtin_plugin_ast_guard_detects_entrypoint_and_helper_violations(tmp_path):
    import shutil
    from omnibci.infrastructure.plugin_management.catalog import vendor_plugins_dir

    sample_dir = tmp_path / "file"
    shutil.copytree(
        vendor_plugins_dir() / "acquisition" / "file",
        sample_dir,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    assert _find_forbidden_plugin_imports(sample_dir) == []

    reader = sample_dir / "reader.py"
    original_reader = reader.read_text(encoding="utf-8")
    reader.write_text(
        "from omnibci.infrastructure.config_paths import resolve_config_path\n" + original_reader,
        encoding="utf-8",
    )
    violations = _find_forbidden_plugin_imports(sample_dir)
    assert any("reader.py" in item and "omnibci.infrastructure.config_paths" in item for item in violations)
    reader.write_text(original_reader, encoding="utf-8")
    assert _find_forbidden_plugin_imports(sample_dir) == []

    adapter = sample_dir / "adapter.py"
    original_adapter = adapter.read_text(encoding="utf-8")
    adapter.write_text(
        original_adapter + "\ndef _bad():\n    from omnibci.infrastructure.acquisition.metadata import signal_info\n",
        encoding="utf-8",
    )
    helper_violations = _find_forbidden_plugin_imports(sample_dir)
    assert any("adapter.py" in item and "omnibci.infrastructure.acquisition.metadata" in item for item in helper_violations)
    adapter.write_text(original_adapter, encoding="utf-8")
    assert _find_forbidden_plugin_imports(sample_dir) == []
