"""Own pause/rebuild/restore as one admitted operation with explicit recovery."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import asdict
import logging
from threading import RLock
from typing import Any, TypeVar

from omnibci.application.commands.acquisition_commands import ConnectDataProviderCommand, StartStreamCommand
from omnibci.application.commands.stimulation_commands import StartStimulationCommand
from omnibci.application.configuration.definitions import (
    OUTPUT_MODULES,
    PreparedModuleConfig,
    RuntimeIdentity,
    RuntimeSnapshot,
)
from omnibci.application.events import StreamDrainReceipt
from omnibci.application.configuration.models import ActivationSet
from omnibci.application.configuration.ports import ConfigurationRepository
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.queries.acquisition_queries import AcquisitionStatusResult
from omnibci.application.services.acquisition_service import (
    AcquisitionObservation,
    observe_acquisition_status,
)
from omnibci.application.source_checkpoint import checkpoint_for_restore, checkpoint_from_receipt
from omnibci.application.services.command_result_service import (
    CommandRejectedError,
    CommandTimeoutError,
)
from omnibci.application.services.runtime_apply_strategies import (
    ApplyRollbackPolicy,
    RestoreState,
    apply_output_module,
    apply_processing_pipeline,
    apply_select_or_no_change,
    rebuild_acquisition_module,
    rebuild_engine_foundation,
    rebuild_processing_module,
)
from omnibci.application.services.runtime_configuration_service import (
    operation_scopes, plan_matches, read_configuration, validate_external_peers,
)
from omnibci.shared.events import EventType

logger = logging.getLogger(__name__)
_T = TypeVar("_T")


class RuntimeApplyFailure(RuntimeError):
    def __init__(self, message, *, recovery_required=False, rolled_back=False):
        super().__init__(message)
        self.recovery_required = recovery_required
        self.rolled_back = rolled_back


class RuntimeApplyCoordinator:
    """Single transaction owner for configuration admission, persistence, rollback, and recovery."""

    def __init__(self, engine, profiles, acquisition, stimulation, commands, *,
                 repository: ConfigurationRepository, actuation=None,
                 signal_preparer=None, signal_detacher=None,
                 signal_try_preparer=None):
        self.engine = engine
        self.profiles = profiles
        self.repository = repository
        self.acquisition = acquisition
        self.stimulation = stimulation
        self.actuation = actuation
        self.commands = commands
        self.signal_preparer = signal_preparer
        self.signal_detacher = signal_detacher
        self.signal_try_preparer = signal_try_preparer
        change_guard = getattr(profiles, "change_guard", None)
        if callable(change_guard) and change_guard is not nullcontext:
            self._persist_guard = change_guard
        else:
            fallback_lock = RLock()
            self._persist_guard = lambda: fallback_lock

    def acquisition_status(self) -> AcquisitionObservation | AcquisitionStatusResult:
        """Query current acquisition connection and streaming state."""
        return observe_acquisition_status(self.acquisition)

    def active_kinds(self, activation_set):
        if activation_set.modules.get("stimulation") and activation_set.engine is None:
            return {"paradigm", "trigger"} if (self.stimulation.is_active and
                activation_set.settings().get("STIMULATION.auto_spawn", True)) else set()
        if activation_set.modules.get("actuation") and activation_set.engine is None:
            return {"effector"} if (self.actuation is not None and self.actuation.is_active
                and activation_set.settings().get("ACTUATION.auto_spawn", True)) else set()
        kinds = set()
        if self.engine.is_module_running("acquisition"):
            kinds.add("acquisition")
        if self.engine.is_module_running("processing"):
            kinds.update(("decoder", "epoch_detector", "filter"))
        return kinds

    def applied_config(self) -> PreparedModuleConfig | None:
        config = getattr(self.engine, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config
        snapshot = self.engine.applied_snapshot
        return PreparedModuleConfig.from_snapshot(snapshot) if snapshot is not None else None

    def output_config(self, owner) -> PreparedModuleConfig | None:
        config = getattr(owner, "applied_config", None)
        if isinstance(config, PreparedModuleConfig):
            return config
        snapshot = owner.applied_snapshot
        return PreparedModuleConfig.from_snapshot(snapshot) if snapshot is not None else None

    def materialize(self, activation: ActivationSet) -> PreparedModuleConfig:
        return PreparedModuleConfig.from_snapshot(self.profiles.materialize(activation))

    def prepare_config(
        self,
        config: PreparedModuleConfig,
        modules: tuple[str, ...],
    ) -> PreparedModuleConfig:
        prepare = getattr(self.engine, "prepare_module_config", None)
        if callable(prepare):
            return prepare(config, modules)
        return PreparedModuleConfig.from_snapshot(
            self.engine.prepare_plugins(config.to_runtime_snapshot(), modules)
        )

    async def execute_current_action(self, stored, action):
        """Finish the user action while its configuration reservation is held."""
        module = stored.plan.module
        if module in OUTPUT_MODULES:
            config = self.materialize(ActivationSet(stored.candidates, None))
            if module == "actuation":
                return await self.actuation.start(config)
            return await self.stimulation.handle_start_stimulation(
                StartStimulationCommand(), settings_snapshot=config,
            )
        engine_settings = await asyncio.to_thread(self.repository.get_engine)
        if not self.engine.is_engine_ready:
            foundation = self.materialize(ActivationSet({}, engine_settings))
            async with self.engine.runtime_transition("engine"):
                await self.engine.start_for_configuration(foundation)
        selected = PreparedModuleConfig.from_snapshot(
            self.profiles.materialize(ActivationSet(stored.candidates, engine_settings), self.engine.generation)
        )
        config = (self.applied_config() or PreparedModuleConfig()).merge_modules(selected, (module,))
        config = await asyncio.to_thread(self.prepare_config, config, (module,))
        if not self.engine.is_module_running(module):
            await self.engine.start_module_for_configuration(module, config)
        self.engine.acknowledge_configuration(config, modules=(module,))
        if action == "connect":
            await self.acquisition.handle_connect(ConnectDataProviderCommand(), prepare_processing=False)
            return "connected"
        return "started"

    async def prepare_processing(self):
        """Optional input attachment has its own scope after source ownership settles."""
        if self.signal_try_preparer is not None:
            try:
                return await self.signal_try_preparer()
            except Exception as exc:
                logger.warning("Processing input remains unavailable: %s", exc)
                return None
        prepare = getattr(self.acquisition, "prepare_processing", None)
        if callable(prepare):
            return await prepare()
        return None

    def _can_roll_back(self, policy: ApplyRollbackPolicy, exc: BaseException) -> bool:
        if not policy.rollback_permitted or policy.committed_irreversible:
            return False
        if policy.respect_recovery_required and getattr(exc, "recovery_required", False):
            return False
        if policy.check_engine_restart_blocked and self.engine.restart_blocked:
            return False
        if policy.recovery_scope is not None and self.engine.admission.requires_recovery(policy.recovery_scope):
            return False
        return True

    async def require_confirmed_boundary(
        self,
        step: Callable[[], Awaitable[_T]],
        message: Callable[[Exception], str],
    ) -> _T:
        """Fail into explicit recovery whenever a boundary confirmation fails."""
        try:
            return await step()
        except Exception as exc:
            raise RuntimeApplyFailure(message(exc), recovery_required=True) from exc

    def require_confirmed_boundary_sync(
        self,
        step: Callable[[], _T],
        message: Callable[[Exception], str],
    ) -> _T:
        """Synchronous boundary confirmation wrapper owned by the transaction coordinator."""
        try:
            return step()
        except Exception as exc:
            raise RuntimeApplyFailure(message(exc), recovery_required=True) from exc

    async def run_transaction(
        self,
        policy: ApplyRollbackPolicy,
        apply_step: Callable[[], Awaitable[dict[str, Any]]],
        *,
        rollback_before_repo: Callable[[], Awaitable[None]] | None = None,
        rollback_after_repo: Callable[[], Awaitable[None]] | None = None,
        check_selected_on_rollback: bool = True,
        rollback_stage: str | None = None,
        catch_base_exception: bool = False,
        recovery_message: Callable[[BaseException], str],
        rollback_failed_message: Callable[[BaseException, BaseException], str],
        rolled_back_message: Callable[[BaseException], str],
    ) -> dict[str, Any]:
        """Enforce rollback admission, repository restoration, and recovery classification."""
        caught: tuple[type[BaseException], ...] = (BaseException,) if catch_base_exception else (Exception,)
        try:
            return await apply_step()
        except caught as exc:
            if not self._can_roll_back(policy, exc):
                raise RuntimeApplyFailure(recovery_message(exc), recovery_required=True) from exc
            if rollback_stage is not None:
                policy.progress(rollback_stage)
            try:
                if rollback_before_repo is not None:
                    await rollback_before_repo()

                def _rollback_repo() -> None:
                    with self._persist_guard():
                        self.rollback_saved(policy.stored, policy.previous, policy.written)
                        if check_selected_on_rollback:
                            self.check_selected(policy.previous, policy.stored.plan.expected_revisions)

                await asyncio.to_thread(_rollback_repo)
                if rollback_after_repo is not None:
                    await rollback_after_repo()
            except caught as recovery:
                raise RuntimeApplyFailure(
                    rollback_failed_message(exc, recovery),
                    recovery_required=True,
                ) from recovery
            raise RuntimeApplyFailure(rolled_back_message(exc), rolled_back=True) from exc

    async def execute(self, stored, progress, *, operation_id):
        plan = stored.plan
        async with self.engine.runtime_transition(operation_scopes(stored)):
            previous = await asyncio.to_thread(read_configuration, self.repository, plan.expected_revisions)
            revisions = previous.revisions()
            if (any(revisions[k] != v for k, v in plan.expected_revisions.items())
                    or not plan_matches(plan, self.engine, self.stimulation, self.actuation)):
                raise ProfileRevisionConflict("Runtime changed before configuration application")
            if plan.module not in OUTPUT_MODULES and not plan.running and self.engine.foundation_requires_cleanup:
                raise ProfileRevisionConflict("The previous engine still owns resources; stop it before selecting configuration")
            combined = stored.activation_set(previous)
            validate_external_peers(combined, stored.candidates, plan.strategy, self.stimulation, self.actuation)
            if (plan.running and plan.module in ("acquisition", "processing") and plan.strategy != "no_change"
                    and self.engine.is_module_running(plan.module) == (plan.strategy == "select_on_start")):
                raise ProfileRevisionConflict("Module state changed before configuration application")
            candidates = tuple(
                candidate
                for candidate in (combined.modules if plan.module == "engine" else stored.candidates).values()
                if candidate is not None
            )
            if candidates:
                active_kinds = self.active_kinds(combined)

                def _validate_candidates() -> None:
                    for candidate in candidates:
                        self.profiles.validate_module(candidate, active_kinds=active_kinds)

                await asyncio.to_thread(_validate_candidates)
            if plan.strategy in ("select_on_start", "no_change"):
                result = await apply_select_or_no_change(self, stored, previous, progress)
            elif plan.strategy == "trial_boundary" or plan.module == "processing" and plan.strategy == "module":
                result = await apply_processing_pipeline(self, stored, previous, progress)
            elif plan.module in OUTPUT_MODULES:
                result = await apply_output_module(self, stored, previous, progress)
            elif plan.module == "processing":
                result = await rebuild_processing_module(self, stored, previous, progress)
            elif plan.module == "acquisition":
                result = await rebuild_acquisition_module(self, stored, previous, progress)
            else:
                result = await rebuild_engine_foundation(self, stored, previous, progress)
            if plan.strategy != "no_change":
                result.update(applied=True, history_saved=True)
                try:
                    def _record_history() -> None:
                        for candidate in stored.candidates.values():
                            self.repository.record_module_history(
                                candidate, operation_id, restored_from=stored.restored_from)

                    await asyncio.to_thread(_record_history)
                except Exception as exc:
                    result.update(history_saved=False,
                                  warning=f"Configuration applied, but its history could not be saved: {exc}")
            return result

    def persist(self, stored, previous):
        with self._persist_guard():
            written = []
            repository = self.repository
            self.check_selected(previous, stored.plan.expected_revisions)
            try:
                if stored.engine is not None:
                    repository.save_engine(stored.engine, expected_revision=previous.revisions()["engine"])
                    written.append("engine")
                for module in ("acquisition", "stimulation", "processing", "actuation"):
                    if module in stored.candidates:
                        repository.save_module(stored.candidates[module], expected_revision=previous.revisions()[module])
                        written.append(module)
            except Exception as exc:
                try:
                    self.rollback_saved(stored, previous, written)
                except Exception as recovery:
                    raise RuntimeApplyFailure(f"Saving failed: {exc}; restoration failed: {recovery}",
                                              recovery_required=True) from recovery
                raise
            return written

    def rollback_saved(self, stored, previous, written):
        repository = self.repository
        for module in reversed(written):
            target_revision = stored.plan.target_revisions[module]
            if module == "engine":
                if previous.engine is None:
                    repository.remove_engine(expected_revision=target_revision)
                else:
                    repository.save_engine(previous.engine, expected_revision=target_revision)
            elif previous.modules[module] is None:
                repository.remove_module(module, expected_revision=target_revision)
            else:
                repository.save_module(previous.modules[module], expected_revision=target_revision)

    def check_selected(self, previous, keys):
        revisions = read_configuration(self.repository, keys).revisions()
        if any(revisions[key] != previous.revisions()[key] for key in keys):
            raise ProfileRevisionConflict("Selected module configuration was changed by another writer")

    def runtime_target(self, stored) -> PreparedModuleConfig:
        before = self.applied_config() or PreparedModuleConfig()
        selected = PreparedModuleConfig.from_snapshot(
            self.profiles.materialize(ActivationSet(stored.candidates, stored.engine), self.engine.generation)
        )
        return before.merge_modules(selected, stored.candidates)

    async def stage_pipeline(
        self,
        snapshot: PreparedModuleConfig | RuntimeSnapshot,
        expected_revision: str | None,
        *,
        boundary: str = "trial",
    ):
        return await self._stage_pipeline(snapshot, expected_revision, boundary=boundary)

    async def stage_pipeline_with_recovery(
        self,
        target: PreparedModuleConfig,
        expected_revision: str | None,
        *,
        boundary: str,
    ) -> None:
        try:
            await self.stage_pipeline(target, expected_revision, boundary=boundary)
        except Exception as exc:
            if boundary == "trial":
                if isinstance(exc, RuntimeApplyFailure):
                    raise
                raise RuntimeApplyFailure(
                    f"Processing update outcome is unknown: {exc}",
                    recovery_required=True,
                ) from exc
            if isinstance(exc, RuntimeApplyFailure) and not exc.recovery_required:
                try:
                    await self.prepare_pipeline()
                except Exception as recovery:
                    raise RuntimeApplyFailure(
                        f"Processing update rejected; input recovery failed: {recovery}",
                        recovery_required=True,
                    ) from recovery
                raise RuntimeApplyFailure(
                    str(exc),
                    rolled_back=True,
                ) from exc
            raise RuntimeApplyFailure(
                f"Processing update outcome is unknown: {exc}",
                recovery_required=True,
            ) from exc

    async def _stage_pipeline(self, snapshot: PreparedModuleConfig | RuntimeSnapshot, expected_revision, *, boundary="trial"):
        config = PreparedModuleConfig.from_snapshot(snapshot)
        identity = config.identity.wire_identity()
        try:
            data = await self._request(EventType.StageProcessingConfiguration, {
                "settings_snapshot": config.for_module("processing").to_dict(), "expected_revision": expected_revision,
                "boundary": boundary, **identity,
            })
        except (CommandTimeoutError, CommandRejectedError) as exc:
            if isinstance(exc, CommandRejectedError):
                if exc.result.error_code == "PROCESSING_CLEANUP_FAILED":
                    raise RuntimeApplyFailure(
                        f"Signal Processing cleanup failed: {exc}",
                        recovery_required=True,
                    ) from exc
                command_id = exc.result.command_id
            else:
                command_id = exc.command_id
            if not isinstance(command_id, str) or not command_id:
                raise RuntimeApplyFailure(
                    "Signal Processing update outcome could not be reconciled",
                    recovery_required=True,
                ) from exc
            try:
                data = await self._request(EventType.CancelProcessingConfiguration,
                                           {"command_id": command_id, **identity})
            except Exception as reconciliation:
                raise RuntimeApplyFailure("Signal Processing update outcome could not be reconciled",
                                          recovery_required=True) from reconciliation
            if not isinstance(data, dict) or data.get("command_id") != command_id:
                raise RuntimeApplyFailure("Signal Processing reconciliation command mismatch", recovery_required=True)
            if data.get("status") == "cancelled":
                if any(data.get(k) != v for k, v in identity.items()) or data.get("applied_revision") != expected_revision:
                    raise RuntimeApplyFailure("Signal Processing cancellation identity mismatch", recovery_required=True)
                message = (
                    "Trial boundary was not reached; previous pipeline retained"
                    if isinstance(exc, CommandTimeoutError)
                    else f"Signal Processing update rejected; previous pipeline retained: {exc}"
                )
                raise RuntimeApplyFailure(message) from exc
            if isinstance(exc, CommandRejectedError):
                raise RuntimeApplyFailure(
                    "Signal Processing rejection reconciliation did not confirm previous pipeline",
                    recovery_required=True,
                ) from exc
        self._pipeline_receipt(data, snapshot)
        return data

    @staticmethod
    def _pipeline_receipt(data, snapshot: PreparedModuleConfig | RuntimeSnapshot):
        if (not RuntimeIdentity.from_snapshot(snapshot).matches_receipt(data, module="processing", revision_key="applied_revision")
                or data.get("status") != "applied"):
            raise RuntimeApplyFailure("Signal Processing revision was not acknowledged", recovery_required=True)

    async def detach_pipeline(self, config: PreparedModuleConfig):
        if self.signal_detacher is not None:
            receipt = await self.signal_detacher()
            if receipt is None:
                return None
        else:
            if not self.engine.is_module_running("acquisition"):
                return None
            data = await self._request(EventType.DetachProcessingInput, self._identity(config))
            receipt = StreamDrainReceipt.from_value(data)
        if (receipt.generation != config.generation
                or receipt.engine_revision != config.engine_revision
                or receipt.acquisition_revision != config.module_revision("acquisition")
                or receipt.processing_revision not in (None, config.module_revision("processing"))):
            raise RuntimeError("Processing detach receipt belongs to a different configuration")
        return receipt

    async def prepare_pipeline(self):
        if self.signal_preparer is not None:
            await self.signal_preparer()

    async def _request(self, event_type, payload=None, **kwargs):
        result = await self.commands.request(event_type, payload, **kwargs)
        return result.data

    @staticmethod
    def _identity(config: PreparedModuleConfig):
        return config.identity.wire_identity("acquisition")

    def verify_receipt(self, data, config: PreparedModuleConfig | None, *flags, module=None):
        if config is None or not config.identity.matches_receipt(data, *flags, module=module):
            raise RuntimeError("Worker did not acknowledge the requested safe boundary")
        return data

    async def quiesce(self, before: PreparedModuleConfig, state: RestoreState, progress):
        receipt = None
        if self.engine.is_module_running("acquisition"):
            progress("draining")
            receipt = await self.acquisition.handle_stop_and_drain()
        if receipt is not None and (receipt.generation != before.generation
                or receipt.engine_revision != before.engine_revision
                or receipt.acquisition_revision != before.module_revision("acquisition")
                or self.engine.is_module_running("processing")
                and receipt.processing_revision != before.module_revision("processing")):
            raise RuntimeError("Drain receipt belongs to a different configuration")
        if state.connected:
            data = await self._request(EventType.GetSourceCheckpoint, self._identity(before))
            if not before.identity.matches_receipt(data, module="acquisition", revision_key="acquisition_revision"):
                raise RuntimeError("Source checkpoint belongs to a different configuration")
            state.checkpoint = checkpoint_from_receipt(data)
            if state.streaming and data["resume_mode"] == "restart-only":
                # A source must explicitly promise that a normal start does
                # not rewind. Otherwise retain the paused source and drivers.
                raise RuntimeApplyFailure(
                    "Automatic resume requires a checkpoint or declared live-source resume support. "
                    "The source remains paused; "
                    "stop the engine before applying this configuration.",
                    recovery_required=True,
                )
        return receipt

    async def restore_ready(self, config: PreparedModuleConfig, state: RestoreState, checkpoint,
                            *, require_live_resume=False):
        await self.engine.start_for_configuration(config)
        running = self.applied_config() or PreparedModuleConfig()
        if state.acquisition:
            await self.engine.start_module_for_configuration("acquisition", running)
        if state.processing:
            await self.engine.start_module_for_configuration("processing", running)
        resumed_checkpoint = await self.restore_source(running, state, checkpoint,
                                                       require_live_resume=require_live_resume)
        if state.streaming:
            await self.prepare_pipeline()
        return resumed_checkpoint

    async def restore_source(self, running: PreparedModuleConfig, state: RestoreState, checkpoint, *, require_live_resume=False):
        resumed_checkpoint = False
        if state.connected:
            await self.acquisition.handle_connect(ConnectDataProviderCommand(), prepare_processing=False)
            await self.prepare_processing()
            current_checkpoint = None
            if checkpoint is not None or require_live_resume:
                current = await self._request(EventType.GetSourceCheckpoint, self._identity(running))
                self.verify_receipt(current, running)
                if current.get("acquisition_revision") != running.module_revision("acquisition"):
                    raise RuntimeError("Source resume receipt belongs to a different configuration")
                current_checkpoint = checkpoint_from_receipt(current)
                if require_live_resume and current["resume_mode"] != "live-current":
                    raise RuntimeError("Replacement source did not confirm safe live resumption")
            if checkpoint is not None:
                selected = checkpoint_for_restore(checkpoint, current_checkpoint)
                if selected is not None:
                    data = await self._request(EventType.RestoreSourceCheckpoint,
                                               {**self._identity(running), "checkpoint": asdict(selected)})
                    self.verify_receipt(data, running, "restored")
                    resumed_checkpoint = True
        return resumed_checkpoint

    async def resume_stream(self, state: RestoreState):
        if state.streaming:
            await self.acquisition.handle_start_stream(StartStreamCommand(), prepare_processing=False)
            await self.prepare_processing()
