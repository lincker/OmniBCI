"""Unit tests for typed RuntimeIdentity, PreparedModuleConfig, and internal command receipts."""

from __future__ import annotations

from copy import copy, deepcopy
from dataclasses import FrozenInstanceError
import pickle
import threading
from types import MappingProxyType
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from omnibci.application.command_contracts import command_contract
from omnibci.application.commands.engine_commands import StartEngineCommand
from omnibci.application.configuration.definitions import (
    PreparedModuleConfig,
    RuntimeIdentity,
    RuntimeSnapshot,
)
from omnibci.application.events import (
    ActuationResumeReceipt,
    ActuationSettleReceipt,
    CommandRequest,
    CommandResult,
    ProcessingAttachmentReceipt,
    ProcessingConfigurationReceipt,
    ProcessingResetReceipt,
    SignalPreparationReceipt,
    SourceCheckpointReceipt,
    SourceRestoreReceipt,
    StimulationPauseReceipt,
)
from omnibci.application.services.command_result_service import (
    CommandExecutionError,
    CommandResultBroker,
)
from omnibci.application.services.engine_service import NeuroEngineService
from omnibci.application.services.signal_setup_service import SignalSetupService
from omnibci.application.services.stimulation_service import StimulationAppService
from omnibci.domain.ports.acquisition import SourceCheckpoint
from omnibci.domain.signal_info import ChannelDescriptor, SignalInfo
from omnibci.shared.events import Event, EventType

_SHA_A = "a" * 64
_SHA_B = "b" * 64


class _MutableStr(str):
    def __new__(cls, text: str, meta: Any) -> "_MutableStr":
        obj = super().__new__(cls, text)
        obj.meta = meta
        return obj

    meta: Any


class _MutableInt(int):
    def __new__(cls, value: int, meta: Any) -> "_MutableInt":
        obj = super().__new__(cls, value)
        obj.meta = meta
        return obj

    meta: Any


def _attempt_setitem(target: Any, key: str, value: Any) -> None:
    target[key] = value


class _DispatcherDouble:
    """Minimal CommandDispatcherPort double for CommandResultBroker contract tests."""

    is_engine_ready = True
    is_ready = True

    def __init__(self, reply_data: Any) -> None:
        self._reply_data = reply_data
        self.broker: CommandResultBroker | None = None

    def is_command_ready(self, event_type: EventType) -> bool:
        return True

    def dispatch(self, event: Event) -> None:
        req = CommandRequest.from_value(event.data)
        assert req is not None and self.broker is not None
        result = CommandResult(
            command_id=req.command_id,
            command=event.type.name,
            ok=True,
            data=self._reply_data,
        )
        threading.Thread(
            target=lambda: self.broker.on_result(Event(EventType.CommandResult, result))
            if self.broker is not None
            else None,
            daemon=True,
        ).start()


class TestRuntimeIdentity:
    def test_immutability_and_mutation_isolation(self) -> None:
        source_revisions: dict[str, str | None] = {"acquisition": _SHA_A, "processing": None}
        identity = RuntimeIdentity(
            generation="gen-1",
            engine_revision=_SHA_B,
            operation_id="op-1",
            module_revisions=source_revisions,
        )

        # Mutating caller dict does not affect RuntimeIdentity.
        source_revisions["acquisition"] = "mutated"
        assert identity.module_revision("acquisition") == _SHA_A

        # Mutating returned revisions copy does not affect RuntimeIdentity.
        exported = identity.revisions_dict()
        exported["acquisition"] = "changed"
        assert identity.module_revision("acquisition") == _SHA_A

        # Direct mutation is forbidden at both attribute and mapping level.
        with pytest.raises(FrozenInstanceError):
            setattr(identity, "generation", "gen-2")
        with pytest.raises(TypeError):
            _attempt_setitem(identity.module_revisions, "acquisition", "changed")

        # copy / deepcopy are safe on MappingProxyType-backed identity.
        assert copy(identity) is identity
        assert deepcopy(identity) is identity

    def test_rejects_invalid_identity_field_types_dynamically(self) -> None:
        bad_str = _MutableStr("gen-1", MappingProxyType({"k": "v"}))
        bad_revisions: Any = [("acquisition", _SHA_A)]
        bad_empty: Any = []
        bad_calls: list[Callable[[], Any]] = [
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.generation": ["gen-1"]}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.generation": bad_str}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.engine_revision": 42}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.engine_revision": bad_str}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.operation_id": {"id": "op"}}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.operation_id": bad_str}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.module_revisions": "not-a-mapping"}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.module_revisions": {"acquisition": ["mut"]}}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.module_revisions": {"acquisition": bad_str}}),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.module_revisions": {bad_str: _SHA_A}}),
            lambda: RuntimeIdentity.from_snapshot(
                {"CONFIG.module_revisions": {"acquisition": MappingProxyType({"k": "v"})}}
            ),
            lambda: RuntimeIdentity.from_snapshot({"CONFIG.module_revisions": {1: _SHA_A}}),
            lambda: RuntimeIdentity().with_updates(module_revisions=bad_revisions),
            lambda: RuntimeIdentity().with_updates(module_revisions=bad_empty),
        ]
        for call in bad_calls:
            with pytest.raises(TypeError):
                call()

    def test_wire_identity_updates_and_receipt_matching(self) -> None:
        identity = RuntimeIdentity(
            generation="gen-1",
            engine_revision=_SHA_B,
            operation_id="op-1",
            module_revisions={"processing": _SHA_A},
        )
        assert identity.wire_identity() == {"generation": "gen-1", "engine_revision": _SHA_B}
        assert identity.wire_identity("processing") == {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "expected_revision": _SHA_A,
        }

        updated = identity.with_updates(generation="gen-2", engine_revision=None)
        assert updated.generation == "gen-2"
        assert updated.engine_revision is None
        assert updated.operation_id == "op-1"
        assert updated.module_revision("processing") == _SHA_A

        receipt = {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "module_revision": _SHA_A,
            "paused": True,
            "renderer_stopped": True,
        }
        assert identity.matches_receipt(receipt, "paused", "renderer_stopped", module="processing")
        assert not identity.matches_receipt(
            {**receipt, "generation": "other"}, "paused", module="processing"
        )
        assert not identity.matches_receipt(
            {**receipt, "paused": 1}, "paused", module="processing"
        )
        assert not identity.matches_receipt(None, "paused")

    def test_from_snapshot_variants(self) -> None:
        raw: dict[str, Any] = {
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": _SHA_B,
            "CONFIG.operation_id": "op-1",
            "CONFIG.module_revisions": {"acquisition": _SHA_A},
        }
        from_dict = RuntimeIdentity.from_snapshot(raw)
        config = PreparedModuleConfig.from_snapshot(raw)
        assert RuntimeIdentity.from_snapshot(from_dict) is from_dict
        assert RuntimeIdentity.from_snapshot(config) == from_dict
        assert RuntimeIdentity.from_snapshot(None) == RuntimeIdentity()


class TestPreparedModuleConfig:
    def _sample_snapshot(self) -> dict[str, Any]:
        return {
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": _SHA_B,
            "CONFIG.operation_id": "op-1",
            "CONFIG.module_revisions": {
                "acquisition": _SHA_A,
                "processing": _SHA_B,
                "stimulation": _SHA_A,
            },
            "NEUROENGINE.queue_size": 64,
            "STIMULATION.auto_spawn": False,
            "STIMULATION.renderer": "moderngl",
            "PLUGINS.bindings": [
                {
                    "slot": "acquisition.source",
                    "kind": "acquisition",
                    "selection": {"package_id": "acme.src", "contribution_id": "default", "version": "1.0.0"},
                    "parameters": {"channels": [1, 2], "nested": {"gain": 2.5}},
                },
                {
                    "slot": "stimulation.paradigm",
                    "kind": "paradigm",
                    "selection": {"package_id": "acme.stim", "contribution_id": "default", "version": "1.0.0"},
                    "parameters": {"targets": [1, 2, 3]},
                },
            ],
            "PLUGINS.artifacts": {
                "acquisition.source": {"root": "/tmp/src", "tags": ["v1"]},
            },
            "PLUGINS.expected_content_sha256": {
                "stimulation.paradigm": _SHA_A,
            },
        }

    def test_deep_immutability_deepcopy_and_round_trip(self) -> None:
        raw = self._sample_snapshot()
        expected = deepcopy(raw)
        config = PreparedModuleConfig.from_snapshot(raw)

        # Exact round-trip equality and deepcopy safety.
        assert config.to_dict() == expected
        assert copy(config) is config
        assert deepcopy(config) is config
        assert PreparedModuleConfig.from_snapshot(config) is config

        # Mutating input dict after construction does not leak into config.
        raw["CONFIG.module_revisions"]["acquisition"] = "mutated"
        raw["PLUGINS.bindings"][0]["parameters"]["channels"].append(99)
        raw["PLUGINS.bindings"][0]["parameters"]["nested"]["gain"] = 99.0
        raw["PLUGINS.artifacts"]["acquisition.source"]["tags"].append("mutated")
        assert config.to_dict() == expected

        # Mutating exported dict does not leak into config.
        exported = config.to_dict()
        exported["PLUGINS.bindings"][0]["parameters"]["nested"]["gain"] = -1.0
        exported["PLUGINS.expected_content_sha256"]["stimulation.paradigm"] = "mutated"
        assert config.to_dict() == expected

        # Direct nested mutation raises TypeError / FrozenInstanceError.
        with pytest.raises(FrozenInstanceError):
            setattr(config, "identity", RuntimeIdentity())
        with pytest.raises(TypeError):
            _attempt_setitem(config.settings, "STIMULATION.renderer", "pyopengl")
        nested_params = config.bindings[0]["parameters"]["nested"]
        with pytest.raises(TypeError):
            _attempt_setitem(nested_params, "gain", 0.0)
        assert config.artifacts is not None
        with pytest.raises(TypeError):
            _attempt_setitem(config.artifacts["acquisition.source"], "root", "/bad")
        assert config.expected_content_sha256 is not None
        with pytest.raises(TypeError):
            _attempt_setitem(config.expected_content_sha256, "stimulation.paradigm", "bad")

    @pytest.mark.parametrize(
        "snapshot",
        [
            {"NEUROENGINE.queue_size": 32},
            {"CONFIG.generation": "gen-1", "CONFIG.engine_revision": None},
            {"CONFIG.generation": None, "CONFIG.module_revisions": {"stimulation": _SHA_A}},
            {"CONFIG.module_revisions": None},
            {"PLUGINS.expected_content_sha256": None},
            {"PLUGINS.bindings": [], "CONFIG.engine_revision": "engine"},
        ],
    )
    def test_round_trip_preserves_absent_vs_explicit_none_keys(self, snapshot: dict[str, Any]) -> None:
        config = PreparedModuleConfig.from_snapshot(snapshot)
        assert config.to_dict() == snapshot

    @pytest.mark.parametrize(
        "malformed",
        [
            {"CONFIG.module_revisions": "bad"},
            {"PLUGINS.bindings": None},
            {"PLUGINS.bindings": ()},
            {"PLUGINS.bindings": "bad"},
            {"PLUGINS.bindings": ["not-a-mapping"]},
            {"PLUGINS.artifacts": None},
            {"PLUGINS.artifacts": ["bad"]},
            {"PLUGINS.artifacts": {"processing.decoder": []}},
            {"PLUGINS.artifacts": {"processing.decoder": "bad"}},
            {"PLUGINS.expected_content_sha256": "bad"},
            {"NEUROENGINE.queue_size": bytearray(b"mut")},
            {"NEUROENGINE.queue_size": _MutableInt(64, {"mut": True})},
            {"STIMULATION.renderer": _MutableStr("moderngl", MappingProxyType({"k": "v"}))},
            {"PLUGINS.bindings": [{"slot": "acquisition.source", "parameters": {1: "non-str-key"}}]},
            {"PLUGINS.bindings": [{"slot": "acquisition.source", "parameters": {_MutableStr("k", []): 1}}]},
            {"CUSTOM.obj": object()},
        ],
    )
    def test_rejects_malformed_containers_and_unsupported_mutable_leaves(
        self, malformed: dict[str, Any],
    ) -> None:
        with pytest.raises(TypeError):
            PreparedModuleConfig.from_snapshot(malformed)

    def test_nullable_wire_runtime_snapshot_typing_and_empty_merge_parity(self) -> None:
        nullable_revs: RuntimeSnapshot = {"CONFIG.module_revisions": None}
        nullable_digests: RuntimeSnapshot = {"PLUGINS.expected_content_sha256": None}
        revs_export = PreparedModuleConfig.from_snapshot(nullable_revs).to_runtime_snapshot()
        digests_export = PreparedModuleConfig.from_snapshot(nullable_digests).to_runtime_snapshot()
        assert revs_export["CONFIG.module_revisions"] is None
        assert digests_export["PLUGINS.expected_content_sha256"] is None

        # Empty module merge preserves absent PLUGINS.artifacts key (parity with merge_module_settings).
        merged_empty = PreparedModuleConfig().merge_modules({"PLUGINS.artifacts": {}}, ())
        assert merged_empty.artifacts is None
        assert "PLUGINS.artifacts" not in merged_empty.to_dict()

    def test_prepare_plugins_rejects_malformed_plugin_metadata_before_preparer(self) -> None:
        preparer = Mock()
        engine = NeuroEngineService(Mock(), plugin_preparer=preparer)
        bad_snapshots: list[Any] = [
            {"PLUGINS.bindings": None},
            {"PLUGINS.bindings": ()},
            {"PLUGINS.bindings": "bad"},
            {"PLUGINS.artifacts": None},
            {"PLUGINS.artifacts": ["bad"]},
            {"PLUGINS.artifacts": {"processing.decoder": []}},
            {"PLUGINS.expected_content_sha256": "bad"},
        ]
        for bad in bad_snapshots:
            with pytest.raises(TypeError):
                engine.prepare_plugins(bad, ("acquisition",))
        preparer.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("updated_revisions", [{"acquisition": _SHA_A}, {"acquisition": _SHA_A, "processing": None}])
    async def test_signal_setup_cached_prepare_rejects_missing_or_none_processing_revision(
        self, updated_revisions: dict[str, str | None],
    ) -> None:
        from omnibci.application.events import StreamDrainReceipt
        from omnibci.application.runtime_admission import RuntimeAdmission
        from omnibci.application.source_metadata import source_descriptor
        from omnibci.domain.channel_mapping import ChannelBinding, ProcessingInput
        from omnibci.domain.ports.acquisition import SourceObservation

        admission = RuntimeAdmission()
        binding_src: dict[str, Any] = {
            "slot": "acquisition.source",
            "kind": "acquisition",
            "selection": {"package_id": "test.source", "contribution_id": "default", "version": "1"},
            "parameters": {"sample_rate": 250, "channel_count": 2},
        }
        binding_dec: dict[str, Any] = {
            "slot": "processing.decoder",
            "kind": "decoder",
            "selection": {"package_id": "test.decoder", "contribution_id": "default", "version": "1"},
            "parameters": {},
            "processing_input": ProcessingInput(outputs=(ChannelBinding("C3", source_channel_id="ch-0"),)).to_dict(),
        }
        initial_config = PreparedModuleConfig.from_snapshot({
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": _SHA_B,
            "CONFIG.module_revisions": {"acquisition": _SHA_A, "processing": _SHA_B},
            "PLUGINS.bindings": [binding_src, binding_dec],
        })
        descriptor = source_descriptor(
            SourceObservation(
                native_text="src",
                signal_info=SignalInfo(
                    sample_rate=250,
                    channels=(ChannelDescriptor("C3", index=0, channel_id="ch-0"),),
                ),
                native_event="events",
                provenance="device-reported",
            ),
            source_id="test.source/default@1",
            connection_id="conn-1",
        )
        seen_events: list[EventType] = []

        async def handle_cmd(event_type: EventType, payload: Any = None, **kwargs: Any) -> CommandResult:
            seen_events.append(event_type)
            if event_type is EventType.PrepareSignalProcessing:
                return CommandResult("prep", event_type.name, True, data=deepcopy(payload["receipt"]))
            if event_type is EventType.AttachProcessingInput:
                return CommandResult("attach", event_type.name, True, data={**deepcopy(payload), "attached": True, "last_sequence": 0})
            if event_type is EventType.DetachProcessingInput:
                return CommandResult(
                    "detach",
                    event_type.name,
                    True,
                    data=StreamDrainReceipt(
                        "gen-1", _SHA_A, 0, 0, False,
                        engine_revision=_SHA_B, processing_revision=_SHA_B,
                    ).to_dict(),
                )
            raise AssertionError(f"Unexpected command {event_type}")

        engine = MagicMock()
        engine.admission = admission
        engine.is_engine_ready = True
        engine.is_module_running.return_value = True
        engine.applied_config = initial_config
        engine.applied_snapshot = initial_config.to_runtime_snapshot()

        import asyncio
        acq_lock = asyncio.Lock()

        async def run_serialized(operation):
            async with acq_lock:
                return await operation()

        acquisition = MagicMock()
        acquisition.run_serialized = AsyncMock(side_effect=run_serialized)
        acquisition.handle_get_status.return_value = MagicMock(connected=True, streaming=False, connection_id="conn-1")
        acquisition.get_descriptor = AsyncMock(return_value=descriptor)
        acquisition.cached_descriptor_for.return_value = descriptor

        profiles = MagicMock()
        profiles.get_plugin_configuration.return_value = MagicMock(channel_requirements=None)
        commands = MagicMock()
        commands.request = AsyncMock(side_effect=handle_cmd)

        service = SignalSetupService(profiles, engine, acquisition, commands)
        first = await service.prepare()
        assert first is not None and first["processing_revision"] == _SHA_B

        # Dropping processing revision (missing or None) must fail and detach instead of returning stale cache.
        degraded = initial_config.with_identity(module_revisions=updated_revisions)
        engine.applied_config = degraded
        engine.applied_snapshot = degraded.to_runtime_snapshot()
        with pytest.raises(ValueError, match="processing_revision"):
            await service.prepare()
        assert EventType.DetachProcessingInput in seen_events

    def test_binding_for_with_identity_for_module_and_merge_modules(self) -> None:
        config = PreparedModuleConfig.from_snapshot(self._sample_snapshot())
        assert config.is_auto_spawn("stimulation") is False
        assert config.is_auto_spawn("actuation") is True

        binding = config.binding_for("acquisition.source")
        assert binding is not None
        assert type(binding) is dict
        binding["parameters"]["nested"]["gain"] = 0.0
        refetched = config.binding_for("acquisition.source")
        assert refetched is not None
        assert refetched["parameters"]["nested"]["gain"] == 2.5

        updated = config.with_identity(generation="gen-2", operation_id="op-2")
        assert updated.generation == "gen-2"
        assert updated.operation_id == "op-2"
        assert updated.to_dict()["CONFIG.generation"] == "gen-2"
        assert config.generation == "gen-1"

        stim_only = config.for_module("stimulation")
        assert stim_only.module_revisions == {"stimulation": _SHA_A}
        assert stim_only.binding_for("stimulation.paradigm") is not None
        assert stim_only.binding_for("acquisition.source") is None
        assert stim_only.expected_content_sha256 == {"stimulation.paradigm": _SHA_A}

        replacement = PreparedModuleConfig.from_snapshot({
            "CONFIG.module_revisions": {"stimulation": _SHA_B},
            "STIMULATION.renderer": "pyopengl",
            "STIMULATION.auto_spawn": True,
            "PLUGINS.bindings": [
                {
                    "slot": "stimulation.paradigm",
                    "kind": "paradigm",
                    "selection": {"package_id": "acme.stim", "contribution_id": "v2", "version": "2.0.0"},
                    "parameters": {},
                },
            ],
        })
        merged = config.merge_modules(replacement, ("stimulation",))
        assert merged.module_revision("stimulation") == _SHA_B
        assert merged.module_revision("acquisition") == _SHA_A
        assert merged.settings["STIMULATION.renderer"] == "pyopengl"
        merged_stim = merged.binding_for("stimulation.paradigm")
        assert merged_stim is not None
        assert merged_stim["selection"]["version"] == "2.0.0"
        assert merged.binding_for("acquisition.source") is not None
        # Characterization (D7 Bug 11): merge_modules preserves existing expected_content_sha256
        # parity with merge_module_settings() until digest-replacement is addressed separately.
        assert merged.expected_content_sha256 == {"stimulation.paradigm": _SHA_A}

    def test_engine_prepare_and_select_module_config_retain_typed_models(self) -> None:
        preparer = Mock(side_effect=lambda snap, modules: {**snap, "PLUGINS.artifacts": {"acquisition.source": {"ok": True}}})
        engine = NeuroEngineService(Mock(), plugin_preparer=preparer)
        raw: RuntimeSnapshot = {
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": _SHA_B,
            "CONFIG.module_revisions": {"acquisition": _SHA_A},
            "PLUGINS.bindings": [],
        }
        prepared = engine.prepare_module_config(PreparedModuleConfig.from_snapshot(raw), ("acquisition",))
        assert isinstance(prepared, PreparedModuleConfig)
        assert prepared.artifacts == {"acquisition.source": {"ok": True}}
        assert type(preparer.call_args.args[0]) is dict

    @pytest.mark.asyncio
    async def test_services_serialize_plain_dict_at_process_and_peer_boundaries(self) -> None:
        seen_engine_snapshots: list[Any] = []

        def fake_engine_factory(snapshot: dict[str, Any]) -> MagicMock:
            seen_engine_snapshots.append(snapshot)
            engine = MagicMock()
            engine.is_running = False
            engine.shutdown_complete = True
            engine.start_module = AsyncMock()
            engine.stop_module = AsyncMock()
            engine.is_module_running = Mock(return_value=False)
            return engine

        raw_snapshot: RuntimeSnapshot = {
            "CONFIG.generation": "gen-1",
            "CONFIG.engine_revision": _SHA_B,
            "CONFIG.module_revisions": {"acquisition": _SHA_A, "stimulation": _SHA_A},
            "STIMULATION.auto_spawn": False,
            "PLUGINS.bindings": [],
        }
        engine_service = NeuroEngineService(
            engine_factory=fake_engine_factory,
            snapshot_provider=lambda: deepcopy(raw_snapshot),
        )
        await engine_service.startup()
        fake_thread = MagicMock()
        fake_thread.is_alive.return_value = True
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("omnibci.application.services.engine_service.Thread", lambda **kwargs: fake_thread)
            await engine_service.handle_start_engine(StartEngineCommand())

        assert isinstance(engine_service.applied_config, PreparedModuleConfig)
        assert isinstance(engine_service.runtime_identity, RuntimeIdentity)
        assert len(seen_engine_snapshots) == 1
        assert type(seen_engine_snapshots[0]) is dict
        assert type(seen_engine_snapshots[0]["CONFIG.module_revisions"]) is dict
        assert type(seen_engine_snapshots[0]["PLUGINS.bindings"]) is list
        assert pickle.loads(pickle.dumps(seen_engine_snapshots[0])) == seen_engine_snapshots[0]

        peer_snapshots: list[Any] = []
        host = MagicMock()
        host.is_peer_connected.return_value = True
        host.is_peer_ready.return_value = True
        host.ensure_peer_ready = AsyncMock(side_effect=lambda role, snap: peer_snapshots.append(snap))
        stim = StimulationAppService(host, admission=engine_service.admission)
        await stim.prepare_external(raw_snapshot)
        assert isinstance(stim.applied_config, PreparedModuleConfig)
        assert isinstance(stim.runtime_identity, RuntimeIdentity)
        assert len(peer_snapshots) == 1
        assert type(peer_snapshots[0]) is dict
        assert type(peer_snapshots[0]["PLUGINS.bindings"]) is list
        assert pickle.loads(pickle.dumps(peer_snapshots[0])) == peer_snapshots[0]


class TestInternalCommandReceipts:
    def _prep_receipt(self) -> SignalPreparationReceipt:
        return SignalPreparationReceipt(
            generation="gen-1",
            acquisition_revision=_SHA_A,
            processing_revision=_SHA_B,
            engine_revision=_SHA_B,
            connection_id="conn-1",
            source_fingerprint=_SHA_A,
            plan_fingerprint=_SHA_B,
            input_id="input-1",
        )

    def test_processing_attachment_and_reset_and_configuration_receipts(self) -> None:
        prep = self._prep_receipt()
        raw_attach: dict[str, Any] = {**prep.to_dict(), "attached": True, "last_sequence": 12}
        attachment = ProcessingAttachmentReceipt.from_value(raw_attach)
        assert attachment.to_dict() == raw_attach
        assert attachment.matches_preparation(prep)
        assert ProcessingAttachmentReceipt.from_value(attachment) is attachment
        with pytest.raises(FrozenInstanceError):
            setattr(attachment, "attached", False)
        with pytest.raises(ValueError):
            ProcessingAttachmentReceipt.from_value(MappingProxyType(raw_attach))
        with pytest.raises(ValueError):
            ProcessingAttachmentReceipt.from_value({**raw_attach, "attached": False})
        with pytest.raises(ValueError):
            ProcessingAttachmentReceipt.from_value({**raw_attach, "last_sequence": True})
        with pytest.raises(ValueError):
            ProcessingAttachmentReceipt.from_value({**raw_attach, "extra": 1})

        raw_reset: dict[str, Any] = {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "processing_revision": _SHA_A,
            "attached": False,
        }
        reset = ProcessingResetReceipt.from_value(raw_reset)
        assert reset.to_dict() == raw_reset
        with pytest.raises(ValueError):
            ProcessingResetReceipt.from_value(MappingProxyType(raw_reset))
        with pytest.raises(ValueError):
            ProcessingResetReceipt.from_value({**raw_reset, "attached": True})

        raw_config: dict[str, Any] = {
            "status": "applied",
            "command_id": "cmd-1",
            "applied_revision": _SHA_B,
            "generation": "gen-1",
            "engine_revision": _SHA_B,
        }
        config_receipt = ProcessingConfigurationReceipt.from_value(raw_config)
        assert config_receipt.to_dict() == raw_config
        with pytest.raises(ValueError):
            ProcessingConfigurationReceipt.from_value(MappingProxyType(raw_config))
        with pytest.raises(ValueError):
            ProcessingConfigurationReceipt.from_value({**raw_config, "status": "unknown"})

    def test_source_checkpoint_deep_immutability_pickle_and_strict_revalidation(self) -> None:
        raw_checkpoint: dict[str, Any] = {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "acquisition_revision": _SHA_A,
            "resume_mode": "checkpoint",
            "checkpoint": {
                "resource_id": "file:/tmp/sample.cnt",
                "resource_revision": "rev-1",
                "state": {"cursor": 100, "nested": {"chunk": 4}},
            },
        }
        receipt = SourceCheckpointReceipt.from_value(raw_checkpoint)
        cp = receipt.checkpoint
        assert isinstance(cp, SourceCheckpoint)
        assert receipt.to_dict() == raw_checkpoint

        # Deepcopy and pickle preserve exact equality and deep immutability.
        assert copy(receipt) is receipt
        assert deepcopy(receipt) is receipt
        assert pickle.loads(pickle.dumps(receipt)) == receipt

        # Direct mutation through exposed SourceCheckpoint.state does not affect receipt.
        nested_state = cp.state["nested"]
        assert isinstance(nested_state, dict)
        nested_state["chunk"] = 999
        cp_again = receipt.checkpoint
        assert cp_again is not None
        assert cp_again.state == {"cursor": 100, "nested": {"chunk": 4}}
        assert receipt.to_dict()["checkpoint"]["state"]["nested"]["chunk"] == 4

        # Input and output state dicts are isolated from the frozen receipt.
        raw_checkpoint["checkpoint"]["state"]["nested"]["chunk"] = 777
        exported = receipt.to_dict()
        assert exported["checkpoint"]["state"]["nested"]["chunk"] == 4
        exported["checkpoint"]["state"]["nested"]["chunk"] = -1
        assert receipt.to_dict()["checkpoint"]["state"]["nested"]["chunk"] == 4

        # Mutated oversized or non-finite SourceCheckpoint cannot bypass validation.
        oversized = SourceCheckpoint(resource_id="r", resource_revision="v", state={"k": "ok"})
        assert isinstance(oversized.state, dict)
        oversized.state["blob"] = "x" * 70000
        with pytest.raises(ValueError, match="65536"):
            SourceCheckpointReceipt("gen-1", _SHA_B, _SHA_A, "checkpoint", oversized)

        non_finite = SourceCheckpoint(resource_id="r", resource_revision="v", state={"k": 1.0})
        assert isinstance(non_finite.state, dict)
        non_finite.state["k"] = float("nan")
        with pytest.raises(ValueError):
            SourceCheckpointReceipt("gen-1", _SHA_B, _SHA_A, "checkpoint", non_finite)

        # Wire dict containing a SourceCheckpoint object or MappingProxyType is rejected.
        valid_cp = SourceCheckpoint(resource_id="r", resource_revision="v", state={"k": 1})
        with pytest.raises(ValueError):
            SourceCheckpointReceipt.from_value({**raw_checkpoint, "checkpoint": valid_cp})
        with pytest.raises(ValueError):
            SourceCheckpointReceipt.from_value(MappingProxyType(raw_checkpoint))

        live_raw: dict[str, Any] = {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "acquisition_revision": _SHA_A,
            "resume_mode": "live-current",
            "checkpoint": None,
        }
        assert SourceCheckpointReceipt.from_value(live_raw).to_dict() == live_raw

        with pytest.raises(ValueError):
            SourceCheckpointReceipt.from_value({**live_raw, "resume_mode": "checkpoint"})
        with pytest.raises(ValueError):
            SourceCheckpointReceipt.from_value({**raw_checkpoint, "resume_mode": "live-current"})

        raw_restore: dict[str, Any] = {
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "acquisition_revision": _SHA_A,
            "restored": True,
        }
        assert SourceRestoreReceipt.from_value(raw_restore).to_dict() == raw_restore
        with pytest.raises(ValueError):
            SourceRestoreReceipt.from_value(MappingProxyType(raw_restore))
        with pytest.raises(ValueError):
            SourceRestoreReceipt.from_value({**raw_restore, "restored": False})

    def test_output_control_receipts_validation(self) -> None:
        raw_pause: dict[str, Any] = {
            "generation": "gen-1",
            "module_revision": _SHA_A,
            "engine_revision": None,
            "paused": True,
            "renderer_stopped": True,
            "cancelled_trials": 2,
        }
        assert StimulationPauseReceipt.from_value(raw_pause).to_dict() == raw_pause
        assert StimulationPauseReceipt.from_value({**raw_pause, "engine_revision": _SHA_B}).engine_revision == _SHA_B
        with pytest.raises(ValueError):
            StimulationPauseReceipt.from_value(MappingProxyType(raw_pause))
        with pytest.raises(ValueError):
            StimulationPauseReceipt.from_value({**raw_pause, "engine_revision": "not-a-sha"})
        with pytest.raises(ValueError):
            StimulationPauseReceipt.from_value({**raw_pause, "cancelled_trials": True})

        raw_settle: dict[str, Any] = {
            "generation": "gen-1",
            "module_revision": _SHA_A,
            "engine_revision": None,
            "paused": True,
            "execution_complete": True,
            "outputs_settled": True,
            "pending_cancelled": 3,
        }
        assert ActuationSettleReceipt.from_value(raw_settle).to_dict() == raw_settle
        with pytest.raises(ValueError):
            ActuationSettleReceipt.from_value(MappingProxyType(raw_settle))
        with pytest.raises(ValueError):
            ActuationSettleReceipt.from_value({**raw_settle, "outputs_settled": False})

        raw_resume: dict[str, Any] = {
            "generation": "gen-1",
            "module_revision": _SHA_A,
            "engine_revision": None,
            "resumed": True,
            "paused": False,
        }
        assert ActuationResumeReceipt.from_value(raw_resume).to_dict() == raw_resume
        with pytest.raises(ValueError):
            ActuationResumeReceipt.from_value(MappingProxyType(raw_resume))
        with pytest.raises(ValueError):
            ActuationResumeReceipt.from_value({**raw_resume, "paused": True})

    @pytest.mark.asyncio
    async def test_command_result_broker_enforces_typed_receipts(self) -> None:
        prep = self._prep_receipt()
        valid_cases: list[tuple[EventType, Any, dict[str, Any]]] = [
            (
                EventType.AttachProcessingInput,
                prep.to_dict(),
                {**prep.to_dict(), "attached": True, "last_sequence": 0},
            ),
            (
                EventType.ResetProcessingInput,
                {"generation": "gen-1", "engine_revision": _SHA_B, "expected_revision": _SHA_A},
                {"generation": "gen-1", "engine_revision": _SHA_B, "processing_revision": _SHA_A, "attached": False},
            ),
            (
                EventType.CancelProcessingConfiguration,
                {"command_id": "cmd-0", "generation": "gen-1", "engine_revision": _SHA_B},
                {
                    "status": "cancelled",
                    "command_id": "cmd-0",
                    "applied_revision": _SHA_A,
                    "generation": "gen-1",
                    "engine_revision": _SHA_B,
                },
            ),
            (
                EventType.GetSourceCheckpoint,
                {"generation": "gen-1", "engine_revision": _SHA_B, "expected_revision": _SHA_A},
                {
                    "generation": "gen-1",
                    "engine_revision": _SHA_B,
                    "acquisition_revision": _SHA_A,
                    "resume_mode": "restart-only",
                    "checkpoint": None,
                },
            ),
            (
                EventType.RestoreSourceCheckpoint,
                {
                    "generation": "gen-1",
                    "engine_revision": _SHA_B,
                    "expected_revision": _SHA_A,
                    "checkpoint": {"resource_id": "r1", "resource_revision": "v1", "state": {"pos": 1}},
                },
                {
                    "generation": "gen-1",
                    "engine_revision": _SHA_B,
                    "acquisition_revision": _SHA_A,
                    "restored": True,
                },
            ),
            (
                EventType.PauseStimulation,
                None,
                {
                    "generation": "gen-1",
                    "module_revision": _SHA_A,
                    "engine_revision": None,
                    "paused": True,
                    "renderer_stopped": True,
                    "cancelled_trials": 0,
                },
            ),
            (
                EventType.SettleActuation,
                None,
                {
                    "generation": "gen-1",
                    "module_revision": _SHA_A,
                    "engine_revision": None,
                    "paused": True,
                    "execution_complete": True,
                    "outputs_settled": True,
                    "pending_cancelled": 0,
                },
            ),
            (
                EventType.ResumeActuation,
                None,
                {
                    "generation": "gen-1",
                    "module_revision": _SHA_A,
                    "engine_revision": None,
                    "resumed": True,
                    "paused": False,
                },
            ),
        ]

        for event_type, payload, reply in valid_cases:
            parser = command_contract(event_type).parse_result
            assert parser is not None
            assert parser(reply) == reply
            # Non-dict mappings are rejected at the command-contract wire boundary.
            with pytest.raises(ValueError):
                parser(MappingProxyType(reply))
            engine = _DispatcherDouble(reply)
            broker = CommandResultBroker(engine, timeout_s=1.0)
            engine.broker = broker
            result = await broker.request(event_type, payload)
            assert result.data == reply

        # Mutated oversized checkpoint submitted through broker is rejected.
        oversized = SourceCheckpoint(resource_id="r", resource_revision="v", state={"k": "ok"})
        assert isinstance(oversized.state, dict)
        oversized.state["blob"] = "x" * 70000
        bad_cp_engine = _DispatcherDouble({
            "generation": "gen-1",
            "engine_revision": _SHA_B,
            "acquisition_revision": _SHA_A,
            "resume_mode": "checkpoint",
            "checkpoint": oversized,
        })
        bad_cp_broker = CommandResultBroker(bad_cp_engine, timeout_s=1.0)
        bad_cp_engine.broker = bad_cp_broker
        with pytest.raises(CommandExecutionError) as cp_exc:
            await bad_cp_broker.request(
                EventType.GetSourceCheckpoint,
                {"generation": "gen-1", "engine_revision": _SHA_B, "expected_revision": _SHA_A},
            )
        assert cp_exc.value.result.error_code == "INVALID_COMMAND_RESULT"

        # Invalid receipt is rejected by CommandResultBroker as INVALID_COMMAND_RESULT.
        bad_engine = _DispatcherDouble({"generation": "gen-1", "paused": False})
        bad_broker = CommandResultBroker(bad_engine, timeout_s=1.0)
        bad_engine.broker = bad_broker
        with pytest.raises(CommandExecutionError) as exc_info:
            await bad_broker.request(EventType.PauseStimulation)
        assert exc_info.value.result.error_code == "INVALID_COMMAND_RESULT"
