"""Processing attaches a validated plan without owning source reading."""
from omnibci.application.source_metadata import source_descriptor, source_fingerprint, descriptor_layout
from omnibci.domain.ports.acquisition import SourceObservation
import asyncio
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest

from omnibci.application.configuration.errors import ConfigProfileValidationError
from omnibci.application.events import StreamDrainReceipt
from omnibci.application.runtime_admission import RuntimeAdmission
from omnibci.application.configuration.models import ActivationSet, ModuleActivation
from omnibci.application.services.signal_setup_service import SignalSetupService
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput
from omnibci.shared.events import Event, EventType


@pytest.fixture
def signal_service(tmp_path):
    metadata = source_descriptor(SourceObservation(native_text="native", signal_info=SignalInfo(sample_rate=500, channels=(
        ChannelDescriptor("O1", signal_type="unknown", unit="uV", index=0, channel_id="channel-0"),
        ChannelDescriptor("M1", signal_type="unknown", unit="uV", index=1, channel_id="channel-1"),
    )), native_event="final-row", provenance="protocol-defined"), source_id="test.source/default@1", connection_id="connection")
    setup = ProcessingInput(outputs=(ChannelBinding("O1", "channel-0"),)).to_dict()
    snapshot = { "CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "p" * 64},
                "CONFIG.engine_revision": "s" * 64,
                "CONFIG.generation": "generation", "ACQUISITION.sample_rate": 500,
                "PLUGINS.bindings": [
                    {"slot": "processing.decoder", "processing_input": setup,
                     "selection": {"package_id": "test.decoder", "contribution_id": "default", "version": "1"}},
                    {"slot": "processing.epoch_detector", "selection": {
                        "package_id": "test.detector", "contribution_id": "default", "version": "1"}},
                    {"slot": "acquisition.source", "kind": "acquisition",
                     "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
                     "parameters": {"sample_rate": 500}}]}
    engine = SimpleNamespace(admission=RuntimeAdmission(), is_engine_ready=True, applied_snapshot=snapshot,
                             is_module_running=lambda module: module in ("acquisition", "processing"))
    profiles = SimpleNamespace(selected_configuration=lambda modules: ActivationSet({}, None),
                               materialize=lambda activation: {},
                               get_plugin_configuration=lambda *args: SimpleNamespace(channel_requirements=None))
    acq_lock = asyncio.Lock()

    async def run_serialized(operation):
        async with acq_lock:
            return await operation()

    acquisition = SimpleNamespace(_lifecycle_lock=acq_lock, run_serialized=run_serialized,
                                  cached_descriptor=deepcopy(metadata),
                                  handle_get_status=lambda query: SimpleNamespace(streaming=False, connected=True))
    acquisition.cached_descriptor_for = lambda binding: deepcopy(acquisition.cached_descriptor)

    async def get_descriptor(**kwargs):
        return deepcopy(acquisition.cached_descriptor)

    acquisition.get_descriptor = get_descriptor
    calls = []

    async def request(event, payload):
        calls.append((event, deepcopy(payload)))
        if event is EventType.PrepareSignalProcessing:
            return SimpleNamespace(data=deepcopy(payload["receipt"]))
        if event is EventType.AttachProcessingInput:
            return SimpleNamespace(data={**deepcopy(payload), "attached": True, "last_sequence": 0})
        if event is EventType.DetachProcessingInput:
            current = engine.applied_snapshot
            return SimpleNamespace(data=StreamDrainReceipt(
                current["CONFIG.generation"], current["CONFIG.module_revisions"]["acquisition"],
                0, 0, False, engine_revision=current["CONFIG.engine_revision"],
                processing_revision=current["CONFIG.module_revisions"]["processing"] if payload.get("drain", True) else None,
            ).to_dict())
        if event is EventType.ResetProcessingInput:
            return SimpleNamespace(data={"attached": False})
        raise AssertionError(f"Unexpected command: {event}")

    service = SignalSetupService(profiles, engine, acquisition,
                                SimpleNamespace(request=request))
    return service, metadata, setup, calls


@pytest.mark.parametrize("source", [{"source_channel_id": "channel-0"}, {"source_channel_index": 0}])
def test_disconnected_mapping_preview_requires_metadata_from_the_current_connection(signal_service, source):
    service, _, _, calls = signal_service
    service.acquisition.cached_descriptor = None
    assert service.read()["acquisition_descriptor"] is None
    assert not service.read()["readiness"]["ready"]
    with pytest.raises(ConfigProfileValidationError, match="Connect the acquisition source and get metadata"):
        service.preview_input({"outputs": [{**source, 'name': 'O1'}]})
    assert not calls


@pytest.mark.asyncio
async def test_preparation_uses_current_observation_and_checks_acknowledgement(signal_service):
    service, metadata, setup, calls = signal_service
    receipt = await service.prepare()
    assert calls[0][0] is EventType.PrepareSignalProcessing
    assert calls[0][1]["settings_snapshot"] == service.engine.applied_snapshot
    assert receipt["connection_id"] == metadata["connection_id"]
    assert receipt["source_fingerprint"] == source_fingerprint(metadata)
    assert service.read()["readiness"]["ready"]
    assert await service.prepare() == receipt
    assert len(calls) == 2
    service.reset()

    async def empty_ack(event, payload):
        return SimpleNamespace(data={})

    service.commands.request = empty_ack
    with pytest.raises(RuntimeError, match="acknowledge"):
        await service.prepare()


@pytest.mark.asyncio
async def test_reconnect_requires_new_receipt_and_source_drift_blocks_prepare(signal_service):
    service, metadata, _, calls = signal_service
    await service.prepare()
    service.acquisition.cached_descriptor = None
    assert not service.read()["readiness"]["ready"]
    reconnected = {**metadata, 'connection_id': "new-connection"}
    service.acquisition.cached_descriptor = deepcopy(reconnected)
    assert not service.read()["readiness"]["ready"]
    assert (await service.prepare())["connection_id"] == "new-connection"
    service.acquisition.cached_descriptor = {**reconnected, 'channels': ({**metadata["channels"][0], 'name': "O2"}, metadata["channels"][1])}
    assert not service.read()["readiness"]["ready"]
    with pytest.raises(ConfigProfileValidationError, match="metadata changed"):
        await service.prepare()
    assert len([event for event, _ in calls if event is EventType.PrepareSignalProcessing]) == 2


@pytest.mark.asyncio
async def test_known_rate_conflict_blocks_before_processor_command(signal_service):
    service, metadata, _, calls = signal_service
    service.acquisition.cached_descriptor = {**metadata, 'sample_rate': 1000}
    with pytest.raises(ConfigProfileValidationError, match="sample rate"):
        await service.prepare()
    assert not calls


@pytest.mark.asyncio
async def test_stopped_processing_does_not_prepare_or_report_stale_readiness(signal_service):
    service, _, _, calls = signal_service
    await service.prepare()
    assert service.read()["readiness"]["ready"]
    service.engine.is_module_running = lambda module: False
    assert await service.prepare() is None
    assert not service.read()["readiness"]["ready"]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_reset_requires_a_new_receipt_after_processing_restarts(signal_service):
    service, _, _, calls = signal_service
    await service.prepare()
    service.reset()
    assert not service.read()["readiness"]["ready"]
    await service.prepare()
    assert service.read()["readiness"]["ready"]
    assert len(calls) == 4


def test_invalid_preview_does_not_write_or_prepare(signal_service):
    service, metadata, setup, calls = signal_service
    with pytest.raises(ConfigProfileValidationError, match="Missing acquisition channel"):
        service.preview_input({"outputs": [{'source_channel_id': 'missing', 'name': 'missing'}]})
    assert "setup" not in service.read()
    assert not calls


@pytest.mark.parametrize("source", [{"source_channel_id": "channel-0"}, {"source_channel_index": 0}])
def test_processing_input_preview_uses_source_facts_without_writing(signal_service, source):
    service, metadata, _, calls = signal_service
    before = service.read()
    result = service.preview_input({"outputs": [{**source, 'name': 'O1'}]})
    assert result["plan"]["source_indices"] == [0]
    assert result["plan"]["source"] == deepcopy(metadata)
    assert service.read() == before
    assert not calls


def test_decoder_input_read_uses_pinned_input_without_saved_draft(signal_service):
    from uuid import uuid4
    from omnibci.application.plugin_management.identity import PluginSelection
    from omnibci.application.configuration.models import PluginProfile, ProfileBinding
    from omnibci.domain.channel_mapping import ProcessingInput
    service, _, _, _ = signal_service
    selection = PluginSelection("test.decoder", "default", "1")
    profile = PluginProfile(str(uuid4()), "Decoder", "decoder", selection, {}, revision=1,
                            processing_input=ProcessingInput(outputs=(ChannelBinding('O1', 'channel-0'),)))
    binding = ProfileBinding("processing.decoder", "decoder", profile.profile_id, selection,
                             {}, profile_revision=1, processing_input=profile.processing_input)
    accepted = ActivationSet({"processing": ModuleActivation("processing", {}, (binding,))}, None)
    service.profiles.selected_configuration = lambda modules: accepted
    service.profiles.get_profile = lambda profile_id: profile
    source_binding = {
        "slot": "acquisition.source", "kind": "acquisition",
        "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
        "parameters": {},
    }
    service.profiles.materialize = lambda activation: {"PLUGINS.bindings": [source_binding, binding.to_dict()]}
    service.engine.applied_snapshot["PLUGINS.bindings"] = [source_binding, binding.to_dict()]
    service.engine.applied_snapshot["PLUGINS.bindings"][1]["processing_input"] = ProcessingInput(outputs=(ChannelBinding('M1', 'channel-1'),)).to_dict()
    profile = replace(profile, processing_input=ProcessingInput(outputs=(ChannelBinding('M1', 'channel-1'),)))
    result = service.read()
    assert result["selected_decoder_profile_id"] == profile.profile_id
    assert result["processing_input"]["outputs"] == [{"source_channel_id": "channel-0", "name": "O1"}]
    assert result["accepted_input"]["outputs"] == [{"source_channel_id": "channel-0", "name": "O1"}]
    assert result["active_input"]["outputs"] == [{"source_channel_id": "channel-1", "name": "M1"}]
    assert not {"setup", "accepted_setup", "active_setup", "legacy_setup"} & result.keys()


def modern_binding(service, metadata, *, profile_id="source-a", outputs=("O1",)):
    from omnibci.domain.channel_mapping import ProcessingInput
    source = {"slot": "acquisition.source", "profile_id": profile_id,
              "profile_revision": 1, "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
              "parameters": {"sample_rate": 500, "channel_count": 3}}
    snapshot = {**service.engine.applied_snapshot,
                "PLUGINS.bindings": [source, {"slot": "processing.decoder",
                    "selection": {"package_id": "test.decoder", "contribution_id": "default", "version": "1"},
                    "processing_input": ProcessingInput(outputs=tuple(ChannelBinding(name, {"O1": "channel-0", "M1": "channel-1"}[name]) for name in outputs)).to_dict()},
                    {"slot": "processing.epoch_detector", "selection": {
                        "package_id": "test.detector", "contribution_id": "default", "version": "1"}}]}
    snapshot.pop("SIGNAL.setup", None)
    service.profiles.get_profile = lambda profile_id: None
    service.engine.applied_snapshot = deepcopy(snapshot)
    service.profiles.materialize = lambda activation: deepcopy(snapshot)
    return snapshot


def test_preview_uses_edited_decoder_requirements_without_changing_selected_input(signal_service):
    from omnibci.domain.decoder_input import DecoderChannelRequirements
    service, metadata, _, calls = signal_service
    snapshot = modern_binding(service, metadata)
    before = deepcopy(snapshot)
    edited = {"package_id": "test.edited", "contribution_id": "default", "version": "1"}
    service.profiles.get_plugin_configuration = lambda kind, selection: SimpleNamespace(
        channel_requirements=DecoderChannelRequirements(
            required_names=("M1",) if selection.package_id == "test.edited" else ("O1",)))

    assert service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]})["plan"]["output_channels"][0]["name"] == "O1"
    with pytest.raises(ConfigProfileValidationError, match="M1"):
        service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]}, decoder_selection=edited)
    plan = service.preview_input({"outputs": [{'source_channel_id': 'channel-1', 'name': 'M1'}]}, decoder_selection=edited)["plan"]
    assert plan["output_channels"][0]["name"] == "M1"
    assert service.engine.applied_snapshot == before
    assert not calls


@pytest.mark.asyncio
async def test_preparation_rejects_missing_algorithm_channel_before_worker_command(signal_service):
    from omnibci.domain.decoder_input import DecoderChannelRequirements
    service, metadata, _, calls = signal_service
    modern_binding(service, metadata)
    service.profiles.get_plugin_configuration = lambda *args: SimpleNamespace(
        channel_requirements=DecoderChannelRequirements(required_names=("M1",)))
    with pytest.raises(ConfigProfileValidationError, match="M1"):
        await service.prepare()
    assert not calls


@pytest.mark.asyncio
async def test_modern_preparation_uses_native_input_without_global_setup(signal_service):
    service, metadata, _, calls = signal_service
    snapshot = modern_binding(service, metadata)
    await service.prepare()
    plan = [payload for event, payload in calls if event is EventType.PrepareSignalProcessing][-1]["plan"]
    assert "SIGNAL.setup" not in snapshot
    assert "setup" not in plan
    assert plan["processing_input"]["outputs"] == [{"source_channel_id": "channel-0", "name": "O1"}]
    assert plan["source"] == descriptor_layout(metadata).to_dict()
    assert service.read()["readiness"]["ready"]
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_source_switch_waits_for_connected_metadata_and_recompiles_mapping(signal_service):
    from omnibci.application.processing_source import acquisition_binding_key
    service, metadata, _, calls = signal_service
    selected = modern_binding(service, metadata)
    owner = acquisition_binding_key(selected["PLUGINS.bindings"][0])
    service.acquisition.cached_descriptor_for = lambda binding: (
        deepcopy(service.acquisition.cached_descriptor) if acquisition_binding_key(binding) == owner else None)
    await service.prepare()
    before = service.read()
    reordered = {**metadata, 'connection_id': "new", 'channels': (
        {**metadata["channels"][1], 'index': 0}, {**metadata["channels"][0], 'index': 1})}
    selected["PLUGINS.bindings"][0]["profile_id"] = "source-b"
    selected["PLUGINS.bindings"][0]["parameters"]["data_file_path"] = "another-recording.cnt"
    selected["CONFIG.module_revisions"]["processing"] = "b" * 64
    after = service.read()
    assert after["source_binding"]["profile_id"] == "source-b"
    assert after["source_binding"]["state"] == "selected"
    assert after["source_binding"]["metadata_origin"] == "unavailable"
    assert after["acquisition_descriptor"] is None
    assert before["source_revision"] != after["source_revision"]
    assert not after["readiness"]["ready"]
    with pytest.raises(ConfigProfileValidationError, match="Connect the acquisition source and get metadata"):
        service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]})
    # Runtime preparation keeps the applied source until the new selection is applied.
    await service.prepare()
    assert [payload for event, payload in calls if event is EventType.PrepareSignalProcessing][-1]["plan"]["source_indices"] == [0]
    service.engine.applied_snapshot = deepcopy(selected)
    service.acquisition.cached_descriptor = deepcopy(reordered)
    owner = acquisition_binding_key(selected["PLUGINS.bindings"][0])
    await service.prepare()
    assert [payload for event, payload in calls if event is EventType.PrepareSignalProcessing][-1]["plan"]["source_indices"] == [1]
    assert service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_current_source_with_unchanged_values_preserves_metadata_and_preparation(signal_service):
    from omnibci.application.processing_source import acquisition_binding_key
    service, metadata, _, calls = signal_service
    selected = modern_binding(service, metadata)
    owner = acquisition_binding_key(selected["PLUGINS.bindings"][0])
    service.acquisition.cached_descriptor_for = lambda binding: (
        deepcopy(service.acquisition.cached_descriptor) if acquisition_binding_key(binding) == owner else None)
    await service.prepare()
    before = service.read()
    selected["PLUGINS.bindings"][0].pop("profile_id")
    selected["PLUGINS.bindings"][0]["profile_revision"] = 0
    current = service.read()
    assert service.engine.applied_snapshot["PLUGINS.bindings"][0]["profile_id"] == "source-a"
    assert current["source_binding"]["profile_id"] is None
    assert current["source_binding"]["state"] == "active"
    assert current["acquisition_descriptor"] == deepcopy(metadata)
    assert current["source_revision"] == before["source_revision"]
    assert current["readiness"] == before["readiness"]
    assert current["readiness"]["ready"]
    assert len(calls) == 2


def test_stale_preview_revision_rejected_after_reconnect(signal_service):
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    service, metadata, _, calls = signal_service
    modern_binding(service, metadata)
    revision = service.read()["source_revision"]
    service.acquisition.cached_descriptor = {**metadata, 'connection_id': "new-connection"}
    with pytest.raises(ProfileRevisionConflict, match="source changed"):
        service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]}, expected_source_revision=revision)
    assert not calls
    context = service.read()
    preview = service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]}, expected_source_revision=context["source_revision"])
    assert preview["source_revision"] == context["source_revision"]


@pytest.mark.asyncio
async def test_metadata_revision_update_preserves_prepared_binding_but_generation_does_not(signal_service):
    service, metadata, _, _ = signal_service
    selected = modern_binding(service, metadata)
    await service.prepare()
    before = service.read()
    selected["PLUGINS.bindings"][0]["profile_revision"] += 1
    service.engine.applied_snapshot = deepcopy(selected)
    assert service.read()["readiness"]["ready"]
    assert service.read()["source_revision"] == before["source_revision"]
    service.engine.applied_snapshot["CONFIG.generation"] = "next-generation"
    assert not service.read()["readiness"]["ready"]
    assert service.read()["source_revision"] != before["source_revision"]


@pytest.mark.asyncio
async def test_modern_preparation_rejects_foreign_source_before_worker_command(signal_service):
    service, metadata, _, calls = signal_service
    modern_binding(service, metadata)
    service.acquisition.cached_descriptor = {**metadata, 'source_id': "other-device"}
    with pytest.raises(ConfigProfileValidationError, match="different acquisition source"):
        await service.prepare()
    assert not calls


def test_saved_profile_metadata_cannot_supply_disconnected_source_facts(signal_service):
    service, metadata, _, _ = signal_service
    snapshot = modern_binding(service, metadata)
    service.acquisition.cached_descriptor = None
    service.profiles.get_profile = lambda profile_id: SimpleNamespace(
        name="Conflicting source",
        parameters=snapshot["PLUGINS.bindings"][0]["parameters"],
        selection=SimpleNamespace(to_dict=lambda: snapshot["PLUGINS.bindings"][0]["selection"]),
        legacy={"acquisition_montage": {"original_reference": "M2"}})
    context = service.read()
    assert context["acquisition_descriptor"] is None
    assert context["source_binding"]["profile_name"] == "Conflicting source"
    assert context["source_binding"]["metadata_origin"] == "unavailable"
    assert context["source_error"] is None
    with pytest.raises(ConfigProfileValidationError, match="Connect the acquisition source"):
        service.preview_input({"outputs": [{'source_channel_id': 'channel-0', 'name': 'O1'}]})


@pytest.mark.asyncio
async def test_explicit_runtime_rebuild_resolves_changed_source_observation(signal_service):
    service, metadata, _, calls = signal_service
    selected = modern_binding(service, metadata, outputs=())
    await service.prepare()
    changed = {**metadata, 'connection_id': "next-connection", 'channels': (
        {**metadata["channels"][0], 'name': "O2"}, metadata["channels"][1])}
    service.acquisition.cached_descriptor = deepcopy(changed)
    with pytest.raises(ConfigProfileValidationError, match="metadata changed"):
        await service.prepare()
    selected["PLUGINS.bindings"][0]["profile_revision"] += 1
    selected["CONFIG.generation"] = "rebuilt"
    service.engine.applied_snapshot = deepcopy(selected)
    await service.prepare()
    assert [payload for event, payload in calls if event is EventType.PrepareSignalProcessing][-1]["plan"]["output_channels"][0]["name"] == "O2"
    assert service.read()["readiness"]["ready"]


def test_stopped_engine_discards_source_facts_even_if_old_cache_survives(signal_service):
    service, metadata, _, _ = signal_service
    modern_binding(service, metadata)
    service.engine.is_engine_ready = False
    context = service.read()
    assert context["source_binding"]["state"] == "selected"
    assert context["source_binding"]["metadata_origin"] == "unavailable"
    assert context["acquisition_descriptor"] is None
    assert not context["readiness"]["ready"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [
    {"schema_version": 1, "outputs": ["O1"]},
    {"schema_version": 2, "outputs": "invalid"},
])
async def test_invalid_decoder_input_does_not_hide_connected_source(signal_service, value):
    service, metadata, _, calls = signal_service
    service.engine.applied_snapshot["PLUGINS.bindings"][0]["processing_input"] = value
    service.profiles.materialize = lambda _: deepcopy(service.engine.applied_snapshot)

    context = service.read()
    assert context["selected_source_id"] == "test.source/default@1"
    assert context["acquisition_descriptor"] == deepcopy(metadata)
    assert context["processing_input"] is None
    assert context["accepted_input"] is None
    assert context["active_input"] is None
    assert context["source_error"]
    assert not context["readiness"]["ready"]
    with pytest.raises(ConfigProfileValidationError):
        await service.prepare()
    preview = service.preview_input({"outputs": [{"source_channel_id": "channel-0", "name": "Oz"}]})
    assert preview["plan"]["source_indices"] == [0]
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("parameters,error", [
    ({"sample_rate": 1000, "channel_count": 3}, "differs from the experiment profile"),
    ({"sample_rate": 1000}, "differs from the experiment profile"),
])
async def test_reported_source_expectations_gate_prepare_without_hiding_actual_info(signal_service, parameters, error):
    service, metadata, _, calls = signal_service
    source = {**metadata, 'provenance': "device-reported"}
    service.acquisition.cached_descriptor = deepcopy(source)
    service.engine.applied_snapshot["PLUGINS.bindings"][-1]["parameters"] = parameters
    assert service.read()["acquisition_descriptor"] == deepcopy(source)
    with pytest.raises(ConfigProfileValidationError, match=error):
        await service.prepare()
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("provenance", ["device-reported", "file-reported"])
@pytest.mark.parametrize("parameters", [{}, {"sample_rate": 500}, {"channel_count": 3}])
async def test_prepare_uses_observed_metadata_when_expectations_are_optional(signal_service, provenance, parameters):
    service, metadata, _, calls = signal_service
    source = {**metadata, 'provenance': provenance}
    service.acquisition.cached_descriptor = deepcopy(source)
    service.engine.applied_snapshot["PLUGINS.bindings"][-1]["parameters"] = parameters
    await service.prepare()
    assert calls[0][1]["plan"]["source"] == descriptor_layout(source).to_dict()
    assert service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_identity_mapping_prepares_using_observed_signal(signal_service):
    service, metadata, _, calls = signal_service
    service.engine.applied_snapshot["PLUGINS.bindings"][0]["processing_input"] = ProcessingInput().to_dict()
    await service.prepare()
    assert calls[0][1]["plan"]["source_indices"] == [0, 1]
    assert calls[0][1]["plan"]["source"]["sample_rate"] == metadata["sample_rate"]


@pytest.mark.asyncio
async def test_processing_waits_for_acquisition_then_attaches_without_restarting(signal_service):
    service, _, _, calls = signal_service
    service.engine.is_module_running = lambda module: module == "processing"
    assert await service.prepare() is None
    assert not calls and not service.read()["readiness"]["ready"]
    service.engine.is_module_running = lambda module: True
    receipt = await service.prepare()
    assert receipt["input_id"]
    assert [event for event, _ in calls] == [EventType.PrepareSignalProcessing, EventType.AttachProcessingInput]
    assert service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_processing_trial_update_preserves_attachment_and_prepared_plan(signal_service):
    service, _, _, calls = signal_service
    original = await service.prepare()
    service.engine.applied_snapshot["CONFIG.module_revisions"]["processing"] = "new-processing"
    current = await service.prepare()
    assert current["input_id"] == original["input_id"]
    assert current["processing_revision"] == "new-processing"
    assert len(calls) == 2
    assert service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_attachment_is_not_ready_until_consumer_confirms_and_failure_closes_gate(signal_service):
    service, _, _, calls = signal_service
    request = service.commands.request

    async def reject_attach(event, payload):
        result = await request(event, payload)
        if event is EventType.AttachProcessingInput:
            assert not service.read()["readiness"]["ready"]
            return SimpleNamespace(data={})
        return result

    service.commands.request = reject_attach
    with pytest.raises(RuntimeError, match="input boundary"):
        await service.prepare()
    assert [event for event, _ in calls] == [EventType.PrepareSignalProcessing,
                                          EventType.AttachProcessingInput, EventType.DetachProcessingInput]
    assert service._receipt is None
    assert not service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_gone_source_resets_old_input_without_claiming_a_drain(signal_service):
    service, _, _, calls = signal_service
    await service.prepare()
    service.engine.is_module_running = lambda module: module == "processing"
    assert not service.read()["readiness"]["ready"]
    assert await service.prepare() is None
    assert calls[-1][0] is EventType.ResetProcessingInput
    assert service._receipt is None


@pytest.mark.asyncio
async def test_dead_processor_closes_producer_gate_without_waiting_for_drain(signal_service):
    service, _, _, calls = signal_service
    await service.prepare()
    service.engine.is_module_running = lambda module: module == "acquisition"
    result = await service.detach()
    assert result.processing_revision is None
    assert calls[-1][0] is EventType.DetachProcessingInput
    assert calls[-1][1]["drain"] is False
    assert service._receipt is None


@pytest.mark.asyncio
async def test_metadata_drift_detaches_but_is_not_silently_accepted_on_retry(signal_service):
    service, metadata, _, calls = signal_service
    await service.prepare()
    service.acquisition.cached_descriptor = {**metadata, 'sample_rate': 1000}
    for _ in range(2):
        with pytest.raises(ConfigProfileValidationError, match="metadata changed"):
            await service.prepare()
        assert calls[-1][0] is EventType.DetachProcessingInput
    assert len([event for event, _ in calls if event is EventType.PrepareSignalProcessing]) == 1
    assert not service.read()["readiness"]["ready"]


@pytest.mark.asyncio
async def test_current_input_fault_is_visible_and_quarantines_only_processing(signal_service):
    service, _, _, _ = signal_service
    receipt = await service.prepare()
    fault = {key: receipt[key] for key in ("generation", "engine_revision", "acquisition_revision", "input_id")}
    service.on_input_fault(Event(EventType.ProcessingInputFault, {**fault, "input_id": "old-input", "reason": "old failure"}))
    assert service.read()["readiness"]["ready"]
    service.on_input_fault(Event(EventType.ProcessingInputFault, {**fault, "reason": "Processing input queue is full"}))
    assert "queue is full" in service.read()["source_error"]
    assert not service.read()["readiness"]["ready"]
    assert service.engine.admission.requires_recovery("processing")
    assert not service.engine.admission.requires_recovery("acquisition")


@pytest.mark.asyncio
async def test_fault_before_attachment_acknowledgement_cannot_publish_ready(signal_service):
    service, _, _, calls = signal_service
    request = service.commands.request

    async def fault_during_attach(event, payload):
        result = await request(event, payload)
        if event is EventType.AttachProcessingInput:
            service.on_input_fault(Event(EventType.ProcessingInputFault, {**payload, "reason": "Input overflow"}))
        return result

    service.commands.request = fault_during_attach
    with pytest.raises(RuntimeError, match="Input overflow"):
        await service.prepare()
    assert service._receipt is None and service._pending_receipt is None
    assert not service.read()["readiness"]["ready"]
    assert calls[-1][0] is EventType.DetachProcessingInput


def _proc_descriptor(source, provenance="protocol-defined"):
    return source_descriptor(
        SourceObservation(native_text="native", signal_info=source, native_event="final-row", provenance=provenance),
        source_id="test.source/reader@1.0.0",
        connection_id="connection-one",
    )


@pytest.fixture
def proc_source():
    return SignalInfo(
        sample_rate=250,
        channels=tuple(
            ChannelDescriptor(name, signal_type="unknown", unit="uV", index=index, channel_id=f"channel-{index}")
            for index, name in enumerate(("C3", "C4", "M1"))
        ),
    )


@pytest.fixture
def proc_snapshot():
    return {
        "ACQUISITION.sample_rate": 250,
        "ACQUISITION.channel_count": 4,
        "CONFIG.module_revisions": {"acquisition": "a" * 64, "processing": "b" * 64},
        "CONFIG.generation": "generation-one",
        "PLUGINS.bindings": [
            {
                "slot": "acquisition.source", "kind": "acquisition", "profile_id": "source-profile",
                "selection": {"package_id": "test.source", "contribution_id": "reader", "version": "1.0.0"},
                "parameters": {"sample_rate": 250, "channel_count": 4, "data_file_path": "one.cnt"},
                "profile_revision": 1, "configuration_version": 1,
            },
            {
                "slot": "processing.decoder", "kind": "decoder", "profile_id": "decoder-profile",
                "selection": {"package_id": "test.decoder", "contribution_id": "decoder", "version": "1.0.0"},
                "parameters": {"window_duration": 1.0}, "profile_revision": 1, "configuration_version": 1,
                "processing_input": ProcessingInput(outputs=(ChannelBinding("C3", "channel-0"),)).to_dict(),
            },
        ],
    }


def test_processing_binding_survives_profile_revision_and_decoder_parameter_changes(proc_snapshot):
    from omnibci.application.processing_source import binding_for, processing_binding_key

    before = processing_binding_key(proc_snapshot)
    proc_snapshot["CONFIG.module_revisions"]["processing"] = "c" * 64
    proc_snapshot["CONFIG.generation"] = "generation-two"
    binding_for(proc_snapshot, "acquisition.source")["profile_revision"] += 1
    decoder = binding_for(proc_snapshot, "processing.decoder")
    decoder["profile_revision"] += 1
    decoder["parameters"]["window_duration"] = 2.5
    assert processing_binding_key(proc_snapshot) == before


@pytest.mark.parametrize("field,value", [
    ("parameters", {"sample_rate": 250, "channel_count": 4, "data_file_path": "two.cnt"}),
    ("selection", {"package_id": "test.source", "contribution_id": "reader", "version": "2.0.0"}),
])
def test_processing_binding_distinguishes_source_ownership(proc_snapshot, field, value):
    from omnibci.application.processing_source import acquisition_binding_key, binding_for, processing_binding_key

    previous = deepcopy(proc_snapshot)
    binding_for(proc_snapshot, "acquisition.source")[field] = value
    assert processing_binding_key(proc_snapshot) != processing_binding_key(previous)
    assert acquisition_binding_key(binding_for(proc_snapshot, "acquisition.source")) != acquisition_binding_key(
        binding_for(previous, "acquisition.source"))


@pytest.mark.parametrize("profile_id", [None, "another-saved-profile"])
def test_processing_binding_ignores_saved_profile_provenance(proc_snapshot, profile_id):
    from omnibci.application.processing_source import binding_for, processing_binding_key

    previous = processing_binding_key(proc_snapshot)
    binding_for(proc_snapshot, "acquisition.source")["profile_id"] = profile_id
    assert processing_binding_key(proc_snapshot) == previous


def test_processing_binding_tracks_mapping_and_type_declarations(proc_snapshot):
    from omnibci.application.processing_source import binding_for, processing_binding_key

    previous = processing_binding_key(proc_snapshot)
    binding_for(proc_snapshot, "processing.decoder")["processing_input"] = ProcessingInput(
        outputs=(ChannelBinding("C3", "channel-0", "eeg"),)).to_dict()
    assert processing_binding_key(proc_snapshot) != previous


def test_binding_key_copies_mutable_parameters(proc_snapshot):
    from omnibci.application.processing_source import binding_for, processing_binding_key

    before = processing_binding_key(proc_snapshot)
    binding_for(proc_snapshot, "acquisition.source")["parameters"]["data_file_path"] = "two.cnt"
    assert before["source"]["parameters"]["data_file_path"] == "one.cnt"


@pytest.mark.parametrize("change,message", [
    ({"source_id": "another-device"}, "different acquisition source"),
    ({"sample_rate": 500}, "sample rate"),
    ({"channels": (ChannelDescriptor("C3", signal_type="unknown", index=0, channel_id="channel-0"),)}, "channel count"),
])
def test_source_binding_rejects_descriptor_from_a_different_contract(proc_snapshot, proc_source, change, message):
    from omnibci.application.processing_source import validate_source_binding

    metadata = _proc_descriptor(proc_source)
    validate_source_binding(proc_snapshot, metadata)
    if "source_id" in change:
        metadata.update(change)
    else:
        metadata = _proc_descriptor(replace(proc_source, **change))
    with pytest.raises(ValueError, match=message):
        validate_source_binding(proc_snapshot, metadata)


@pytest.mark.parametrize("provenance", ["device-reported", "file-reported"])
def test_reported_dimensions_remain_visible_but_mismatch_blocks_preparation(proc_snapshot, proc_source, provenance):
    from omnibci.application.processing_source import validate_source_binding
    from omnibci.application.source_expectations import validate_source_expectations

    source = replace(proc_source, sample_rate=1000, channels=proc_source.channels[:2])
    metadata = _proc_descriptor(source, provenance)
    validate_source_binding(proc_snapshot, metadata)
    with pytest.raises(ValueError, match="differs from the experiment profile"):
        validate_source_expectations(proc_snapshot, metadata)
    with pytest.raises(ValueError, match="different acquisition source"):
        validate_source_binding(proc_snapshot, {**metadata, "source_id": "another-device"})


def test_plan_binding_checks_mapping_while_host_checks_source_identity(proc_snapshot, proc_source):
    from omnibci.application.processing_source import processing_input, validate_plan_binding, validate_source_binding
    from omnibci.domain.channel_mapping import compile_processing_plan

    value = processing_input(proc_snapshot)
    validate_plan_binding(proc_snapshot, compile_processing_plan(proc_source, value))
    with pytest.raises(ValueError, match="selected processing input"):
        validate_plan_binding(proc_snapshot, compile_processing_plan(proc_source, ProcessingInput()))
    with pytest.raises(ValueError, match="different acquisition source"):
        validate_source_binding(proc_snapshot, {**_proc_descriptor(proc_source), "source_id": "different"})


def test_unconfigured_snapshots_do_not_prepare():
    from omnibci.application.processing_source import (
        acquisition_binding_key,
        binding_for,
        processing_input,
        requires_signal_preparation,
    )

    assert binding_for({}, "acquisition.source") is None
    assert acquisition_binding_key(None) is None
    assert processing_input({}) is None
    assert not requires_signal_preparation({})


def test_selected_decoder_without_input_still_requires_source_preparation(proc_snapshot):
    from omnibci.application.processing_source import binding_for, processing_input, requires_signal_preparation

    binding_for(proc_snapshot, "processing.decoder").pop("processing_input")
    with pytest.raises(ValueError, match="explicit processing_input"):
        processing_input(proc_snapshot)
    assert requires_signal_preparation(proc_snapshot)


@pytest.mark.parametrize("provenance", ["device-reported", "file-reported"])
def test_plan_uses_observed_source_values_for_unspecified_expectations(proc_snapshot, proc_source, provenance):
    from omnibci.application.processing_source import binding_for, processing_input, validate_plan_binding
    from omnibci.application.source_expectations import validate_source_expectations
    from omnibci.domain.channel_mapping import compile_processing_plan

    metadata = _proc_descriptor(proc_source, provenance)
    validate_source_expectations(proc_snapshot, metadata)
    plan = compile_processing_plan(proc_source, processing_input(proc_snapshot))
    validate_plan_binding(proc_snapshot, plan)
    binding_for(proc_snapshot, "acquisition.source")["parameters"].pop("sample_rate")
    validate_source_expectations(proc_snapshot, metadata)
    validate_plan_binding(proc_snapshot, plan)


def test_source_binding_distinguishes_two_versions_of_same_acquisition_package(proc_snapshot, proc_source):
    from omnibci.application.processing_source import binding_for, validate_source_binding

    v1_metadata = _proc_descriptor(proc_source)
    validate_source_binding(proc_snapshot, v1_metadata)
    binding_for(proc_snapshot, "acquisition.source")["selection"]["version"] = "2.0.0"
    with pytest.raises(ValueError, match="different acquisition source"):
        validate_source_binding(proc_snapshot, v1_metadata)


@pytest.mark.asyncio
@pytest.mark.parametrize("rate,accepted", [
    (199.5, False),
    (200.0, True),
    (1925.926, True),
])
async def test_min_sample_rate_enforced_in_preview_and_preparation(signal_service, rate, accepted):
    from omnibci.domain.decoder_input import DecoderChannelRequirements

    service, metadata, _, calls = signal_service
    service.engine.applied_snapshot["ACQUISITION.sample_rate"] = None
    for binding in service.engine.applied_snapshot["PLUGINS.bindings"]:
        if binding["slot"] == "acquisition.source":
            binding["parameters"] = {}
    service.acquisition.cached_descriptor = {**deepcopy(metadata), "sample_rate": rate}
    service.profiles.get_plugin_configuration = lambda *args: SimpleNamespace(
        channel_requirements=DecoderChannelRequirements(min_sample_rate=200.0),
    )

    if accepted:
        preview = service.preview_input({"outputs": [{"source_channel_id": "channel-0", "name": "O1"}]})
        assert preview["plan"]["source"]["sample_rate"] == pytest.approx(rate)
        receipt = await service.prepare()
        assert receipt["connection_id"] == metadata["connection_id"]
        assert any(event is EventType.PrepareSignalProcessing for event, _ in calls)
    else:
        with pytest.raises(ConfigProfileValidationError, match="sample rate"):
            service.preview_input({"outputs": [{"source_channel_id": "channel-0", "name": "O1"}]})
        with pytest.raises(ConfigProfileValidationError, match="sample rate"):
            await service.prepare()
        assert not calls


@pytest.mark.asyncio
async def test_non_reentrant_input_lock_handles_all_internal_detach_paths(signal_service):
    service, metadata, _, calls = signal_service
    assert isinstance(service._input_lock, asyncio.Lock)
    assert isinstance(service.acquisition._lifecycle_lock, asyncio.Lock)

    # 1. Initial prepare succeeds.
    first = await service.prepare()
    assert first["connection_id"] == "connection"

    # 2. Disconnected source with an active receipt detaches via _detach_and_reset_locked() without deadlocking.
    service.acquisition.handle_get_status = lambda query: SimpleNamespace(streaming=False, connected=False)
    assert await asyncio.wait_for(service.prepare(), timeout=2.0) is None
    assert calls[-1][0] is EventType.DetachProcessingInput
    assert service._receipt is None
    assert not service.read()["readiness"]["ready"]

    # 3. Reconnect and re-prepare, then replace receipt on a new connection without deadlocking.
    service.acquisition.handle_get_status = lambda query: SimpleNamespace(streaming=False, connected=True)
    await asyncio.wait_for(service.prepare(), timeout=2.0)
    service.acquisition.cached_descriptor = {**deepcopy(metadata), "connection_id": "conn-2"}
    second = await asyncio.wait_for(service.prepare(), timeout=2.0)
    assert second["connection_id"] == "conn-2"
    assert calls[-3][0] is EventType.DetachProcessingInput
    assert calls[-2][0] is EventType.PrepareSignalProcessing
    assert calls[-1][0] is EventType.AttachProcessingInput

    # 4. Acquisition module disappearing detaches/resets via _detach_and_reset_locked() without deadlocking.
    service.engine.is_module_running = lambda module: module == "processing"
    assert await asyncio.wait_for(service.prepare(), timeout=2.0) is None
    assert calls[-1][0] is EventType.ResetProcessingInput
    assert service._receipt is None


@pytest.mark.asyncio
async def test_prepare_and_detach_serialize_under_asyncio_lock_and_clean_up_cancelled_waiter(signal_service):
    service, _, _, calls = signal_service
    entered = asyncio.Event()
    release = asyncio.Event()
    original_request = service.commands.request

    async def slow_request(event, payload=None, *, timeout_s=None):
        if event is EventType.PrepareSignalProcessing:
            entered.set()
            await release.wait()
        return await original_request(event, payload)

    service.commands = SimpleNamespace(request=slow_request)

    prepare_task = asyncio.create_task(service.prepare())
    await asyncio.wait_for(entered.wait(), timeout=2.0)

    # A concurrent detach waits behind _input_lock and cleans up cleanly if cancelled while waiting.
    cancelled_detach = asyncio.create_task(service.detach())
    await asyncio.sleep(0)
    assert not cancelled_detach.done()
    cancelled_detach.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled_detach

    # Another detach queues behind _input_lock and completes after prepare() releases it.
    detach_task = asyncio.create_task(service.detach())
    await asyncio.sleep(0)
    assert not detach_task.done()

    release.set()
    receipt = await asyncio.wait_for(prepare_task, timeout=2.0)
    assert receipt["connection_id"] == "connection"
    drain = await asyncio.wait_for(detach_task, timeout=2.0)
    assert drain is not None
    assert service._receipt is None
    assert not service._input_lock.locked()
    assert not service.acquisition._lifecycle_lock.locked()
    with service.engine.admission.transition("processing"):
        assert service.engine.admission.owns("processing")
    assert [event for event, _ in calls] == [
        EventType.PrepareSignalProcessing,
        EventType.AttachProcessingInput,
        EventType.DetachProcessingInput,
    ]


@pytest.mark.asyncio
async def test_try_prepare_quarantines_timeout_and_propagates_cancellation(signal_service):
    from omnibci.application.services.command_result_service import CommandTimeoutError

    service, _, _, _ = signal_service

    async def timeout_request(event, payload=None, *, timeout_s=None):
        raise CommandTimeoutError("cmd-1", event.name, 0.1)

    service.commands = SimpleNamespace(request=timeout_request)
    assert await service.try_prepare() is None
    assert service.engine.admission.requires_recovery("processing")
    assert "cmd-1" in (service._preparation_error or "")
    assert "PrepareSignalProcessing" in (service._preparation_error or "")
    assert service.engine.admission.recovery_status["processing"] == service._preparation_error

    # Clear quarantine and ensure CancelledError propagates without swallowing or quarantining.
    service.engine.admission.clear_quarantine("processing")
    service.reset()

    async def cancelled_request(event, payload=None, *, timeout_s=None):
        raise asyncio.CancelledError()

    service.commands = SimpleNamespace(request=cancelled_request)
    with pytest.raises(asyncio.CancelledError):
        await service.try_prepare()
    assert not service.engine.admission.requires_recovery("processing")
    assert not service._input_lock.locked()


@pytest.mark.asyncio
async def test_try_prepare_rejected_by_admission_preserves_ready_state(signal_service):
    import contextvars

    service, _, _, _ = signal_service
    await service.prepare()
    assert service.read()["readiness"]["ready"] is True

    # Hold a processing transition in this context and run try_prepare() from a fresh context.
    with service.engine.admission.transition("processing"):
        foreign = contextvars.Context()
        result = await asyncio.create_task(service.try_prepare(), context=foreign)
        assert result is None

    state = service.read()
    assert state["readiness"]["ready"] is True
    assert state["source_error"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("event_kind", ["reset", "fault"])
async def test_external_reset_or_fault_during_get_descriptor_does_not_refill_stale_result(
    signal_service, event_kind,
):
    service, metadata, _, calls = signal_service
    first = await service.prepare()
    calls.clear()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_descriptor(**kwargs):
        entered.set()
        await release.wait()
        return {**deepcopy(metadata), "connection_id": "new-connection"}

    service.acquisition.get_descriptor = slow_descriptor
    prep_task = asyncio.create_task(service.prepare())
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    if event_kind == "reset":
        service.reset()
    else:
        service.on_input_fault(Event(EventType.ProcessingInputFault, {
            **{k: first[k] for k in ("generation", "engine_revision", "acquisition_revision", "input_id")},
            "reason": "Input queue overflow",
        }))

    release.set()
    result = await asyncio.wait_for(prep_task, timeout=1.0)
    assert result is None
    assert calls == []
    state = service.read()
    assert state["readiness"]["ready"] is False
    if event_kind == "reset":
        assert service._receipt is None
        assert state["source_error"] is None
    else:
        assert state["source_error"] == "Input queue overflow"
        assert service.engine.admission.requires_recovery("processing")


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["prepare_signal", "attach_input"])
async def test_external_reset_during_worker_commands_compensates_without_refilling(
    signal_service, stage,
):
    service, _, _, calls = signal_service
    original_request = service.commands.request

    async def resetting_request(event, payload=None, *, timeout_s=None):
        result = await original_request(event, payload)
        if (stage == "prepare_signal" and event is EventType.PrepareSignalProcessing) or (
            stage == "attach_input" and event is EventType.AttachProcessingInput
        ):
            service.reset()
        return result

    service.commands = SimpleNamespace(request=resetting_request)
    assert await service.prepare() is None
    assert service._receipt is None
    assert service._pending_receipt is None
    assert service._preparation_error is None
    assert service.read()["readiness"]["ready"] is False
    assert calls[-1][0] is EventType.DetachProcessingInput


@pytest.mark.asyncio
async def test_prepare_direct_unknown_outcomes_quarantine_and_cancellation_does_not(signal_service):
    from omnibci.application.events import CommandFailureKind, CommandResult
    from omnibci.application.services.command_result_service import (
        CommandDeliveryError,
        CommandExecutionError,
        CommandTimeoutError,
    )

    service, _, _, _ = signal_service

    # 1. CommandTimeoutError -> quarantines
    async def fail_with(exc):
        async def _req(event, payload=None, *, timeout_s=None):
            raise exc
        service.commands = SimpleNamespace(request=_req)
        with pytest.raises(type(exc)):
            await service.prepare()

    await fail_with(CommandTimeoutError("t1", "PrepareSignalProcessing", 0.5))
    assert service.engine.admission.requires_recovery("processing")

    # 2. CommandDeliveryError(execution_unknown=True) -> quarantines; execution_unknown=False -> does not
    service.engine.admission.clear_quarantine("processing")
    service.reset()
    await fail_with(CommandDeliveryError("d1", "PrepareSignalProcessing", "unsent", execution_unknown=False))
    assert not service.engine.admission.requires_recovery("processing")

    service.reset()
    await fail_with(CommandDeliveryError("d2", "PrepareSignalProcessing", "lost", execution_unknown=True))
    assert service.engine.admission.requires_recovery("processing")

    # 3. PROCESSING_CLEANUP_FAILED -> quarantines; other CommandExecutionError -> does not
    service.engine.admission.clear_quarantine("processing")
    service.reset()
    await fail_with(CommandExecutionError(CommandResult(
        "e1", "PrepareSignalProcessing", False, "bad state", "OTHER_ERROR", CommandFailureKind.EXECUTION_FAILED,
    )))
    assert not service.engine.admission.requires_recovery("processing")

    service.reset()
    await fail_with(CommandExecutionError(CommandResult(
        "e2", "PrepareSignalProcessing", False, "cleanup failed", "PROCESSING_CLEANUP_FAILED",
        CommandFailureKind.EXECUTION_FAILED,
    )))
    assert service.engine.admission.requires_recovery("processing")

    # 4. Compensation failure on AttachProcessingInput error -> quarantines
    service.engine.admission.clear_quarantine("processing")
    service.reset()
    original_request = service.commands.request

    async def attach_and_detach_fail(event, payload=None, *, timeout_s=None):
        if event is EventType.PrepareSignalProcessing:
            return SimpleNamespace(data=deepcopy(payload["receipt"]))
        if event is EventType.AttachProcessingInput:
            raise RuntimeError("attach failed")
        if event is EventType.DetachProcessingInput:
            raise RuntimeError("detach compensation failed")
        return await original_request(event, payload)

    service.commands = SimpleNamespace(request=attach_and_detach_fail)
    with pytest.raises(RuntimeError, match="attach failed"):
        await service.prepare()
    assert service.engine.admission.requires_recovery("processing")

    # 5. CancelledError -> propagates without quarantine
    service.engine.admission.clear_quarantine("processing")
    service.reset()

    async def cancel_req(event, payload=None, *, timeout_s=None):
        raise asyncio.CancelledError()

    service.commands = SimpleNamespace(request=cancel_req)
    with pytest.raises(asyncio.CancelledError):
        await service.prepare()
    assert not service.engine.admission.requires_recovery("processing")


@pytest.mark.asyncio
async def test_stale_input_fault_after_clear_quarantine_cannot_requarantine(signal_service):
    service, _, _, _ = signal_service
    receipt = await service.prepare()

    # Simulate clear_quarantine arriving after on_input_fault sampled epoch but before quarantine().
    real_quarantine = service.engine.admission.quarantine

    def racing_quarantine(reason, scopes=None, *, expected_epoch=None):
        service.reset()
        service.engine.admission.clear_quarantine("processing")
        return real_quarantine(reason, scopes, expected_epoch=expected_epoch)

    service.engine.admission.quarantine = racing_quarantine
    fault = {
        **{k: receipt[k] for k in ("generation", "engine_revision", "acquisition_revision", "input_id")},
        "reason": "late input overflow",
    }
    service.on_input_fault(Event(EventType.ProcessingInputFault, fault))
    assert not service.engine.admission.requires_recovery("processing")
    assert service._receipt is None
    assert service._preparation_error is None


@pytest.mark.asyncio
async def test_bound_key_independent_copy_and_listeners_run_outside_state_lock(signal_service):
    import threading

    service, _, _, calls = signal_service
    lock_free_in_listener = []

    def check_listener():
        # Verify another thread can acquire _state_lock immediately (proves current thread does not hold it).
        acquired = []

        def probe():
            got = service._state_lock.acquire(blocking=False)
            if got:
                service._state_lock.release()
            acquired.append(got)

        t = threading.Thread(target=probe)
        t.start()
        t.join(timeout=1.0)
        lock_free_in_listener.append(acquired == [True])

    service.add_state_listener(check_listener)
    original = await service.prepare()
    assert len(calls) == 2
    assert lock_free_in_listener and all(lock_free_in_listener)

    # Mutate processing_revision only (keeping source/input equal) -> revision reuse still sends only 2 commands.
    service.engine.applied_snapshot["CONFIG.module_revisions"]["processing"] = "rev-2"
    reused = await service.prepare()
    assert reused["input_id"] == original["input_id"]
    assert reused["processing_revision"] == "rev-2"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_queued_prepare_rejects_after_preceding_prepare_quarantines_processing(signal_service):
    from omnibci.application.configuration.errors import ProfileRevisionConflict
    from omnibci.application.services.command_result_service import CommandTimeoutError

    service, _, _, calls = signal_service
    entered = asyncio.Event()
    release = asyncio.Event()
    original_request = service.commands.request
    attempt = 0

    async def first_times_out(event, payload=None, *, timeout_s=None):
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            entered.set()
            await release.wait()
            raise CommandTimeoutError("cmd-timeout", event.name, 0.1)
        return await original_request(event, payload)

    service.commands = SimpleNamespace(request=first_times_out)

    first = asyncio.create_task(service.prepare())
    await asyncio.wait_for(entered.wait(), timeout=1.0)

    # Second caller passes @admitted("processing") while first holds _input_lock.
    second = asyncio.create_task(service.prepare())
    await asyncio.sleep(0)
    assert not second.done()

    release.set()
    with pytest.raises(CommandTimeoutError, match="cmd-timeout") as first_err:
        await asyncio.wait_for(first, timeout=1.0)
    assert service.engine.admission.requires_recovery("processing")

    with pytest.raises(ProfileRevisionConflict, match="recovery"):
        await asyncio.wait_for(second, timeout=1.0)

    # Queued caller must not have dispatched worker commands or overwritten the timeout error.
    assert attempt == 1
    assert calls == []
    assert service._receipt is None
    assert service._pending_receipt is None
    assert service._preparation_error == str(first_err.value)
    assert service.read()["readiness"]["ready"] is False


@pytest.mark.asyncio
async def test_queued_prepare_rejects_when_input_fault_has_not_yet_published_quarantine(signal_service):
    import threading
    from omnibci.application.configuration.errors import ProfileRevisionConflict

    service, _, _, calls = signal_service
    first = await service.prepare()
    calls.clear()

    # Pause on_input_fault after updating _state_lock (setting _fault_epoch & _preparation_error)
    # and before quarantine() runs.
    fault_in_quarantine = threading.Event()
    release_fault = threading.Event()
    real_quarantine = service.engine.admission.quarantine

    def paused_quarantine(reason, scopes=None, *, expected_epoch=None):
        fault_in_quarantine.set()
        assert release_fault.wait(timeout=2.0)
        return real_quarantine(reason, scopes, expected_epoch=expected_epoch)

    service.engine.admission.quarantine = paused_quarantine

    fault = Event(EventType.ProcessingInputFault, {
        **{k: first[k] for k in ("generation", "engine_revision", "acquisition_revision", "input_id")},
        "reason": "Input overflow before quarantine publish",
    })
    fault_thread = threading.Thread(target=service.on_input_fault, args=(fault,), daemon=True)
    fault_thread.start()
    try:
        assert await asyncio.to_thread(fault_in_quarantine.wait, 2.0)
        assert not service.engine.admission.requires_recovery("processing")

        # Preparation sees _fault_epoch == current quarantine_epoch and rejects without worker commands.
        with pytest.raises(ProfileRevisionConflict, match="recovery"):
            await service.prepare()
        assert calls == []
        assert service._preparation_error == "Input overflow before quarantine publish"
        assert service.read()["readiness"]["ready"] is False
    finally:
        release_fault.set()
        fault_thread.join(timeout=2.0)
        service.engine.admission.quarantine = real_quarantine

    assert service.engine.admission.requires_recovery("processing")


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,fault_timing", [
    ("stopped-acquisition", "waiting-lock"),
    ("stopped-acquisition", "during-command"),
    ("disconnected-source", "waiting-lock"),
    ("disconnected-source", "during-command"),
])
async def test_early_return_cleanup_does_not_overwrite_concurrent_input_fault(
    signal_service, reason, fault_timing,
):
    service, _, _, calls = signal_service
    first = await service.prepare()
    calls.clear()
    fault_event = Event(EventType.ProcessingInputFault, {
        **{k: first[k] for k in ("generation", "engine_revision", "acquisition_revision", "input_id")},
        "reason": "overflow",
    })

    if reason == "stopped-acquisition":
        service.engine.is_module_running = lambda module: module == "processing"
    else:
        service.acquisition.handle_get_status = lambda query: SimpleNamespace(streaming=False, connected=False)

    if fault_timing == "waiting-lock":
        # Hold acquisition._lifecycle_lock so _detach_input waits, then fire on_input_fault before releasing.
        await service.acquisition._lifecycle_lock.acquire()
        try:
            prep = asyncio.create_task(service.prepare())
            await asyncio.sleep(0)
            service.on_input_fault(fault_event)
        finally:
            service.acquisition._lifecycle_lock.release()
        assert await asyncio.wait_for(prep, timeout=1.0) is None
        assert calls == []
    else:
        original_request = service.commands.request

        async def fault_during_cleanup(event, payload=None, *, timeout_s=None):
            result = await original_request(event, payload)
            service.on_input_fault(fault_event)
            return result

        service.commands = SimpleNamespace(request=fault_during_cleanup)
        assert await service.prepare() is None
        expected_cmd = (
            EventType.ResetProcessingInput if reason == "stopped-acquisition"
            else EventType.DetachProcessingInput
        )
        assert [event for event, _ in calls] == [expected_cmd]

    assert service.engine.admission.requires_recovery("processing")
    assert service._preparation_error == "overflow"
    assert service._fault_epoch == service.engine.admission.quarantine_epoch("processing")
    state = service.read()
    assert state["source_error"] == "overflow"
    assert state["readiness"]["ready"] is False


@pytest.mark.asyncio
async def test_signal_setup_thread_interleaving_stress_10000_iterations(signal_service):
    import threading
    import time

    service, _, _, _ = signal_service
    errors = []
    stop = threading.Event()
    read_count = 0
    prepare_count = 0
    fault_count = 0
    faulted_inputs = set()
    deadline = time.monotonic() + 15.0

    def goals_met() -> bool:
        return (
            read_count >= 10_000
            and prepare_count >= 100
            and fault_count >= 50
            and len(faulted_inputs) >= 10
        )

    def reader_loop():
        nonlocal read_count
        try:
            while not stop.is_set():
                state = service.read()
                ready = state["readiness"]["ready"]
                assert isinstance(ready, bool)
                if ready:
                    assert state["source_error"] is None
                    assert state["readiness"]["receipt"] is not None
                else:
                    assert state["readiness"]["receipt"] is None
                if state["source_error"] is not None:
                    assert ready is False
                read_count += 1
                if goals_met() or time.monotonic() >= deadline:
                    stop.set()
        except BaseException as exc:
            errors.append(exc)
            stop.set()

    def fault_loop():
        nonlocal fault_count
        try:
            while not stop.is_set():
                with service._state_lock:
                    candidate = service._receipt or service._pending_receipt
                if candidate is not None:
                    service.on_input_fault(Event(EventType.ProcessingInputFault, {
                        "generation": candidate.generation,
                        "engine_revision": candidate.engine_revision,
                        "acquisition_revision": candidate.acquisition_revision,
                        "input_id": candidate.input_id,
                        "reason": f"stress fault {fault_count}",
                    }))
                    fault_count += 1
                    faulted_inputs.add(candidate.input_id)
                else:
                    threading.Event().wait(0.0001)
                if time.monotonic() >= deadline:
                    stop.set()
        except BaseException as exc:
            errors.append(exc)
            stop.set()

    reader = threading.Thread(target=reader_loop, daemon=True)
    faulter = threading.Thread(target=fault_loop, daemon=True)
    reader.start()
    faulter.start()
    try:
        while not stop.is_set() and not errors:
            service.reset()
            service.engine.admission.clear_quarantine("processing")
            await service.try_prepare()
            prepare_count += 1
            await asyncio.sleep(0)
            if goals_met() or time.monotonic() >= deadline:
                stop.set()
    finally:
        stop.set()
        reader.join(timeout=5.0)
        faulter.join(timeout=5.0)

    assert not errors
    assert goals_met(), (
        f"Stress thresholds not met before deadline: reads={read_count}, "
        f"prepares={prepare_count}, faults={fault_count}, inputs={len(faulted_inputs)}"
    )

    # Assert terminal consistency on the live post-prepare/post-fault state (no trailing reset()).
    with service._state_lock:
        live_receipt = service._receipt
        live_pending = service._pending_receipt
        live_error = service._preparation_error
    assert live_pending is None
    live_state = service.read()
    assert live_state["source_error"] == live_error
    expected_ready = (
        live_receipt is not None
        and live_error is None
        and not service.engine.admission.requires_recovery("processing")
    )
    assert live_state["readiness"]["ready"] is expected_ready
    assert (live_state["readiness"]["receipt"] is not None) is expected_ready


@pytest.mark.asyncio
async def test_attach_fence_four_quadrants_with_concurrent_acquisition_stop(signal_service):
    import contextvars

    service, _, _, calls = signal_service

    # Quadrant 1: Acquisition stop begins BEFORE prepare() -> fast-check returns None cleanly.
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()

    async def hold_acq_stop():
        async with service.engine.admission.stop_transition("acquisition"):
            stop_entered.set()
            await release_stop.wait()

    stop_task = asyncio.create_task(hold_acq_stop())
    await asyncio.wait_for(stop_entered.wait(), timeout=1.0)
    try:
        assert await asyncio.wait_for(service.prepare(), timeout=1.0) is None
        assert calls == []
        assert not service.engine.admission.requires_recovery("processing")
        assert service._preparation_error is None
    finally:
        release_stop.set()
        await asyncio.wait_for(stop_task, timeout=1.0)

    # Quadrant 2: Acquisition stop begins DURING PrepareSignalProcessing (before run_serialized) ->
    # recheck inside run_serialized rejects AttachProcessingInput, exits lock, sends ResetProcessingInput,
    # returns None cleanly without DetachProcessingInput, quarantine, or _preparation_error.
    calls.clear()
    original_request = service.commands.request
    q2_stop_task = None
    q2_release = asyncio.Event()
    q2_entered = asyncio.Event()

    async def q2_request(event, payload=None, *, timeout_s=None):
        nonlocal q2_stop_task
        if event is EventType.ResetProcessingInput:
            assert not service.acquisition._lifecycle_lock.locked()
        result = await original_request(event, payload)
        if event is EventType.PrepareSignalProcessing:
            async def start_stop():
                async with service.engine.admission.stop_transition("acquisition"):
                    q2_entered.set()
                    await q2_release.wait()
            q2_stop_task = asyncio.create_task(start_stop(), context=contextvars.Context())
            await asyncio.wait_for(q2_entered.wait(), timeout=1.0)
        return result

    service.commands = SimpleNamespace(request=q2_request)
    try:
        assert await asyncio.wait_for(service.prepare(), timeout=1.0) is None
    finally:
        q2_release.set()
        if q2_stop_task is not None:
            await asyncio.wait_for(q2_stop_task, timeout=1.0)

    assert [event for event, _ in calls] == [
        EventType.PrepareSignalProcessing,
        EventType.ResetProcessingInput,
    ]
    assert not service.engine.admission.requires_recovery("processing")
    assert service._preparation_error is None
    assert service._receipt is None and service._pending_receipt is None
    assert not service.acquisition._lifecycle_lock.locked()

    # Quadrant 3: Attach enters run_serialized BEFORE stop's StopAndDrain acquires _lifecycle_lock ->
    # AttachProcessingInput completes first and real AcquisitionAppService.handle_stop_and_drain() runs
    # strictly afterward, remaining pending until the attached consumer acknowledges drain.
    from omnibci.application.events import AcquisitionSnapshot, CommandResult
    from omnibci.application.services.acquisition_service import AcquisitionAppService

    calls.clear()
    order = []
    consumer_attached = False
    attach_entered = asyncio.Event()
    release_attach = asyncio.Event()
    drain_dispatched = asyncio.Event()
    consumer_ack = asyncio.Event()

    async def q3_request(event, payload=None, *, timeout_s=None):
        nonlocal consumer_attached
        if event is EventType.AttachProcessingInput:
            assert real_acq._lifecycle_lock.locked()
            order.append("attach_start")
            attach_entered.set()
            await release_attach.wait()
            res = await original_request(event, payload)
            consumer_attached = True
            order.append("attach_done")
            return res
        if event is EventType.StopAndDrain:
            assert consumer_attached is True
            order.append("drain_waiting_consumer")
            drain_dispatched.set()
            await consumer_ack.wait()
            order.append("drain_confirmed")
            return CommandResult(
                "drain-1", "StopAndDrain", True,
                data=StreamDrainReceipt(
                    "generation", "a" * 64, 5, 1, False,
                    processing_revision="p" * 64, engine_revision="s" * 64,
                ).to_dict(),
            )
        return await original_request(event, payload)

    real_acq = AcquisitionAppService(
        SimpleNamespace(request=q3_request),
        admission=service.engine.admission,
    )
    real_acq.on_acquisition_state(
        Event(EventType.AcquisitionState, AcquisitionSnapshot(True, True, "connection"))
    )
    real_acq.get_descriptor = service.acquisition.get_descriptor
    saved_acq = service.acquisition
    service.acquisition = real_acq
    service.commands = SimpleNamespace(request=q3_request)
    try:
        prep_task = asyncio.create_task(service.prepare())
        await asyncio.wait_for(attach_entered.wait(), timeout=1.0)

        async def stop_and_drain_after_attach():
            async with service.engine.admission.stop_transition("acquisition"):
                return await real_acq.handle_stop_and_drain()

        drain_task = asyncio.create_task(stop_and_drain_after_attach(), context=contextvars.Context())
        await asyncio.sleep(0)
        assert order == ["attach_start"]
        release_attach.set()
        receipt = await asyncio.wait_for(prep_task, timeout=1.0)
        assert receipt is not None

        # Drain must reach StopAndDrain only after attach completed, and wait for consumer ack.
        await asyncio.wait_for(drain_dispatched.wait(), timeout=1.0)
        assert not drain_task.done()
        consumer_ack.set()
        drain_receipt = await asyncio.wait_for(drain_task, timeout=1.0)
        assert drain_receipt.completed_trials == 1
        assert drain_receipt.processing_revision == "p" * 64
        assert order == ["attach_start", "attach_done", "drain_waiting_consumer", "drain_confirmed"]
        assert not real_acq._lifecycle_lock.locked()
    finally:
        service.acquisition = saved_acq

    # Quadrant 4: Stop holds _lifecycle_lock during StopAndDrain BEFORE attach enters run_serialized ->
    # attach waits behind StopAndDrain, then recheck sees stop_transition / stopped acquisition,
    # rejects AttachProcessingInput, and sends ResetProcessingInput outside run_serialized.
    service.reset()
    calls.clear()
    q4_drain_entered = asyncio.Event()
    q4_release_drain = asyncio.Event()
    q4_prep_reached_lock = asyncio.Event()
    q4_release_stop_transition = asyncio.Event()

    async def q4_stop_holding_lock():
        async with service.engine.admission.stop_transition("acquisition"):
            async with service.acquisition._lifecycle_lock:
                q4_drain_entered.set()
                await q4_release_drain.wait()
            # Real stop_module("acquisition") keeps stop_transition held until worker teardown completes.
            await q4_release_stop_transition.wait()
            service.engine.is_module_running = lambda module: module == "processing"

    q4_stop_task = None

    async def q4_request(event, payload=None, *, timeout_s=None):
        nonlocal q4_stop_task
        if event is EventType.ResetProcessingInput:
            assert not service.acquisition._lifecycle_lock.locked()
        res = await original_request(event, payload)
        if event is EventType.PrepareSignalProcessing:
            q4_stop_task = asyncio.create_task(q4_stop_holding_lock(), context=contextvars.Context())
            await asyncio.wait_for(q4_drain_entered.wait(), timeout=1.0)
            q4_prep_reached_lock.set()
        return res

    service.commands = SimpleNamespace(request=q4_request)
    q4_prep = asyncio.create_task(service.prepare())
    await asyncio.wait_for(q4_prep_reached_lock.wait(), timeout=1.0)
    await asyncio.sleep(0)
    assert not q4_prep.done()
    try:
        q4_release_drain.set()
        assert await asyncio.wait_for(q4_prep, timeout=1.0) is None
    finally:
        q4_release_stop_transition.set()
        if q4_stop_task is not None:
            await asyncio.wait_for(q4_stop_task, timeout=1.0)
    assert [event for event, _ in calls] == [
        EventType.PrepareSignalProcessing,
        EventType.ResetProcessingInput,
    ]
    assert not service.engine.admission.requires_recovery("processing")
    assert service._preparation_error is None
    assert not service.acquisition._lifecycle_lock.locked()


@pytest.mark.asyncio
async def test_attach_fence_reset_cleanup_failure_quarantines_processing(signal_service):
    import contextvars

    service, _, _, calls = signal_service
    original_request = service.commands.request
    stop_entered = asyncio.Event()
    release_stop = asyncio.Event()
    stop_task = None

    async def fail_reset(event, payload=None, *, timeout_s=None):
        nonlocal stop_task
        if event is EventType.PrepareSignalProcessing:
            res = await original_request(event, payload)
            async def start_stop():
                async with service.engine.admission.stop_transition("acquisition"):
                    stop_entered.set()
                    await release_stop.wait()
            stop_task = asyncio.create_task(start_stop(), context=contextvars.Context())
            await asyncio.wait_for(stop_entered.wait(), timeout=1.0)
            return res
        if event is EventType.ResetProcessingInput:
            raise RuntimeError("processor reset failed")
        return await original_request(event, payload)

    service.commands = SimpleNamespace(request=fail_reset)
    try:
        with pytest.raises(RuntimeError, match="processor reset failed"):
            await asyncio.wait_for(service.prepare(), timeout=1.0)
    finally:
        release_stop.set()
        if stop_task is not None:
            await asyncio.wait_for(stop_task, timeout=1.0)

    assert service.engine.admission.requires_recovery("processing")
    assert service._preparation_error == "processor reset failed"
    assert not any(event is EventType.AttachProcessingInput for event, _ in calls)
    assert not any(event is EventType.DetachProcessingInput for event, _ in calls)
    assert not service.acquisition._lifecycle_lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize("acq_stopped_during_attach", [False, True])
async def test_dispatched_attach_failure_compensates_outside_run_serialized_without_deadlock(
    signal_service, acq_stopped_during_attach,
):
    service, _, _, calls = signal_service
    original_request = service.commands.request

    async def fail_attach(event, payload=None, *, timeout_s=None):
        if event is EventType.AttachProcessingInput:
            assert service.acquisition._lifecycle_lock.locked()
            if acq_stopped_during_attach:
                service.engine.is_module_running = lambda module: module == "processing"
            raise RuntimeError("attach failed on worker")
        return await original_request(event, payload)

    service.commands = SimpleNamespace(request=fail_attach)
    with pytest.raises(RuntimeError, match="attach failed on worker"):
        await asyncio.wait_for(service.prepare(), timeout=1.0)

    expected_cleanup = (
        EventType.ResetProcessingInput if acq_stopped_during_attach
        else EventType.DetachProcessingInput
    )
    assert [event for event, _ in calls] == [
        EventType.PrepareSignalProcessing,
        expected_cleanup,
    ]
    assert service._receipt is None and service._pending_receipt is None
    assert not service.acquisition._lifecycle_lock.locked()


@pytest.mark.asyncio
async def test_signal_setup_prepare_offloads_decoder_catalog_lookup(signal_service):
    import threading

    service, _, _, _ = signal_service
    loop_tid = threading.get_ident()
    entered, release = threading.Event(), threading.Event()
    lookup_tid = None
    orig_get = service.profiles.get_plugin_configuration

    def paused_lookup(kind, selection):
        nonlocal lookup_tid
        lookup_tid = threading.get_ident()
        entered.set()
        assert release.wait(timeout=5.0)
        return orig_get(kind, selection)

    service.profiles.get_plugin_configuration = paused_lookup
    prep_task = asyncio.create_task(service.prepare())
    try:
        assert await asyncio.to_thread(entered.wait, 2.0)
        assert lookup_tid != loop_tid
        for _ in range(3):
            await asyncio.sleep(0.01)
    finally:
        release.set()

    receipt = await asyncio.wait_for(prep_task, timeout=3.0)
    assert receipt is not None


@pytest.mark.asyncio
async def test_prepare_observes_acquisition_without_triggering_runtime_settings_read(signal_service):
    from unittest.mock import Mock
    from omnibci.application.queries.acquisition_queries import GetAcquisitionStatusQuery
    from omnibci.application.services.acquisition_service import AcquisitionAppService
    from omnibci.bootstrap import _RuntimeSettings

    service, _, _, _ = signal_service
    get_calls = 0
    stopped_view = SimpleNamespace(is_engine_ready=False, applied_snapshot=None)
    runtime_settings = _RuntimeSettings(stopped_view, service.profiles)
    orig_get = runtime_settings.get

    def counting_get(key, default=None):
        nonlocal get_calls
        get_calls += 1
        return orig_get(key, default)

    runtime_settings.get = counting_get
    service.acquisition = AcquisitionAppService(Mock(), settings=runtime_settings)

    # Disconnected in-memory observation returns None cleanly without hitting _RuntimeSettings.get().
    assert await service.prepare() is None
    assert get_calls == 0

    # Control: handle_get_status() on the same instance hits _RuntimeSettings.get().
    service.acquisition.handle_get_status(GetAcquisitionStatusQuery())
    assert get_calls > 0
