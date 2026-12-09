"""Executable, hardware-free source fixtures for the seven API v1 kinds."""
import json

from omnibci.application.configuration.definitions import MODULE_SETTING_DEFAULTS
from tests.infrastructure.test_plugin_contributions import _contribution, _write_package


KINDS = {
    "acquisition": "Source", "filter": "Gain", "decoder": "Model", "epoch_detector": "Detector",
    "paradigm": "Stimulus", "trigger": "Trigger", "effector": "Output",
}
SLOTS = {
    "acquisition": "acquisition.source", "decoder": "processing.decoder",
    "epoch_detector": "processing.epoch_detector", "filter": "processing.filter.00000000-0000-0000-0000-000000000001",
    "paradigm": "stimulation.paradigm", "trigger": "stimulation.trigger", "effector": "actuation.effector",
}


def source_project(root, *, publisher="test"):
    project = _write_package(root, publisher=publisher, contributions=[
        _contribution(kind, kind, entrypoint=f"driver:{name}", configuration={
            "schema": "parameters.schema.json", "schema_version": 1,
        }) for kind, name in KINDS.items()
    ])
    (project / "parameters.schema.json").write_text(json.dumps({
        "type": "object", "properties": {}, "additionalProperties": False,
    }))
    (project / "value.txt").write_text("first")
    (project / "driver.py").write_text('''from omnibci.sdk import (
    SignalSource, SignalInfo, ChannelDescriptor,
    Filter, Decoder, Prediction, EpochDetector, Paradigm, TriggerEmitter, Effector)

class Base:
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.value = (self.resource_root / "value.txt").read_text()

class Source(Base, SignalSource):
    trigger_mode = "events"
    resume_mode = "restart-only"
    provenance = "protocol-defined"
    async def connect(self): pass
    async def observe(self):
        return SignalInfo(sample_rate=250, channels=(ChannelDescriptor("Oz", channel_id="oz"),))
    async def start_stream(self): pass
    async def read_chunk(self): return None
    async def stop_stream(self): pass
    async def disconnect(self): pass

class Gain(Base, Filter):
    def apply(self, data, pre_trigger_data): return data.copy()

class Model(Base, Decoder):
    def decode(self, filtered_window, is_final=False): return Prediction(0)

class Detector(Base, EpochDetector):
    def detect(self, chunk): return ()

class Stimulus(Base, Paradigm):
    def setup(self, renderer, trigger): pass
    def present_trial(self, parameters): pass
    def render_frame(self, elapsed_seconds): pass
    def is_presenting(self): return False

class Trigger(Base, TriggerEmitter):
    def send(self, event_id): pass
    def clear(self): pass

class Output(Base, Effector):
    def execute(self, action_id, confidence=None): pass
    def quiesce(self): pass
''')
    return project


def module_configuration(kinds, *, publisher="test", settings=None):
    modules = {}
    for kind in kinds:
        slot = SLOTS[kind]
        module = slot.split(".")[0]
        configuration = modules.setdefault(module, {
            "expected_revision": None, "settings": dict(MODULE_SETTING_DEFAULTS[module]), "bindings": [],
        })
        configuration["settings"].update((settings or {}).get(module, {}))
        binding = {"slot": slot, "selection": {
            "package_id": f"{publisher}.device", "contribution_id": kind, "version": "1.0.0",
        }, "parameters": {}}
        if kind == "decoder":
            binding["processing_input"] = {"schema_version": 2, "outputs": []}
        configuration["bindings"].append(binding)
    return modules


def configuration_file(root, kinds, **kwargs):
    path = root / "development.json"
    path.write_text(json.dumps(module_configuration(kinds, **kwargs)))
    return path
