"""Exercise trial-boundary replacement through real spawned-worker queues."""
from tests.plugin_configuration_helpers import builtin_selection, install_package_root, prepared_snapshot

from copy import deepcopy
import json
import multiprocessing as mp
import time

import numpy as np
import pytest

from omnibci.application.events import SignalPreparationReceipt, CommandRequest, ProcessingInputStart
from omnibci.application.configuration.models import ProfileBinding
from omnibci.domain.signal import SignalChunk
from omnibci.domain.signal_info import SignalInfo, ChannelDescriptor
from omnibci.domain.channel_mapping import ProcessingInput, compile_processing_plan
from omnibci.infrastructure.ipc.data_manager import DataManager
from omnibci.infrastructure.ipc.event_bus import EventBus
from omnibci.infrastructure.signal_processing.worker import SignalProcessingWorker
from omnibci.infrastructure.signal_processing.signal_processor import SignalProcessorCommand
from omnibci.infrastructure.plugin_management.catalog import PluginCatalog
from omnibci.infrastructure.process_lifecycle import StartupReporter, wait_for_startup_report
from omnibci.shared.events import EventType


def _wait_file(path):
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() >= deadline:
            pytest.fail(f"Worker did not reach {path.name}")
        time.sleep(0.01)


def _event(queue, kind, predicate=lambda event: True):
    deadline = time.monotonic() + 10
    while True:
        event = queue.get(timeout=max(0.01, deadline - time.monotonic()))
        if event.type is kind and predicate(event):
            return event.data


@pytest.mark.integration
def test_spawned_worker_preserves_old_trial_then_acknowledges_new_pipeline(tmp_path, monkeypatch):
    plugin = tmp_path / "source"
    markers = tmp_path / "markers"
    markers.mkdir()
    plugin.mkdir(parents=True)
    (plugin / "manifest.toml").write_text('''manifest_version = 1
[package]
id = "trial_fixture"
publisher = "tests"
version = "1.0.0"
api_version = "1"
[[contributions]]
id = "default"
kind = "decoder"
entrypoint = "plugin:ValueDecoder"
channel_requirements = {min_count = 1}
[contributions.configuration]
schema = "schema.json"
schema_version = 1
''')
    (plugin / "schema.json").write_text(json.dumps({
        "type": "object", "additionalProperties": False,
        "properties": {"target": {"type": "integer", "minimum": 1, "x-apply": "trial"},
                       "marker_dir": {"type": "string"}},
        "required": ["target", "marker_dir"],
    }))
    (plugin / "plugin.py").write_text('''from pathlib import Path
from omnibci.sdk import Decoder, Prediction
class ValueDecoder(Decoder):
    def setup(self):
        pass
    def teardown(self):
        pass
    def __init__(self, *, input_signal, parameters, resource_root):
        super().__init__(input_signal=input_signal, parameters=parameters, resource_root=resource_root)
        self.target = parameters["target"]
        self.root = Path(parameters["marker_dir"])
        (self.root / f"constructed-{self.target}").write_text("ready")
    def should_decode(self, data):
        return False
    def decode(self, data, is_final=False):
        return Prediction(self.target)
    def begin_epoch(self):
        (self.root / f"epoch-{self.target}").write_text("ready")
''')
    monkeypatch.setenv("OMNIBCI_PLUGIN_DIR", str(tmp_path / "plugins"))
    install_package_root(plugin)
    catalog = PluginCatalog()
    decoder = next(item for item in catalog.list_contributions("decoder")
                   if item.package.identifier == "tests.trial_fixture")
    detector = catalog.resolve_selection("epoch_detector", builtin_selection("epoch_detector", "DEFAULT_EPOCH_DETECTOR"))
    snapshot = {"CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "a" * 64, "stimulation": "a" * 64, "actuation": "a" * 64}, "CONFIG.engine_revision": "b" * 64, "CONFIG.generation": "run",
                "ACQUISITION.sample_rate": 250, "ALGORITHM.baseline_duration": 0.0,
                "ACQUISITION.signal_source": "test-source",
                "PLUGINS.bindings": [
                    ProfileBinding("processing.decoder", "decoder", None, decoder.selection,
                                   {"target": 1, "marker_dir": str(markers)}, processing_input=ProcessingInput()).to_dict(),
                    ProfileBinding("processing.epoch_detector", "epoch_detector", None,
                                   detector.selection, {}).to_dict(),
                ]}
    replacement = deepcopy(snapshot)
    replacement["CONFIG.module_revisions"]["processing"] = "c" * 64
    replacement["PLUGINS.bindings"][0]["parameters"]["target"] = 2
    snapshot = prepared_snapshot(snapshot)
    replacement = prepared_snapshot(replacement)
    context = mp.get_context("spawn")
    commands, data, events = (context.Queue() for _ in range(3))
    receiver, sender = context.Pipe(duplex=False)
    reporter = StartupReporter(sender, component="Signal Processing", module_revisions={"processing": "a" * 64}, engine_revision="b" * 64, generation="run")
    worker = SignalProcessingWorker(commands, DataManager(data), EventBus(events),
                                    settings_snapshot=snapshot, startup_reporter=reporter,
                                    execution_history_root=tmp_path / "profiles")
    process = context.Process(target=worker.run)
    try:
        process.start()
        reporter.close()
        wait_for_startup_report(receiver, process, component="Signal Processing", timeout_s=10,
                                expected_module_revisions={"processing": "a" * 64}, expected_engine_revision="b" * 64, expected_generation="run")
        assert not list((tmp_path / "profiles" / "execution-history").glob("*.json"))
        source = SignalInfo(sample_rate=250, channels=(ChannelDescriptor("O1", index=0, channel_id="channel-0"),))
        plan = compile_processing_plan(source, ProcessingInput(), acquisition_revision="a" * 64)
        receipt = {"generation": "run", "acquisition_revision": "a" * 64, "processing_revision": "a" * 64, "engine_revision": "b" * 64, "connection_id": "connection",
                   "source_fingerprint": "f" * 64, "plan_fingerprint": plan.fingerprint, "input_id": "test-input"}
        commands.put((SignalProcessorCommand.prepare_signal, CommandRequest("prepare", {
            "plan": plan.to_dict(), "receipt": receipt,
        })))
        prepared = _event(events, EventType.CommandResult, lambda event: event.data.command_id == "prepare")
        assert prepared.ok, prepared.message
        data.put(ProcessingInputStart("attach", SignalPreparationReceipt.from_value(receipt), 0))
        attached = _event(events, EventType.CommandResult, lambda event: event.data.command_id == "attach")
        assert attached.ok, attached.message
        from omnibci.domain.ports.acquisition import SourceChunk
        data.put(SignalChunk(1, 1, SourceChunk(samples=np.array([[1., 1., 1.]]), events=np.array([7, 0, 0], dtype=np.int64))))
        _wait_file(markers / "epoch-1")
        commands.put((SignalProcessorCommand.stage_configuration, CommandRequest("update", {
            "settings_snapshot": replacement, "expected_revision": "a" * 64, "generation": "run", "engine_revision": "b" * 64, "boundary": "trial",
        })))
        _wait_file(markers / "constructed-2")
        data.put(SignalChunk(2, 2, SourceChunk(samples=np.array([[1., 1., 1.]]), events=np.array([0, 9, 0], dtype=np.int64))))
        old_trial = _event(events, EventType.TrialCompleted)
        assert old_trial.processing_revision == "a" * 64 and old_trial.classification.target_id == 1
        receipt = _event(events, EventType.CommandResult, lambda event: event.data.command_id == "update")
        assert receipt.ok and receipt.data["applied_revision"] == "c" * 64
        data.put(SignalChunk(3, 3, SourceChunk(samples=np.array([[1., 1., 1.]]), events=np.array([0, 11, 0], dtype=np.int64))))
        new_trial = _event(events, EventType.TrialCompleted)
        assert new_trial.processing_revision == "c" * 64 and new_trial.classification.target_id == 2
        assert old_trial.generation == new_trial.generation == "run"
        assert (old_trial.trial_number, new_trial.trial_number) == (1, 2)
        commands.put((SignalProcessorCommand.should_stop, None))
        process.join(timeout=10)
        assert process.exitcode == 0
        records = {record["operation_id"]: record for path in (tmp_path / "profiles" / "execution-history").glob("*.json")
                   for record in [json.loads(path.read_text())["receipt"]]}
        assert set(records) == {"test-input", "update"}
        assert records["test-input"]["module_revision"] == "a" * 64
        assert records["update"]["module_revision"] == "c" * 64
        for operation, pinned_snapshot in (("test-input", snapshot), ("update", replacement)):
            assert records[operation]["generation"] == "run"
            for slot, artifact in records[operation]["artifacts"].items():
                assert artifact["content_sha256"] == pinned_snapshot["PLUGINS.artifacts"][slot]["content_sha256"]
                assert artifact["binding_sha256"] == pinned_snapshot["PLUGINS.artifacts"][slot]["binding_sha256"]
    finally:
        if process.is_alive():
            process.terminate()
            process.join(timeout=5)
        process.close()
        receiver.close()
        reporter.close()
        for queue in (commands, data, events):
            queue.close()
            queue.join_thread()
