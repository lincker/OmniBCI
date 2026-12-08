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
        "API_VERSION",
        "Abstention",
        "ActionCommand",
        "ChannelDescriptor",
        "Color",
        "DecodeInfo",
        "DecodeResult",
        "Decoder",
        "Effector",
        "EpochBoundary",
        "EpochDetector",
        "Filter",
        "FilterInfo",
        "FrameInfo",
        "Paradigm",
        "ParadigmCapabilities",
        "PluginContext",
        "Prediction",
        "ProcessingContext",
        "Rect",
        "RenderSurface",
        "SignalInfo",
        "SignalSource",
        "SourceCheckpoint",
        "SourceChunk",
        "SourceObservation",
        "TextureHandle",
        "TriggerEmitter",
        "TriggerOutput",
    }
    assert len(sdk.__all__) == len(set(sdk.__all__)) == len(expected_exports)
    assert set(sdk.__all__) == expected_exports
    assert sdk.API_VERSION == "1"
    assert sdk.DecodeResult == (sdk.Prediction | sdk.Abstention | None)
    assert all(
        getattr(sdk, name).__module__.startswith("omnibci.domain.")
        and getattr(sdk, name).__name__ == name
        for name in expected_exports - {"API_VERSION", "DecodeResult"}
    )
    assert not any(hasattr(sdk, name) for name in ("PluginParameters", "Renderer", "FrameTiming"))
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
    assert typing.get_type_hints(cls.__init__)["context"] is sdk.ProcessingContext
    decode_hints = typing.get_type_hints(cls.decode)
    assert decode_hints["info"] is sdk.DecodeInfo and decode_hints["return"] == sdk.DecodeResult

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
        subprocess.run(
            [
                sys.executable, "-I", "-B", "-m", "mypy",
                "--no-incremental",
                "--cache-dir", str(temp_root / "mypy-cache"),
                str(staged_author),
            ],
            cwd=temp_root,
            check=True,
            timeout=120,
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
    renderer, trigger = MagicMock(spec=sdk.RenderSurface), MagicMock(spec=sdk.TriggerOutput)
    renderer.upload_texture.side_effect = lambda pixels: sdk.TextureHandle()
    try:
        paradigm.setup(sdk.ParadigmCapabilities(renderer=renderer, trigger=trigger))
        assert renderer.upload_texture.call_count == 11
        paradigm.present_trial({"cue_target_id": 0})
        assert paradigm.render_frame(sdk.FrameInfo(elapsed_seconds=0.0)) is None
        trigger.send.assert_called_once_with(11)
    finally:
        paradigm.teardown()
    assert renderer.release_texture.call_count == 11
    command10_decoder = catalog.resolve_selection(
        "decoder", PluginSelection("omnibci.command10_fbcca", "default", "0.1.0"),
    )
    assert (command10.location / "targets.py").read_bytes() == (command10_decoder.location / "targets.py").read_bytes()
    signal = sdk.SignalInfo(sample_rate=250, channels=(
        sdk.ChannelDescriptor(0, "Oz", channel_id="oz", signal_type="eeg", unit="uV"),
    ))
    decoder = PluginLoader.instantiate(command10_decoder, sdk.Decoder, parameters={}, input_signal=signal)
    try:
        decoder.setup()
        time = np.arange(1000) / signal.sample_rate
        for target_id in range(1, 11):
            frequency = 8 + .8 * (target_id - 1)
            phase = ((target_id - 1) % 4) * np.pi / 2
            data = sum(np.sin(h * (2 * np.pi * frequency * time + phase)) / h for h in range(1, 6))[None, :]
            decoder.begin_epoch()
            assert decoder.decode(data, sdk.DecodeInfo(is_final=False)).target_id == target_id
    finally:
        decoder.teardown()
    host_version = metadata.version("omnibci")
    print(
        f"Installed wheel verified (omnibci {host_version}, {sys.platform}/{platform.machine()}, "
        f"fixture sha256={fixture_sha256[:12]}): {len(contributions)} API v1 contributions, "
        "29 SDK exports, mypy starter check, 7-role 1.0 fixture replay, author CLI, "
        "321 Classic40 frames, 11 Command10 textures and 10 FBCCA target predictions"
    )


if __name__ == "__main__":
    main()
