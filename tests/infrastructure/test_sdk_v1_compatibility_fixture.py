"""Verify the archived Plugin API v1.0 seven-role compatibility fixture across owning hosts."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from queue import Queue
import re
import shutil
from unittest.mock import patch

import numpy as np
from packaging.version import Version
import pytest

from omnibci.application.commands.actuation_commands import intent_from_trial
from omnibci.application.configuration.models import PluginProfile
from omnibci.application.configuration.service import ConfigurationService
from omnibci.application.events import CommandRequest, TrialOutcome
from omnibci.application.plugin_management.identity import PluginSelection
from omnibci.application.source_metadata import descriptor_layout
from omnibci.domain.channel_mapping import compile_processing_plan
from omnibci.domain.ports.acquisition import SignalSource
from omnibci.domain.ports.algorithm import Decoder, EpochDetector, Filter
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import SignalInfo
from omnibci.infrastructure.acquisition.acquisition import AcquisitionCommand, AcquisitionRuntime
from omnibci.infrastructure.actuation.actuator import Actuator
from omnibci.infrastructure.actuation.application import Actuation
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.plugin_management import preparation as preparation_module
from omnibci.infrastructure.plugin_management.catalog import CatalogConfigurationAdapter, PluginCatalog
from omnibci.infrastructure.plugin_management.loader import PluginLoadError
from omnibci.infrastructure.plugin_management.preparation import PluginArtifactPreparer
from omnibci.infrastructure.plugin_management.project_tools import package_project, validate_project
from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin_bundle
from omnibci.infrastructure.plugin_management.store import ManagedPluginPackageStore
from omnibci.infrastructure.repositories.configuration_repository import TomlConfigurationRepository
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessor
from omnibci.infrastructure.stimulation.application import _prediction_from_feedback
from omnibci.infrastructure.stimulation.stimulator import Stimulator
from omnibci.domain.ports.renderer import ColorLike, RectLike, TextureHandle, coerce_color, coerce_rect
from omnibci.shared.events import Event, EventType

FIXTURE_DIR = Path(__file__).resolve().parents[1] / "fixture" / "plugin_sdk_v1"
ARCHIVE_PATH = FIXTURE_DIR / "compat-kit-1.0.0.zip"
EXPECTATIONS_PATH = FIXTURE_DIR / "expectations.json"
ARCHIVED_PROFILES_DIR = FIXTURE_DIR / "profiles"


class _SpyBus:
    def __init__(self) -> None:
        self.events: list[Event] = []

    def put_event(self, event: Event) -> None:
        self.events.append(event)


def _make_actuation_app(actuator: Actuator) -> Actuation:
    app = Actuation.__new__(Actuation)
    app._runtime_snapshot = {
        "CONFIG.generation": "compat-gen-1",
        "CONFIG.operation_id": "compat-op-1",
        "CONFIG.module_revisions": {"actuation": "a" * 64},
    }
    app.event_bus = _SpyBus()
    app.command_queue = Queue(maxsize=1)
    app.actuator = actuator
    app._heartbeat_interval = 0.01
    app._max_command_age = 0.0
    app.should_stop = False
    app._stop_event = None
    app._paused = False
    app._settlement_tasks = set()
    app._settlement_lock = asyncio.Lock()
    app._device_executor = None
    app._device_ready = False
    app._outputs_settled = False
    app._settlement_error = None
    return app


def _events_of_type(bus: _SpyBus, event_type: EventType) -> list[Event]:
    return [event for event in bus.events if event.type == event_type]


class _TestRenderSurface:
    """Deterministic RenderSurface + host lifecycle double without a display server."""

    def __init__(self, *, viewport: tuple[int, int] = (1920, 1080), rate: float = 60.0) -> None:
        self._viewport = viewport
        self._rate = rate
        self._open = False
        self._frames_left = 0
        self.uploaded = 0
        self.released = 0
        self.clears = 0
        self.draws = 0
        self.on_first_poll = None

    def initialize(self, width: int, height: int, title: str) -> None:
        self._open = True
        self._frames_left = 2

    def shutdown(self) -> None:
        self._open = False

    def should_close(self) -> bool:
        return self._frames_left <= 0

    def poll_events(self) -> None:
        if self.on_first_poll is not None:
            callback, self.on_first_poll = self.on_first_poll, None
            callback()

    def end_frame(self) -> None:
        self._frames_left -= 1

    @property
    def viewport_size(self) -> tuple[int, int]:
        return self._viewport

    def refresh_rate_hz(self) -> float | None:
        return self._rate

    def upload_texture(self, image) -> TextureHandle:
        self.uploaded += 1
        return TextureHandle()

    def release_texture(self, handle: TextureHandle) -> None:
        self.released += 1

    def clear(self, color: ColorLike = (0.0, 0.0, 0.0, 1.0)) -> None:
        coerce_color(color)
        self.clears += 1

    def draw_texture(self, handle: TextureHandle, rect: RectLike) -> None:
        coerce_rect(rect)
        self.draws += 1

    def draw_rect(self, rect: RectLike, color: ColorLike) -> None:
        coerce_rect(rect)
        coerce_color(color)
        self.draws += 1


def _install_fixture_environment(tmp_path: Path, monkeypatch):
    expectations = json.loads(EXPECTATIONS_PATH.read_text(encoding="utf-8"))
    actual_sha256 = hashlib.sha256(ARCHIVE_PATH.read_bytes()).hexdigest()
    assert actual_sha256 == expectations["sha256"]

    plugin_dir = tmp_path / "plugins"
    config_dir = tmp_path / "config"
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_dir))
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_dir))

    store = ManagedPluginPackageStore(plugin_dir)
    installed = store.install_archive(ARCHIVE_PATH)
    assert installed.package.sha256 == expectations["sha256"]
    store.set_enabled(expectations["package_id"], expectations["version"], True)

    # Replay archived 1.0 repository current.toml files directly without invoking the current writer.
    copied_profiles_dir = config_dir / "plugin-profiles"
    shutil.copytree(ARCHIVED_PROFILES_DIR, copied_profiles_dir)
    archived_bytes = {
        pid: (ARCHIVED_PROFILES_DIR / pid / "current.toml").read_bytes()
        for pid in expectations["profile_ids"]
    }

    repo = TomlConfigurationRepository(config_dir)
    service = ConfigurationService(repo, CatalogConfigurationAdapter(PluginCatalog()))
    saved_profiles: dict[str, PluginProfile] = {}
    for pid in expectations["profile_ids"]:
        loaded = repo.get_profile(pid)
        assert loaded.revision >= 1
        saved_profiles[loaded.kind] = loaded
    assert set(saved_profiles) == {
        "acquisition", "epoch_detector", "filter", "decoder", "paradigm", "trigger", "effector",
    }
    return expectations, store, service, saved_profiles, config_dir, archived_bytes


def _prepare_module_snapshot(
    store: ManagedPluginPackageStore,
    service: ConfigurationService,
    module: str,
    bindings: list[dict],
    settings: dict | None = None,
):
    module_settings = {**service.default_module_settings(module), **(settings or {})}
    activation = service.propose(module, bindings, settings=module_settings)
    service.validate_module(activation)
    service.repository.save_module(activation, expected_revision=None)
    raw_snapshot = service.materialize(service.selected_configuration((module,)))
    preparer = PluginArtifactPreparer(store)
    return preparer.prepare_snapshot(raw_snapshot, (module,))


@pytest.mark.asyncio
async def test_v1_0_compatibility_fixture_runs_all_seven_roles_through_owning_hosts(tmp_path, monkeypatch):
    expectations, store, service, profiles, config_dir, archived_bytes = _install_fixture_environment(
        tmp_path, monkeypatch,
    )
    expected = expectations["expected"]

    # 1. Acquisition host: load archived SignalSource, check path resolution, unit normalization & checkpoint.
    acq_snapshot = _prepare_module_snapshot(
        store,
        service,
        "acquisition",
        [{"slot": "acquisition.source", "profile_id": profiles["acquisition"].profile_id}],
    )
    source = load_configured_plugin_bundle(
        acq_snapshot, "acquisition.source", "acquisition", SignalSource,
    ).instance
    assert source.asset_text == expected["asset_text"]
    assert Path(source.data_path) == (config_dir / "recordings" / "sample.cnt").resolve()

    sink_items: list[SignalChunk] = []

    class _Sink:
        def __init__(self, target: list[SignalChunk]) -> None:
            self._target = target

        def put_data(self, item) -> None:
            if isinstance(item, SignalChunk):
                self._target.append(item)

    acq_events: list[Event] = []
    runtime = AcquisitionRuntime(
        source,
        Queue(),
        _Sink(sink_items),
        type("Bus", (), {"put_event": staticmethod(acq_events.append)})(),
        source_id="example.compat_kit/source@1.0.0",
        generation="compat-gen-1",
    )
    await runtime._on_connect()
    try:
        meta = await runtime._on_get_metadata()
        observation_info = descriptor_layout(meta["descriptor"])
        assert observation_info.sample_rate == 250.0
        assert observation_info.channels[0].unit == expected["source_unit_normalized"]

        runtime._processing_receipt = object()
        await runtime._on_start_stream()
        assert runtime.fetch_task is not None
        await runtime.fetch_task
        await runtime._on_stop_stream()
        assert len(sink_items) == 4

        # Verify EOF checkpoint captures cursor=4 and yields zero additional chunks on restore.
        runtime._configuration_command(
            AcquisitionCommand.get_checkpoint,
            CommandRequest("cp-get-eof", {"generation": "compat-gen-1", "expected_revision": None, "engine_revision": None}),
        )
        eof_cp = acq_events[-1].data
        assert eof_cp.ok is True and eof_cp.data["checkpoint"]["state"] == {"cursor": 4}
        runtime._configuration_command(
            AcquisitionCommand.restore_checkpoint,
            CommandRequest(
                "cp-restore-eof",
                {
                    "generation": "compat-gen-1",
                    "expected_revision": None,
                    "engine_revision": None,
                    "checkpoint": eof_cp.data["checkpoint"],
                },
            ),
        )
        assert acq_events[-1].data.ok is True
        await runtime._on_start_stream()
        await runtime.fetch_task
        await runtime._on_stop_stream()
        assert len(sink_items) == 4

        # Restore a midstream checkpoint (cursor=2) from EOF: a no-op restore yields 0 chunks instead of 2.
        midstream_cp = {**eof_cp.data["checkpoint"], "state": {"cursor": 2}}
        resumed_from_eof: list[SignalChunk] = []
        runtime.data_manager = _Sink(resumed_from_eof)
        runtime._configuration_command(
            AcquisitionCommand.restore_checkpoint,
            CommandRequest(
                "cp-restore-mid-eof",
                {
                    "generation": "compat-gen-1",
                    "expected_revision": None,
                    "engine_revision": None,
                    "checkpoint": midstream_cp,
                },
            ),
        )
        assert acq_events[-1].data.ok is True
        await runtime._on_start_stream()
        await runtime.fetch_task
        await runtime._on_stop_stream()
        assert len(resumed_from_eof) == 2
        for got, want in zip(resumed_from_eof, sink_items[2:], strict=True):
            assert got.samples.dtype == want.samples.dtype
            assert np.array_equal(got.samples, want.samples)
            assert np.array_equal(got.events, want.events)
    finally:
        await runtime._on_disconnect()

    # Also restore the midstream checkpoint on a fresh source (cursor=0): a no-op restore would replay all 4 chunks.
    fresh_source = load_configured_plugin_bundle(
        acq_snapshot, "acquisition.source", "acquisition", SignalSource,
    ).instance
    resumed_from_fresh: list[SignalChunk] = []
    fresh_events: list[Event] = []
    fresh_runtime = AcquisitionRuntime(
        fresh_source,
        Queue(),
        _Sink(resumed_from_fresh),
        type("Bus", (), {"put_event": staticmethod(fresh_events.append)})(),
        source_id="example.compat_kit/source@1.0.0",
        generation="compat-gen-1",
    )
    await fresh_runtime._on_connect()
    try:
        fresh_runtime._processing_receipt = object()
        fresh_runtime._configuration_command(
            AcquisitionCommand.restore_checkpoint,
            CommandRequest(
                "cp-restore-mid-fresh",
                {
                    "generation": "compat-gen-1",
                    "expected_revision": None,
                    "engine_revision": None,
                    "checkpoint": midstream_cp,
                },
            ),
        )
        assert fresh_events[-1].data.ok is True
        await fresh_runtime._on_start_stream()
        assert fresh_runtime.fetch_task is not None
        await fresh_runtime.fetch_task
        await fresh_runtime._on_stop_stream()
        assert len(resumed_from_fresh) == 2
        for got, want in zip(resumed_from_fresh, sink_items[2:], strict=True):
            assert got.samples.dtype == want.samples.dtype
            assert np.array_equal(got.samples, want.samples)
            assert np.array_equal(got.events, want.events)
    finally:
        await fresh_runtime._on_disconnect()

    # 2. Processing host: drive waiting -> Prediction -> early Abstention -> unmarked trailing chunk.
    proc_snapshot = _prepare_module_snapshot(
        store,
        service,
        "processing",
        [
            {"slot": "processing.epoch_detector", "profile_id": profiles["epoch_detector"].profile_id},
            {"slot": "processing.filter.00000000-0000-0000-0000-000000000001", "profile_id": profiles["filter"].profile_id},
            {"slot": "processing.decoder", "profile_id": profiles["decoder"].profile_id},
        ],
    )
    plan = compile_processing_plan(observation_info, profiles["decoder"].processing_input)
    mapped_signal = SignalInfo(sample_rate=plan.source.sample_rate, channels=plan.output_channels)
    detector = load_configured_plugin_bundle(
        proc_snapshot, "processing.epoch_detector", "epoch_detector", EpochDetector, input_signal=mapped_signal,
    ).instance
    filt = load_configured_plugin_bundle(
        proc_snapshot, "processing.filter.00000000-0000-0000-0000-000000000001", "filter", Filter, input_signal=mapped_signal,
    ).instance
    decoder = load_configured_plugin_bundle(
        proc_snapshot, "processing.decoder", "decoder", Decoder, input_signal=mapped_signal,
    ).instance
    assert decoder.asset_text == expected["asset_text"]

    published: list[Event] = []
    data_manager = DataManager(Queue())
    processor = SignalProcessor(
        detector,
        decoder,
        Queue(),
        data_manager,
        type("Bus", (), {"put_event": staticmethod(published.append)})(),
        filters=[filt],
        sample_rate=mapped_signal.sample_rate,
        generation="compat-gen-1",
    )
    processor._input_attached = True
    try:
        for signal_chunk in sink_items:
            data_manager.put_data(signal_chunk)
        for _ in range(len(sink_items)):
            await processor._current_state.run()
    finally:
        processor._close_pipelines()

    assert filt.setup_count == 1 and filt.teardown_count == 1
    assert decoder.setup_count == 1 and decoder.teardown_count == 1
    assert decoder.begin_count == 2
    assert detector.seen_dtypes == ["int64"] * 4
    assert [list(call) for call in decoder.calls] == expected["decoder_calls"]

    trial_events = [ev.data for ev in published if ev.type is EventType.TrialCompleted]
    epoch_events = [ev.data for ev in published if ev.type is EventType.EpochProcessed]
    assert len(trial_events) == 1
    outcome: TrialOutcome = trial_events[0]
    assert [{
        "target_id": outcome.classification.target_id,
        "event_id": outcome.classification.event_id,
        "confidence": outcome.classification.confidence,
        "forced": outcome.classification.forced,
    }] == expected["trials"]
    assert [{
        "epoch_number": ep.epoch_number,
        "status": ep.status,
        "reason": ep.reason,
        "sample_count": ep.sample_count,
        "detail": ep.detail,
    } for ep in epoch_events] == expected["epochs"]

    # 3. Stimulation host: run Paradigm + Trigger through Stimulator and RenderLoop.
    stim_snapshot = _prepare_module_snapshot(
        store,
        service,
        "stimulation",
        [
            {"slot": "stimulation.paradigm", "profile_id": profiles["paradigm"].profile_id},
            {"slot": "stimulation.trigger", "profile_id": profiles["trigger"].profile_id},
        ],
    )
    surface = _TestRenderSurface()
    stimulator = Stimulator(settings_snapshot=stim_snapshot)
    recorded_paradigm = None
    recorded_trigger = None

    def _drive_trial_and_feedback():
        nonlocal recorded_paradigm, recorded_trigger
        recorded_paradigm = stimulator.paradigm
        recorded_trigger = stimulator.trigger
        stimulator.present_trial({"cue": 1})
        assert stimulator.is_presenting is True
        stimulator.present_result(_prediction_from_feedback(outcome))
        assert stimulator.is_presenting is False

    surface.on_first_poll = _drive_trial_and_feedback
    with patch("omnibci.infrastructure.stimulation.stimulator._create_renderer", return_value=surface):
        await stimulator.start_async()

    assert recorded_paradigm is not None and recorded_trigger is not None
    assert recorded_paradigm.asset_text == expected["asset_text"]
    assert recorded_paradigm.observed_viewport == (1920, 1080)
    assert recorded_paradigm.observed_rate == 60.0
    assert recorded_paradigm.trials == expected["paradigm_trials"]
    assert [list(r) for r in recorded_paradigm.results] == expected["paradigm_results"]
    assert len(recorded_paradigm.frames) == 2
    assert surface.uploaded == 1 and surface.released == 1
    assert [list(ev) for ev in recorded_trigger.events] == expected["trigger_events"]

    # 4. Actuation host: route the decoded TrialOutcome to the mapped Effector.
    act_snapshot = _prepare_module_snapshot(
        store,
        service,
        "actuation",
        [{"slot": "actuation.effector", "profile_id": profiles["effector"].profile_id}],
    )
    actuator = Actuator(settings_snapshot=act_snapshot)
    actuator.setup()
    loaded_effector = actuator.effector
    assert loaded_effector is not None and loaded_effector.asset_text == expected["asset_text"]

    app = _make_actuation_app(actuator)
    app._enqueue_command(Event(EventType.ActuationCommand, intent_from_trial(outcome).to_dict()))
    await app.execute_command()
    acks = _events_of_type(app.event_bus, EventType.ActuationAck)
    assert len(acks) == 1 and acks[0].data["status"] == "ok"
    assert [list(cmd) for cmd in loaded_effector.commands] == expected["effector_commands"]

    actuator.quiesce()
    actuator.teardown()
    assert loaded_effector.setup_count == 1
    assert loaded_effector.quiesce_count == 1
    assert loaded_effector.teardown_count == 1

    # Confirm all seven archived 1.0 Profile files remained byte-for-byte unchanged during replay.
    for pid, original in archived_bytes.items():
        assert (config_dir / "plugin-profiles" / pid / "current.toml").read_bytes() == original


def test_future_minor_host_engine_requirement_fails_preparation_before_import(tmp_path, monkeypatch):
    plugin_dir = tmp_path / "plugins"
    config_dir = tmp_path / "config"
    sentinel = tmp_path / "imported.sentinel"
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(plugin_dir))
    monkeypatch.setenv("OMNIBCI_CONFIG_DIR", str(config_dir))

    src = tmp_path / "future_plugin"
    src.mkdir()
    (src / "manifest.toml").write_text(
        """\
manifest_version = 1

[package]
id = "future_output"
publisher = "example"
version = "1.0.0"
api_version = "1"

[package.engines]
omnibci = ">=1.1,<2"

[[contributions]]
id = "default"
kind = "effector"
entrypoint = "driver:FutureEffector"
display_name = "Future Effector"

[[contributions.actions]]
action_id = "go"
label = "Go"
""",
        encoding="utf-8",
    )
    (src / "driver.py").write_text(
        f"from pathlib import Path\n"
        f"Path({str(sentinel)!r}).write_text('imported', encoding='utf-8')\n"
        f"from omnibci.sdk import Effector\n"
        f"class FutureEffector(Effector):\n"
        f"    def execute(self, action_id, confidence=None): pass\n"
        f"    def quiesce(self): pass\n",
        encoding="utf-8",
    )
    archive = tmp_path / "future-1.0.0.zip"
    assert validate_project(src) == package_project(src, archive)

    store = ManagedPluginPackageStore(plugin_dir)
    store.install_archive(archive)
    store.set_enabled("example.future_output", "1.0.0", True)

    service = ConfigurationService(
        TomlConfigurationRepository(config_dir),
        CatalogConfigurationAdapter(PluginCatalog()),
    )
    selection = PluginSelection("example.future_output", "default", "1.0.0")
    profile = service.create("effector", selection, "Future 1.1", {})
    activation = service.propose(
        "actuation",
        [{"slot": "actuation.effector", "profile_id": profile.profile_id}],
        settings=service.default_module_settings("actuation"),
    )
    service.validate_module(activation)
    service.repository.save_module(activation, expected_revision=None)
    raw_snapshot = service.materialize(service.selected_configuration(("actuation",)))

    preparer = PluginArtifactPreparer(store)
    real_version = preparation_module.installed_host_version()
    assert real_version is not None

    # 1. Real installed host check (rejects on 1.0.x, prepares on 1.1.x+, never imports plugin code).
    if Version(real_version) < Version("1.1"):
        with pytest.raises(PluginLoadError, match=rf"does not match OmniBCI {re.escape(real_version)}"):
            preparer.prepare_snapshot(raw_snapshot, ("actuation",))
    else:
        prepared_real = preparer.prepare_snapshot(raw_snapshot, ("actuation",))
        assert "actuation.effector" in prepared_real["PLUGINS.artifacts"]
    assert not sentinel.exists()

    # 2. Pinned 1.0.0 host rejects with specific mismatch message before import.
    monkeypatch.setattr(preparation_module, "installed_host_version", lambda: "1.0.0")
    with pytest.raises(PluginLoadError, match=r"does not match OmniBCI 1\.0\.0"):
        preparer.prepare_snapshot(raw_snapshot, ("actuation",))
    assert not sentinel.exists()

    # 3. Missing host metadata fails distinctly from a version mismatch.
    monkeypatch.setattr(preparation_module, "installed_host_version", lambda: None)
    with pytest.raises(PluginLoadError, match=r"Host version is unavailable"):
        preparer.prepare_snapshot(raw_snapshot, ("actuation",))
    assert not sentinel.exists()

    # 4. Pinned 1.1.0 host prepares cleanly without importing the plugin.
    monkeypatch.setattr(preparation_module, "installed_host_version", lambda: "1.1.0")
    prepared_1_1 = preparer.prepare_snapshot(raw_snapshot, ("actuation",))
    assert "actuation.effector" in prepared_1_1["PLUGINS.artifacts"]
    assert not sentinel.exists()
