"""Apply strategy steps executed under RuntimeApplyCoordinator's single transaction owner."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

from omnibci.application.commands.stimulation_commands import StartStimulationCommand
from omnibci.application.configuration.definitions import (
    ENGINE_MODULES,
    PreparedModuleConfig,
    RuntimeSnapshot,
)
from omnibci.application.configuration.models import ActivationSet
from omnibci.application.events import StreamDrainReceipt
from omnibci.application.queries.acquisition_queries import AcquisitionStatusResult
from omnibci.application.services.acquisition_service import AcquisitionObservation
from omnibci.domain.ports.acquisition import SourceCheckpoint
from omnibci.shared.events import EventType

_T = TypeVar("_T")


@dataclass
class RestoreState:
    connected: bool
    streaming: bool
    checkpoint: SourceCheckpoint | None = None
    acquisition: bool = True
    processing: bool = True


@dataclass
class ApplyRollbackPolicy:
    """Coordinator-owned rollback and recovery boundary tracked for one apply attempt."""

    stored: Any
    previous: ActivationSet
    progress: Callable[[str], None]
    written: list[str] = field(default_factory=list)
    rollback_permitted: bool = False
    committed_irreversible: bool = False
    recovery_scope: str | None = None
    check_engine_restart_blocked: bool = False
    respect_recovery_required: bool = True

    def mark_rollback_eligible(self) -> None:
        self.rollback_permitted = True

    def mark_irreversible(self) -> None:
        """Once a non-replayable or post-persist attachment boundary is crossed, never roll back."""
        self.committed_irreversible = True

    def record_written(self, modules: list[str]) -> list[str]:
        self.written = modules
        return modules


class RuntimeApplyTransaction(Protocol):
    """Transaction primitives and centralized recovery policy owned by RuntimeApplyCoordinator."""

    engine: Any
    acquisition: Any
    stimulation: Any
    actuation: Any

    def applied_config(self) -> PreparedModuleConfig | None: ...

    def output_config(self, owner: Any) -> PreparedModuleConfig | None: ...

    def materialize(self, activation: ActivationSet) -> PreparedModuleConfig: ...

    def prepare_config(
        self,
        config: PreparedModuleConfig,
        modules: tuple[str, ...],
    ) -> PreparedModuleConfig: ...

    def runtime_target(self, stored: Any) -> PreparedModuleConfig: ...

    def acquisition_status(self) -> AcquisitionObservation | AcquisitionStatusResult: ...

    def persist(self, stored: Any, previous: ActivationSet) -> list[str]: ...

    def verify_receipt(
        self,
        data: Any,
        config: PreparedModuleConfig | None,
        *flags: str,
        module: str | None = None,
    ) -> Any: ...

    async def require_confirmed_boundary(
        self,
        step: Callable[[], Awaitable[_T]],
        message: Callable[[Exception], str],
    ) -> _T: ...

    def require_confirmed_boundary_sync(
        self,
        step: Callable[[], _T],
        message: Callable[[Exception], str],
    ) -> _T: ...

    async def stage_pipeline(
        self,
        snapshot: PreparedModuleConfig | RuntimeSnapshot,
        expected_revision: str | None,
        *,
        boundary: str = "trial",
    ) -> Any: ...

    async def stage_pipeline_with_recovery(
        self,
        target: PreparedModuleConfig,
        expected_revision: str | None,
        *,
        boundary: str,
    ) -> None: ...

    async def detach_pipeline(self, config: PreparedModuleConfig) -> StreamDrainReceipt | None: ...

    async def prepare_pipeline(self) -> None: ...

    async def quiesce(
        self,
        before: PreparedModuleConfig,
        state: RestoreState,
        progress: Callable[[str], None],
    ) -> StreamDrainReceipt | None: ...

    async def restore_ready(
        self,
        config: PreparedModuleConfig,
        state: RestoreState,
        checkpoint: SourceCheckpoint | None,
        *,
        require_live_resume: bool = False,
    ) -> bool: ...

    async def restore_source(
        self,
        running: PreparedModuleConfig,
        state: RestoreState,
        checkpoint: SourceCheckpoint | None,
        *,
        require_live_resume: bool = False,
    ) -> bool: ...

    async def resume_stream(self, state: RestoreState) -> None: ...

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
    ) -> dict[str, Any]: ...


async def apply_select_or_no_change(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    plan = stored.plan
    progress("persisting")
    before = tx.applied_config() if plan.running and plan.strategy == "select_on_start" else None
    target = tx.runtime_target(stored) if plan.running and plan.strategy == "select_on_start" else None
    written = await asyncio.to_thread(tx.persist, stored, previous)
    if plan.running and plan.strategy == "select_on_start":
        policy = ApplyRollbackPolicy(
            stored=stored,
            previous=previous,
            progress=progress,
            written=written,
            rollback_permitted=True,
            respect_recovery_required=False,
        )

        async def acknowledge_target() -> dict[str, Any]:
            tx.engine.acknowledge_configuration(target, modules=tuple(stored.candidates))
            return {"outcome": "selected"}

        async def restore_acknowledged() -> None:
            tx.engine.acknowledge_configuration(before, modules=tuple(stored.candidates))

        return await tx.run_transaction(
            policy,
            acknowledge_target,
            rollback_after_repo=restore_acknowledged,
            check_selected_on_rollback=False,
            recovery_message=lambda exc: f"Configuration selection failed: {exc}",
            rollback_failed_message=lambda exc, recovery: (
                f"Configuration selection failed: {exc}; restoration failed: {recovery}"
            ),
            rolled_back_message=lambda exc: (
                f"Configuration selection failed; previous values restored: {exc}"
            ),
        )
    return {"outcome": "selected" if plan.strategy == "select_on_start" else "no_change"}


async def apply_processing_pipeline(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    before = tx.applied_config() or PreparedModuleConfig()
    target = await asyncio.to_thread(tx.prepare_config, tx.runtime_target(stored), ("processing",))
    boundary = "module" if stored.plan.strategy == "module" else "trial"
    if boundary == "module":
        progress("detaching_processing")
        await tx.require_confirmed_boundary(
            lambda: tx.detach_pipeline(before),
            lambda exc: f"Processing boundary was not confirmed: {exc}",
        )
    progress("waiting_for_trial_boundary" if boundary == "trial" else "replacing_processing")
    await tx.stage_pipeline_with_recovery(target, before.module_revision("processing"), boundary=boundary)
    tx.require_confirmed_boundary_sync(
        lambda: tx.engine.acknowledge_configuration(target, modules=("processing",)),
        lambda exc: f"Processing changed, but engine acknowledgement failed: {exc}",
    )
    policy = ApplyRollbackPolicy(
        stored=stored,
        previous=previous,
        progress=progress,
        rollback_permitted=True,
    )

    async def persist_and_attach() -> dict[str, Any]:
        progress("persisting")
        policy.record_written(await asyncio.to_thread(tx.persist, stored, previous))
        if boundary == "module":
            policy.mark_irreversible()
            await tx.prepare_pipeline()
        return {"outcome": "applied", "boundary": boundary}

    async def restore_pipeline() -> None:
        await tx.stage_pipeline(before, target.module_revision("processing"), boundary=boundary)
        tx.engine.acknowledge_configuration(before, modules=("processing",))
        if boundary == "module":
            await tx.prepare_pipeline()

    return await tx.run_transaction(
        policy,
        persist_and_attach,
        rollback_after_repo=restore_pipeline,
        rollback_stage="rolling_back_processing",
        recovery_message=lambda exc: f"Processing update requires recovery: {exc}",
        rollback_failed_message=lambda exc, recovery: (
            f"Saving failed: {exc}; pipeline recovery failed: {recovery}"
        ),
        rolled_back_message=lambda exc: f"Apply failed; previous pipeline restored: {exc}",
    )


async def apply_output_module(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    role = stored.plan.module
    owner = tx.stimulation if role == "stimulation" else tx.actuation
    before = tx.output_config(owner)
    target = tx.materialize(ActivationSet(stored.candidates, None))
    active = owner.is_active

    async def restore(config: PreparedModuleConfig | None) -> None:
        if config is None:
            return
        if not config.is_auto_spawn(role):
            await owner.prepare_external(config)
        elif active:
            if role == "actuation":
                await owner.start(config)
            else:
                await owner.handle_start_stimulation(
                    StartStimulationCommand(), settings_snapshot=config,
                )

    async def release() -> None:
        if role == "actuation":
            await owner.release()
        else:
            await owner.stop()

    if role == "stimulation" and active:
        progress("pausing_output")

        async def pause_stimulation() -> None:
            response = await owner.request(EventType.PauseStimulation)
            tx.verify_receipt(response.data, before, "paused", "renderer_stopped", module=role)

        await tx.require_confirmed_boundary(
            pause_stimulation,
            lambda exc: f"Stimulation pause unconfirmed: {exc}",
        )

    async def settle_and_release() -> None:
        if role == "actuation" and active:
            progress("settling_actuation")
        await release()

    await tx.require_confirmed_boundary(
        settle_and_release,
        lambda exc: f"{role.title()} stop unconfirmed: {exc}",
    )

    policy = ApplyRollbackPolicy(
        stored=stored,
        previous=previous,
        progress=progress,
        rollback_permitted=True,
        recovery_scope=role,
    )

    async def replace_and_persist() -> dict[str, Any]:
        progress("replacing_output")
        await restore(target)
        progress("persisting")
        policy.record_written(await asyncio.to_thread(tx.persist, stored, previous))
        return {"outcome": "applied", "boundary": "module"}

    return await tx.run_transaction(
        policy,
        replace_and_persist,
        rollback_before_repo=release,
        rollback_after_repo=lambda: restore(before),
        recovery_message=lambda exc: str(exc),
        rollback_failed_message=lambda _exc, recovery: f"{role.title()} restoration failed: {recovery}",
        rolled_back_message=lambda exc: f"Previous {role.title()} configuration restored: {exc}",
    )


async def rebuild_acquisition_module(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    module = "acquisition"
    before = tx.applied_config() or PreparedModuleConfig()
    target = await asyncio.to_thread(tx.prepare_config, tx.runtime_target(stored), (module,))
    source = tx.acquisition_status()
    state = RestoreState(source.connected, source.streaming)
    policy = ApplyRollbackPolicy(
        stored=stored,
        previous=previous,
        progress=progress,
    )

    async def rebuild_step() -> dict[str, Any]:
        receipt = await tx.quiesce(before, state, progress)
        progress("stopping")
        await tx.engine.stop_module_for_configuration(module)
        policy.mark_rollback_eligible()
        progress("starting")
        await tx.engine.start_module_for_configuration(module, target)
        tx.engine.acknowledge_configuration(target, modules=(module,))
        previous_module = previous.modules[module]
        if previous_module is None:
            raise RuntimeError("Previous acquisition module configuration is missing")
        old_source = previous_module.bindings[0].selection
        new_source = stored.candidates[module].bindings[0].selection
        same_source = (old_source.package_id, old_source.contribution_id) == (
            new_source.package_id, new_source.contribution_id,
        )
        replay_resumed = await tx.restore_source(
            target, state, state.checkpoint if same_source else None,
            require_live_resume=state.streaming and same_source and state.checkpoint is None,
        )
        if state.streaming:
            await tx.prepare_pipeline()
        progress("persisting")
        policy.record_written(await asyncio.to_thread(tx.persist, stored, previous))
        progress("restoring")
        if state.streaming:
            policy.mark_irreversible()
        await tx.resume_stream(state)
        return {
            "outcome": "applied",
            "boundary": "module",
            "interrupted_epoch": receipt.interrupted_epoch if receipt is not None else False,
            "replay_resumed": replay_resumed,
        }

    async def stop_candidate() -> None:
        await tx.engine.stop_module_for_configuration(module)

    async def restore_previous() -> None:
        await tx.engine.start_module_for_configuration(module, before)
        tx.engine.acknowledge_configuration(before, modules=(module,))
        await tx.restore_source(
            before, state, state.checkpoint,
            require_live_resume=state.streaming and state.checkpoint is None,
        )
        if state.streaming:
            await tx.prepare_pipeline()
        await tx.resume_stream(state)

    return await tx.run_transaction(
        policy,
        rebuild_step,
        rollback_before_repo=stop_candidate,
        rollback_after_repo=restore_previous,
        rollback_stage="rolling_back",
        catch_base_exception=True,
        recovery_message=lambda exc: f"Module update requires recovery: {exc}",
        rollback_failed_message=lambda exc, recovery: (
            f"Module update failed: {exc}; recovery failed: {recovery}"
        ),
        rolled_back_message=lambda exc: f"Module update failed; previous module restored: {exc}",
    )


async def rebuild_processing_module(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    before = tx.applied_config() or PreparedModuleConfig()
    target = await asyncio.to_thread(tx.prepare_config, tx.runtime_target(stored), ("processing",))
    policy = ApplyRollbackPolicy(
        stored=stored,
        previous=previous,
        progress=progress,
    )

    async def rebuild_step() -> dict[str, Any]:
        progress("detaching_processing")
        receipt = await tx.detach_pipeline(before)
        progress("stopping")
        await tx.engine.stop_module_for_configuration("processing")
        policy.mark_rollback_eligible()
        progress("starting")
        await tx.engine.start_module_for_configuration("processing", target)
        tx.engine.acknowledge_configuration(target, modules=("processing",))
        progress("persisting")
        policy.record_written(await asyncio.to_thread(tx.persist, stored, previous))
        progress("restoring")
        policy.mark_irreversible()
        await tx.prepare_pipeline()
        return {
            "outcome": "applied",
            "boundary": "module",
            "interrupted_epoch": receipt.interrupted_epoch if receipt is not None else False,
            "replay_resumed": False,
        }

    async def stop_candidate() -> None:
        await tx.engine.stop_module_for_configuration("processing")

    async def restore_previous() -> None:
        await tx.engine.start_module_for_configuration("processing", before)
        tx.engine.acknowledge_configuration(before, modules=("processing",))
        await tx.prepare_pipeline()

    return await tx.run_transaction(
        policy,
        rebuild_step,
        rollback_before_repo=stop_candidate,
        rollback_after_repo=restore_previous,
        rollback_stage="rolling_back",
        catch_base_exception=True,
        recovery_message=lambda exc: f"Processing update requires recovery: {exc}",
        rollback_failed_message=lambda exc, recovery: (
            f"Processing update failed: {exc}; recovery failed: {recovery}"
        ),
        rolled_back_message=lambda exc: f"Processing update failed; previous pipeline restored: {exc}",
    )


async def rebuild_engine_foundation(
    tx: RuntimeApplyTransaction,
    stored: Any,
    previous: ActivationSet,
    progress: Callable[[str], None],
) -> dict[str, Any]:
    candidate = stored.activation_set(previous)
    before = tx.applied_config() or PreparedModuleConfig()
    target = tx.materialize(candidate)
    source = tx.acquisition_status()
    state = RestoreState(
        source.connected,
        source.streaming,
        acquisition=tx.engine.is_module_running("acquisition"),
        processing=tx.engine.is_module_running("processing"),
    )
    target = await asyncio.to_thread(
        tx.prepare_config,
        target,
        tuple(module for module in ENGINE_MODULES if getattr(state, module)),
    )
    policy = ApplyRollbackPolicy(
        stored=stored,
        previous=previous,
        progress=progress,
        check_engine_restart_blocked=True,
        respect_recovery_required=False,
    )

    async def rebuild_step() -> dict[str, Any]:
        receipt = await tx.quiesce(before, state, progress)
        progress("stopping")
        await tx.engine.stop_for_configuration()
        policy.mark_rollback_eligible()
        tx.acquisition.reset()
        progress("starting")
        # The source validates resource identity independently of editable
        # parameters (a new chunk size must never rewind the same recording).
        old_source = next((b for b in previous.bindings() if b.slot == "acquisition.source"), None)
        new_source = next((b for b in candidate.bindings() if b.slot == "acquisition.source"), None)
        same_source = (
            old_source is not None and new_source is not None
            and old_source.selection.package_id == new_source.selection.package_id
            and old_source.selection.contribution_id == new_source.selection.contribution_id
        )
        replay_resumed = await tx.restore_ready(
            target, state, state.checkpoint if same_source else None,
            require_live_resume=state.streaming and same_source and state.checkpoint is None,
        )
        progress("persisting")
        policy.record_written(await asyncio.to_thread(tx.persist, stored, previous))
        progress("restoring")
        # From this point data may produce non-replayable physical output.
        # An unknown start result must never trigger a rewind of the source.
        if state.streaming:
            policy.mark_irreversible()
        await tx.resume_stream(state)
        return {
            "outcome": "applied",
            "interrupted_epoch": receipt.interrupted_epoch if receipt is not None else False,
            "replay_resumed": replay_resumed,
        }

    async def stop_candidate() -> None:
        await tx.engine.stop_for_configuration()
        tx.acquisition.reset()

    async def restore_previous() -> None:
        await tx.restore_ready(
            before, state, state.checkpoint,
            require_live_resume=state.streaming and state.checkpoint is None,
        )
        await tx.resume_stream(state)

    return await tx.run_transaction(
        policy,
        rebuild_step,
        rollback_before_repo=stop_candidate,
        rollback_after_repo=restore_previous,
        rollback_stage="rolling_back",
        catch_base_exception=True,
        recovery_message=lambda exc: (
            f"Configuration update stopped at an unconfirmed boundary: {exc}. "
            "Inspect runtime status before resuming; no data or physical output was replayed."
        ),
        rollback_failed_message=lambda exc, recovery: f"Apply failed: {exc}; recovery failed: {recovery}",
        rolled_back_message=lambda exc: f"Apply failed; previous configuration restored: {exc}",
    )
