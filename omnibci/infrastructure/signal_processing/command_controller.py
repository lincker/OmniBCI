"""Worker command dispatch and hot-swap configuration transactions for SignalProcessor."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from enum import Enum
import logging
from typing import Any

from omnibci.application.command_contracts import prepare_signal_request, reset_input_request
from omnibci.application.events import (
    CommandFailureKind,
    CommandRequest,
    CommandResult,
    SignalPreparationReceipt,
)
from omnibci.application.processing_source import validate_plan_binding
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.shared.events import Event, EventType

from .configuration_transactions import ConfigurationTransactions
from .epoch_engine import EpochProcessingEngine

logger = logging.getLogger(__name__)


class SignalProcessorCommand(Enum):
    should_stop = 'stream_processor_stop'
    stage_configuration = 'stage_processing_configuration'
    cancel_configuration = 'cancel_processing_configuration'
    prepare_signal = 'prepare_signal_processing'
    reset_input = 'reset_processing_input'


class SignalCommandController:
    """Owns worker command routing, signal preparation, input reset, and staged hot-swaps."""

    def __init__(self, owner: Any, epoch_engine: EpochProcessingEngine) -> None:
        self._owner = owner
        self._epoch = epoch_engine
        self.transactions = ConfigurationTransactions(
            lambda filters, decoder: self._epoch.release_pipeline(filters, decoder)
        )

    def execute(self, item: tuple[Any, Any]) -> None:
        """Execute a ``(command, payload)`` pair; process stop uses payload None."""
        command, raw_payload = item
        request = CommandRequest.from_value(raw_payload)
        if command == SignalProcessorCommand.reset_input:
            if request is not None:
                self.reset_input(request)
            return
        if command == SignalProcessorCommand.prepare_signal:
            if request is not None:
                self.prepare_signal(request)
            return
        if command in (SignalProcessorCommand.stage_configuration, SignalProcessorCommand.cancel_configuration):
            if request is None:
                logger.warning("Signal Processing configuration command requires a correlation envelope")
                return
            if command == SignalProcessorCommand.stage_configuration:
                self.stage_configuration(request)
            else:
                self.cancel_configuration(request)
            return

        ok = True
        message = None
        error_code = None
        if command == SignalProcessorCommand.should_stop:
            self._owner._should_stop = True
            try:
                self.close_pipelines()
            except Exception as exc:
                detail = self._epoch.cleanup_failure or (
                    exc.message if isinstance(exc, BaseExceptionGroup) else str(exc)
                )
                ok, message, error_code = False, detail, "PROCESSING_CLEANUP_FAILED"
        else:
            logger.warning("SignalProcessor: unknown command %r", command)
            ok = False
            message = f"Unknown signal-processor command: {command!r}"
            error_code = "UNKNOWN_COMMAND"

        if request is not None:
            self.emit_command_result(
                request,
                command,
                ok=ok,
                message=message,
                error_code=error_code,
            )

    def prepare_signal(self, request: CommandRequest) -> None:
        from omnibci.domain.channel_mapping import ResolvedSignalPlan
        from .signal_configuration import load_signal_pipeline

        owner = self._owner
        epoch = self._epoch
        decoder = None
        filters: Any = ()
        try:
            epoch.require_healthy_binding()
            payload = prepare_signal_request(request.payload)
            snapshot = deepcopy(owner._settings_snapshot or {})
            source_snapshot = payload.get("settings_snapshot")
            if source_snapshot is not None:
                if (not isinstance(source_snapshot, dict)
                        or source_snapshot.get("CONFIG.generation") != owner.generation
                        or source_snapshot.get("CONFIG.engine_revision") != owner.engine_revision
                        or source_snapshot.get("CONFIG.module_revisions", {}).get("processing") != owner.processing_revision):
                    raise ValueError("Signal source context belongs to a different processing runtime")
                for key in tuple(snapshot):
                    if key.startswith("ACQUISITION."):
                        del snapshot[key]
                snapshot.update({
                    key: deepcopy(value) for key, value in source_snapshot.items()
                    if key.startswith("ACQUISITION.")
                })
                snapshot["PLUGINS.bindings"] = [
                    deepcopy(binding) for binding in snapshot.get("PLUGINS.bindings", ())
                    if binding.get("slot") != "acquisition.source"
                ] + [
                    deepcopy(binding) for binding in source_snapshot.get("PLUGINS.bindings", ())
                    if binding.get("slot") == "acquisition.source"
                ]
                snapshot.setdefault("CONFIG.module_revisions", {})["acquisition"] = source_snapshot.get(
                    "CONFIG.module_revisions", {},
                ).get("acquisition")
            acquisition_revision = snapshot.get("CONFIG.module_revisions", {}).get(
                "acquisition", owner.acquisition_revision,
            )
            plan = ResolvedSignalPlan.from_dict(payload["plan"])
            receipt = SignalPreparationReceipt.from_value(payload["receipt"])
            if (receipt.generation != owner.generation
                    or receipt.processing_revision != owner.processing_revision
                    or receipt.acquisition_revision != acquisition_revision
                    or receipt.engine_revision != owner.engine_revision
                    or receipt.plan_fingerprint != plan.fingerprint
                    or plan.acquisition_revision != acquisition_revision):
                raise ValueError("Signal preparation belongs to a different runtime or connection")
            validate_plan_binding(snapshot, plan)
            if receipt != owner._signal_receipt:
                if epoch.current_epoch is not None or self.transactions.pending is not None:
                    raise ValueError("Drain the stream before preparing a new signal plan")
                decoder, detector, filters = load_signal_pipeline(snapshot, plan)
                epoch.setup_pipeline(filters, decoder)
                if owner._record_execution is not None:
                    owner._record_execution(execution_receipt(snapshot, "processing", receipt.input_id))
                epoch.install_prepared_pipeline(
                    decoder, detector, filters, sample_rate=plan.source.sample_rate,
                )
                owner._signal_plan = plan
                owner._signal_receipt = receipt
                owner._input_attached = False
                owner._settings_snapshot = snapshot
                owner.acquisition_revision = acquisition_revision
            result = CommandResult(
                request.command_id,
                EventType.PrepareSignalProcessing.name,
                ok=True,
                data=receipt.to_dict(),
            )
        except Exception as exc:
            if (decoder is not None and decoder is not epoch.decoder) or (filters and list(filters) != epoch.filters):
                try:
                    epoch.release_pipeline(filters, decoder)
                except Exception as cleanup:
                    exc.add_note(f"Candidate pipeline cleanup failed: {cleanup}")
            result = CommandResult(
                request.command_id,
                EventType.PrepareSignalProcessing.name,
                ok=False,
                message=str(exc),
                error_code="PROCESSING_CLEANUP_FAILED" if epoch.cleanup_failure else "SIGNAL_PREPARATION_FAILED",
                failure_kind=(
                    CommandFailureKind.EXECUTION_FAILED if epoch.cleanup_failure
                    else CommandFailureKind.REJECTED
                ),
            )
        self.publish_configuration_result(result)

    def reset_input(self, request: CommandRequest) -> None:
        """Invalidate an input whose producer is gone; never claim it drained."""
        owner = self._owner
        epoch = self._epoch
        try:
            payload = reset_input_request(request.payload)
            expected = {
                "generation": owner.generation,
                "engine_revision": owner.engine_revision,
                **({"expected_acquisition_revision": owner.acquisition_revision}
                   if "expected_acquisition_revision" in payload
                   else {"expected_revision": owner.processing_revision}),
            }
            if (any(payload[key] != value for key, value in expected.items())
                    or "input_id" in payload
                    and payload["input_id"] != (owner._signal_receipt.input_id if owner._signal_receipt else None)):
                raise ValueError("Input reset belongs to another processing runtime")
        except (TypeError, ValueError):
            result = CommandResult(
                request.command_id,
                EventType.ResetProcessingInput.name,
                ok=False,
                message="Input reset belongs to another processing runtime",
                error_code="PROCESSING_INPUT_REJECTED",
                failure_kind=CommandFailureKind.REJECTED,
            )
        else:
            gate = getattr(owner.data_manager, "processing_active", None)
            if gate is not None:
                gate.clear()
            owner.record_epoch_processed(
                "interrupted",
                "processing_detached" if "input_id" in request.payload else "source_unavailable",
            )
            epoch.pretrigger.clear()
            owner._input_attached = False
            owner._signal_receipt = None
            owner._signal_plan = None
            epoch.current_epoch = None
            epoch.current_state = epoch.awaiting_state
            try:
                epoch.require_healthy_binding()
                # Reset must cancel a candidate before any natural-boundary installation.
                self.cancel_pending_configuration("Processing input became unavailable")
                epoch.clear_active_pipeline()
                owner._drain_failure = None
                result = CommandResult(
                    request.command_id,
                    EventType.ResetProcessingInput.name,
                    ok=True,
                    data={
                        "generation": owner.generation,
                        "engine_revision": owner.engine_revision,
                        "processing_revision": owner.processing_revision,
                        "attached": False,
                    },
                )
            except Exception as exc:
                result = CommandResult(
                    request.command_id,
                    EventType.ResetProcessingInput.name,
                    False,
                    str(exc),
                    "PROCESSING_CLEANUP_FAILED",
                    CommandFailureKind.EXECUTION_FAILED,
                )
        self.publish_configuration_result(result)

    def close_pipelines(self) -> None:
        errors: list[Exception] = []
        try:
            self.cancel_pending_configuration("Signal Processing stopped before the trial boundary")
        except Exception as exc:
            errors.append(exc)
        try:
            self._epoch.release_all_owned()
        except Exception as exc:
            errors.append(exc)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise ExceptionGroup(self._epoch.cleanup_failure or "Processing cleanup failed", errors)
        self._epoch.require_healthy_binding()

    def stage_configuration(self, request: CommandRequest) -> None:
        owner = self._owner
        epoch = self._epoch
        if epoch.cleanup_failure is not None:
            self.publish_configuration_result(CommandResult(
                request.command_id,
                EventType.StageProcessingConfiguration.name,
                False,
                epoch.cleanup_failure,
                "PROCESSING_CLEANUP_FAILED",
                CommandFailureKind.EXECUTION_FAILED,
            ))
            return
        newly_staged, result = self.transactions.stage(
            request,
            generation=owner.generation,
            revision=owner.processing_revision,
            engine_revision=owner.engine_revision,
            drained=epoch.current_epoch is None,
            current_snapshot=owner._settings_snapshot,
            sample_rate=epoch.sample_rate,
            baseline_duration=epoch.baseline_duration,
            signal_plan=owner._signal_plan,
        )
        if result is not None:
            self.publish_configuration_result(result)
        if newly_staged:
            try:
                pending = self.transactions.pending
                assert pending is not None
                candidate = pending[1]
                epoch.setup_pipeline(candidate.filters, candidate.decoder)
                if candidate.decoder is not None and owner._record_execution is not None:
                    owner._record_execution(
                        execution_receipt(candidate.settings_snapshot, "processing", request.command_id)
                    )
            except Exception as exc:
                self.cancel_pending_configuration(str(exc), error_code="PROCESSING_CONFIGURATION_REJECTED")
                return
            if epoch.current_epoch is None:
                try:
                    self.install_pending_configuration()
                except Exception:
                    # The installation path already rejected the correlated candidate.
                    if epoch.cleanup_failure is None:
                        raise

    def install_configuration(self, snapshot: dict[str, Any], pipeline: Any = None) -> None:
        owner = self._owner
        if pipeline is not None:
            self._epoch.swap_active_pipeline(pipeline.decoder, pipeline.filters)
        owner._settings_snapshot = snapshot
        owner.processing_revision = snapshot["CONFIG.module_revisions"]["processing"]
        if owner._signal_receipt is not None:
            owner._signal_receipt = replace(owner._signal_receipt, processing_revision=owner.processing_revision)

    def install_pending_configuration(self) -> None:
        pending = self.transactions.pending
        if pending is None:
            return
        _, candidate = pending
        try:
            self._epoch.require_healthy_binding()
            self.install_configuration(candidate.settings_snapshot, pipeline=candidate)
        except Exception as exc:
            detail = self._epoch.cleanup_failure or (
                exc.message if isinstance(exc, BaseExceptionGroup) else str(exc)
            )
            self.cancel_pending_configuration(
                detail,
                error_code=(
                    "PROCESSING_CLEANUP_FAILED" if self._epoch.cleanup_failure
                    else "PROCESSING_CONFIGURATION_REJECTED"
                ),
            )
            raise
        result = self.transactions.complete_applied(
            generation=self._owner.generation,
            revision=self._owner.processing_revision,
            engine_revision=self._owner.engine_revision,
        )
        if result is not None:
            self.publish_configuration_result(result)

    def cancel_pending_configuration(
        self,
        message: str,
        *,
        error_code: str = "PROCESSING_CONFIGURATION_CANCELLED",
    ) -> None:
        result = self.transactions.cancel_pending(
            message,
            generation=self._owner.generation,
            revision=self._owner.processing_revision,
            engine_revision=self._owner.engine_revision,
            error_code=error_code,
        )
        if result is not None:
            self.publish_configuration_result(result)
            if result.error_code == "PROCESSING_CLEANUP_FAILED":
                raise RuntimeError(result.message)

    def cancel_configuration(self, request: CommandRequest) -> None:
        for result in self.transactions.cancel(
            request,
            generation=self._owner.generation,
            revision=self._owner.processing_revision,
            engine_revision=self._owner.engine_revision,
        ):
            self.publish_configuration_result(result)

    def publish_configuration_result(self, result: CommandResult) -> None:
        self._owner.event_bus.put_event(Event(EventType.CommandResult, result))

    def emit_command_result(
        self,
        request: CommandRequest,
        command: Any,
        *,
        ok: bool,
        message: str | None,
        error_code: str | None,
    ) -> None:
        command_name = command.name if isinstance(command, Enum) else str(command)
        self._owner.event_bus.put_event(Event(
            EventType.CommandResult,
            CommandResult(
                command_id=request.command_id,
                command=command_name,
                ok=ok,
                message=message,
                error_code=error_code,
            ),
        ))
