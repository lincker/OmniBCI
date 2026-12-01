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
    ("SourceObservation", "acquisition"), ("SourceCheckpoint", "acquisition"),
    ("Filter", "algorithm"), ("EpochBoundary", "algorithm"),
    ("Decoder", "algorithm"), ("Prediction", "algorithm"),
    ("EpochDetector", "algorithm"), ("Paradigm", "paradigm"),
    ("Effector", "effector"), ("RenderSurface", "renderer"), ("TriggerOutput", "acquisition"),
    ("TextureHandle", "renderer"), ("Rect", "renderer"), ("Color", "renderer"),
])
def test_sdk_reexports_existing_contract_types(name, module):
    from omnibci import sdk

    domain_module = importlib.import_module(f"omnibci.domain.ports.{module}")
    assert getattr(sdk, name) is getattr(domain_module, name)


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


def _run_sdk_filter(parameters, resource_root, input_signal, output):
    from collections.abc import Mapping
    from pathlib import Path
    import numpy as np
    from omnibci.sdk import Filter, SignalInfo

    class GainFilter(Filter):
        def __init__(self, *, parameters: Mapping[str, object], resource_root: Path,
                     input_signal: SignalInfo):
            self.gain = parameters["gain"]
            self.input_signal = input_signal

        def apply(self, data, *, pre_trigger_data):
            return data * self.gain

    plugin = GainFilter(parameters=parameters, resource_root=resource_root, input_signal=input_signal)
    data = plugin.apply(np.ones((2, 2)), pre_trigger_data=None)
    output.send((data.tolist(), plugin.input_signal))
    output.close()


@pytest.mark.integration
def test_sdk_inputs_work_across_spawn(tmp_path):
    from omnibci.sdk import ChannelDescriptor, SignalInfo
    signal = SignalInfo(sample_rate=250, channels=(
        ChannelDescriptor(0, "Oz", channel_id="oz"),
        ChannelDescriptor(1, "O1", channel_id="o1"),
    ))
    context = mp.get_context("spawn")
    incoming, outgoing = context.Pipe(duplex=False)
    process = context.Process(target=_run_sdk_filter, args=({"gain": 2}, tmp_path, signal, outgoing))
    try:
        process.start()
        outgoing.close()
        assert incoming.poll(15)
        data, received = incoming.recv()
        process.join(timeout=15)
        assert process.exitcode == 0
        assert data == [[2.0, 2.0], [2.0, 2.0]]
        assert received == signal
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        if process.pid is not None:
            process.close()
        incoming.close()
        outgoing.close()


def test_paradigm_borrows_required_capabilities_only_during_setup():
    import inspect
    from omnibci import sdk
    from omnibci.sdk import Paradigm

    parameters = inspect.signature(Paradigm.setup).parameters
    for name in ("renderer", "trigger"):
        assert parameters[name].kind is inspect.Parameter.KEYWORD_ONLY
        assert parameters[name].default is inspect.Parameter.empty
    assert tuple(inspect.signature(Paradigm.teardown).parameters) == ("self",)
    assert tuple(inspect.signature(Paradigm.render_frame).parameters) == ("self", "elapsed_seconds")
    assert len(sdk.__all__) == 18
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
