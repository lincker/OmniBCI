"""Run with python -I after installing a built wheel, without a checkout import."""
from importlib import metadata, resources
import hashlib
import json
from pathlib import Path
import platform
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import typing
from unittest.mock import MagicMock

import numpy as np
import omnibci
from omnibci import sdk
from omnibci.domain.ports.acquisition import TriggerOutput
from omnibci.domain.ports.renderer import RenderSurface, TextureHandle

from omnibci.application.plugin_management.schema import validate_parameters
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.infrastructure.plugin_management.loader import PluginLoader
from omnibci.infrastructure.plugin_management.catalog import PluginCatalog, PluginRoot, vendor_plugins_dir
from omnibci.infrastructure.plugins.paradigms.classic40SSVEP.frame_pack import FramePack


def main():
    checkout = Path(__file__).resolve().parents[2]
    installed_paths = [Path(path).resolve() for path in omnibci.__path__]
    assert installed_paths and all(
        not path.is_relative_to(checkout / "omnibci") for path in installed_paths
    ), ("Wheel smoke test can import the source checkout instead of the installed package", installed_paths)
    vendor = vendor_plugins_dir()
    kinds = ("acquisition", "decoder", "epoch_detector", "filter", "paradigm", "trigger", "effector")
    catalog = PluginCatalog({kind: lambda: [PluginRoot(vendor, "builtin", 100)] for kind in kinds})
    contributions = []
    for kind in kinds:
        selected = catalog.list_contributions(kind)
        assert selected, f"Installed wheel contains no {kind} contributions"
        for contribution in selected:
            assert contribution.manifest_path.is_file()
            assert contribution.api_version == "1"
            assert contribution.configuration_version == 1
            assert contribution.configuration_schema is not None
            validate_parameters(contribution.configuration_schema, {})
        contributions.extend(selected)
    assert len(contributions) == 13, len(contributions)
    expected_exports = {
        "Abstention",
        "ChannelDescriptor",
        "Decoder",
        "Effector",
        "EpochBoundary",
        "EpochDetector",
        "Filter",
        "Paradigm",
        "Prediction",
        "SignalInfo",
        "SignalSource",
        "SourceChunk",
        "TriggerEmitter",
    }
    assert len(sdk.__all__) == len(set(sdk.__all__)) == len(expected_exports) == 13
    assert set(sdk.__all__) == expected_exports
    assert {name for name in dir(sdk) if not name.startswith("_")} == expected_exports
    assert all(
        getattr(sdk, name).__module__.startswith("omnibci.domain.")
        and getattr(sdk, name).__name__ == name
        for name in expected_exports
    )
    assert not any(hasattr(sdk, name) for name in (
        "API_VERSION", "PluginContext", "ProcessingContext", "FilterInfo", "DecodeInfo",
        "DecodeResult", "FrameInfo", "ParadigmCapabilities", "ActionCommand",
        "RenderSurface", "TriggerOutput", "TextureHandle", "Color", "Rect",
        "SourceObservation", "SourceCheckpoint", "PluginParameters", "Renderer", "FrameTiming",
    ))
    assert resources.files("omnibci").joinpath("py.typed").is_file()
    # Isolated subprocess verifies omnibci.sdk imports cleanly without server, device, or render modules.
    sdk_isolation_code = "\n".join([
        "import sys, typing",
        "for b in ('omnibci.infrastructure', 'omnibci.presentation', 'fastapi', 'uvicorn', 'glfw', 'moderngl', 'OpenGL'):",
        "    sys.modules[b] = None",
        "import omnibci.sdk as sdk",
        "for cls, meth in (",
        "    (sdk.SignalSource, 'read_chunk'), (sdk.Filter, 'apply'), (sdk.Decoder, 'decode'),",
        "    (sdk.EpochDetector, 'detect'), (sdk.Paradigm, 'setup'), (sdk.Paradigm, 'render_frame'),",
        "    (sdk.Paradigm, 'present_result'), (sdk.TriggerEmitter, 'send'), (sdk.Effector, 'execute'),",
        "):",
        "    typing.get_type_hints(getattr(cls, meth))",
    ])
    subprocess.run([sys.executable, "-I", "-B", "-c", sdk_isolation_code], check=True, timeout=60)
    # Verify bundled starter decoder type hints and external mypy static checking against the installed wheel.
    starter_decoder = checkout / "examples" / "decoder_plugin" / "decoder.py"
    assert starter_decoder.is_file(), f"Missing external starter decoder: {starter_decoder}"
    starter_ns: dict[str, object] = {}
    exec(compile(starter_decoder.read_text(encoding="utf-8"), str(starter_decoder), "exec"), starter_ns)
    cls = starter_ns["OzPolarityDemo"]
    assert typing.get_type_hints(cls.__init__)["input_signal"] is sdk.SignalInfo
    decode_hints = typing.get_type_hints(cls.decode)
    assert decode_hints["is_final"] is bool and decode_hints["return"] == (sdk.Prediction | None)

    # Require archived 1.0 compatibility fixture, profiles, and self-contained runner; verify digest before replay.
    fixture_dir = checkout / "tests" / "fixture" / "plugin_sdk_v1"
    expectations_path = fixture_dir / "expectations.json"
    profiles_dir = fixture_dir / "profiles"
    fixture_runner = checkout / "tests" / "infrastructure" / "test_sdk_v1_compatibility_fixture.py"
    assert expectations_path.is_file(), f"Missing 1.0 fixture expectations: {expectations_path}"
    assert profiles_dir.is_dir(), f"Missing archived 1.0 profiles: {profiles_dir}"
    assert fixture_runner.is_file(), f"Missing 1.0 fixture runner: {fixture_runner}"
    fixture_meta = json.loads(expectations_path.read_text(encoding="utf-8"))
    fixture_zip = fixture_dir / fixture_meta["archive"]
    assert fixture_zip.is_file(), f"Missing 1.0 fixture archive: {fixture_zip}"
    fixture_sha256 = hashlib.sha256(fixture_zip.read_bytes()).hexdigest()
    assert fixture_sha256 == fixture_meta["sha256"], (fixture_sha256, fixture_meta["sha256"])

    entrypoint, = [item for item in metadata.distribution("omnibci").entry_points
                   if item.group == "console_scripts" and item.name == "omnibci-plugin"]
    from omnibci.plugin_cli import main as plugin_main
    assert entrypoint.load() is plugin_main
    # Source files are inputs only; isolated Python must execute the installed CLI, mypy, and fixture replay.
    with TemporaryDirectory(prefix="omnibci-wheel-") as temporary:
        temp_root = Path(temporary)
        staged_author = temp_root / "author" / "decoder.py"
        staged_author.parent.mkdir(parents=True)
        shutil.copy2(starter_decoder, staged_author)
        minimal_plugin_dir = temp_root / "minimal_plugin"
        minimal_plugin_dir.mkdir(parents=True)
        (minimal_plugin_dir / "manifest.toml").write_text(
            """\
manifest_version = 1

[package]
id = "minimal_typed"
publisher = "example"
version = "1.0.0"
api_version = "1"

[[contributions]]
id = "src"
kind = "acquisition"
entrypoint = "plugin:MinimalSource"
display_name = "Minimal Source"

[[contributions]]
id = "dec"
kind = "decoder"
entrypoint = "plugin:MinimalDecoder"
display_name = "Minimal Decoder"

[[contributions]]
id = "stim"
kind = "paradigm"
entrypoint = "plugin:MinimalParadigm"
display_name = "Minimal Paradigm"
trial_schema = "trial.schema.json"

[[contributions]]
id = "eff"
kind = "effector"
entrypoint = "plugin:MinimalEffector"
display_name = "Minimal Effector"

[[contributions.actions]]
action_id = "act"
label = "Act"
""",
            encoding="utf-8",
        )
        (minimal_plugin_dir / "trial.schema.json").write_text(
            '{"type": "object", "properties": {}, "additionalProperties": false}',
            encoding="utf-8",
        )
        minimal_code_path = minimal_plugin_dir / "plugin.py"
        minimal_code_path.write_text(
            """\
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from numpy.typing import NDArray
from omnibci.sdk import (
    ChannelDescriptor,
    Decoder,
    Effector,
    Paradigm,
    Prediction,
    SignalInfo,
    SignalSource,
    SourceChunk,
)


class MinimalSource(SignalSource):
    trigger_mode = "events"

    async def connect(self) -> None:
        _ = self.parameters.get("port")
        _ = self.resource_root / "cal.txt"

    async def observe(self) -> SignalInfo:
        return SignalInfo(250, (ChannelDescriptor("Oz"),))

    async def start_stream(self) -> None:
        return None

    async def read_chunk(self) -> SourceChunk | None:
        return None

    async def stop_stream(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


class MinimalDecoder(Decoder):
    def decode(self, filtered_window: NDArray, is_final: bool = False) -> Prediction | None:
        rate: float = self.input_signal.sample_rate
        root: Path = self.resource_root
        params: dict[str, object] = self.parameters
        _ = (rate, root, params, is_final)
        return Prediction(1) if filtered_window.shape[1] > 0 else None


class MinimalParadigm(Paradigm):
    def setup(self, renderer: Any, trigger: Any) -> None:
        self._renderer = renderer
        self._trigger = trigger
        _ = (self.parameters, self.resource_root)

    def present_trial(self, parameters: Mapping[str, object]) -> None:
        self._trigger.send(1)

    def render_frame(self, elapsed_seconds: float) -> None:
        self._renderer.clear((0.0, 0.0, 0.0, 1.0))

    def is_presenting(self) -> bool:
        return False


class MinimalEffector(Effector):
    def execute(self, action_id: str, confidence: float | None = None) -> None:
        root: Path = self.resource_root
        params: dict[str, object] = self.parameters
        _ = (action_id, confidence, root, params)

    def quiesce(self) -> None:
        return None
""",
            encoding="utf-8",
        )
        subprocess.run(
            [
                sys.executable, "-I", "-B", "-m", "mypy",
                "--no-incremental",
                "--check-untyped-defs",
                "--cache-dir", str(temp_root / "mypy-cache"),
                str(staged_author),
                str(minimal_code_path),
            ],
            cwd=temp_root,
            check=True,
            timeout=120,
        )
        subprocess.run(
            [sys.executable, "-I", "-B", "-m", "omnibci.plugin_cli", "validate", str(minimal_plugin_dir)],
            cwd=temp_root,
            check=True,
            timeout=60,
        )

        replay_root = temp_root / "replay"
        staged_runner = replay_root / "tests" / "infrastructure" / fixture_runner.name
        staged_runner.parent.mkdir(parents=True)
        shutil.copy2(fixture_runner, staged_runner)
        shutil.copytree(fixture_dir, replay_root / "tests" / "fixture" / "plugin_sdk_v1")
        pytest_ini = replay_root / "pytest.ini"
        pytest_ini.write_text("[pytest]\nasyncio_mode = strict\n", encoding="utf-8")
        subprocess.run(
            [sys.executable, "-I", "-B", "-m", "pytest", "-q", "-c", str(pytest_ini), str(staged_runner)],
            cwd=replay_root,
            check=True,
            timeout=120,
        )

        starter = str(checkout / "examples/decoder_plugin")
        command = [sys.executable, "-I", "-B", "-m", "omnibci.plugin_cli"]
        validated = subprocess.run(command + ["validate", starter], cwd=temporary,
                                   check=True, capture_output=True, text=True, timeout=60)
        packaged = subprocess.run(command + ["package", starter, "--output", str(temp_root / "starter.zip")],
                                  cwd=temporary, check=True, capture_output=True, text=True, timeout=60)
        assert json.loads(validated.stdout) == json.loads(packaged.stdout)
    from omnibci.application.configuration.definitions import ENGINE_SETTING_DEFAULTS, MODULE_SETTING_DEFAULTS
    from omnibci.application.configuration.models import EngineSettings, ModuleActivation
    EngineSettings(ENGINE_SETTING_DEFAULTS)
    for module, settings in MODULE_SETTING_DEFAULTS.items():
        ModuleActivation(module, settings, ())
    resource = resources.files("omnibci.infrastructure.plugins.paradigms.classic40SSVEP").joinpath(
        "resource", "classic40_ssvep.ofp",
    )
    # FramePack checks the complete archive manifest and verifies hashes while
    # reading every frame; no renderer or OpenGL context is created.
    with resources.as_file(resource) as path, FramePack(path) as pack:
        assert pack.idle_frame.shape == (990, 1920, 1)
        assert sum(1 for _ in pack.iter_stimulation_frames()) == 240
        assert sum(1 for _ in pack.iter_cue_frames()) == 40
        assert sum(1 for _ in pack.iter_result_frames()) == 40
    command10 = catalog.resolve_selection(
        "paradigm", PluginSelection("omnibci.command10_ssvep", "default", "0.1.0"),
    )
    paradigm = PluginLoader.instantiate(command10, sdk.Paradigm, parameters={})
    renderer, trigger = MagicMock(spec=RenderSurface), MagicMock(spec=TriggerOutput)
    renderer.upload_texture.side_effect = lambda pixels: TextureHandle()
    try:
        paradigm.setup(renderer, trigger)
        assert renderer.upload_texture.call_count == 11
        paradigm.present_trial({"cue_target_id": 0})
        assert paradigm.render_frame(0.0) is None
        trigger.send.assert_called_once_with(11)
    finally:
        paradigm.teardown()
    assert renderer.release_texture.call_count == 11
    command10_decoder = catalog.resolve_selection(
        "decoder", PluginSelection("omnibci.command10_fbcca", "default", "0.1.0"),
    )
    assert (command10.location / "targets.py").read_bytes() == (command10_decoder.location / "targets.py").read_bytes()
    signal = sdk.SignalInfo(sample_rate=250, channels=(sdk.ChannelDescriptor("Oz"),))
    decoder = PluginLoader.instantiate(command10_decoder, sdk.Decoder, parameters={}, input_signal=signal)
    try:
        decoder.setup()
        time = np.arange(1000) / signal.sample_rate
        for target_id in range(1, 11):
            frequency = 8 + .8 * (target_id - 1)
            phase = ((target_id - 1) % 4) * np.pi / 2
            data = sum(np.sin(h * (2 * np.pi * frequency * time + phase)) / h for h in range(1, 6))[None, :]
            decoder.begin_epoch()
            assert decoder.decode(data, False).target_id == target_id
    finally:
        decoder.teardown()
    host_version = metadata.version("omnibci")
    print(
        f"Installed wheel verified (omnibci {host_version}, {sys.platform}/{platform.machine()}, "
        f"fixture sha256={fixture_sha256[:12]}): {len(contributions)} API v1 contributions, "
        "13 SDK exports, mypy starter check, 7-role 1.0 fixture replay, author CLI, "
        "321 Classic40 frames, 11 Command10 textures and 10 FBCCA target predictions"
    )


if __name__ == "__main__":
    main()
