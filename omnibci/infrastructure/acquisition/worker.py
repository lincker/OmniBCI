"""
AcquisitionWorker runs a configured signal source in its own process.

Plugin loading and source construction remain outside the domain layer.
"""
import multiprocessing as mp
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Optional

from omnibci.application.processing_source import source_id_for
from omnibci.domain.ports.acquisition import SignalSource
from omnibci.infrastructure.process_lifecycle import StartupReporter, ignore_console_interrupts, managed_worker_lifetime
from omnibci.infrastructure.plugin_management.preparation import execution_receipt
from omnibci.infrastructure.acquisition.logging import AcquisitionLogForwarder
from omnibci.infrastructure.acquisition.acquisition import (
    AcquisitionRuntime,
    CommandQueue,
    DataSink,
)


class AcquisitionWorker(mp.Process):
    """
    Runs AcquisitionRuntime in a dedicated subprocess.

    Responsibilities:
      - Load the DataSource plugin specified in config.
      - Construct the acquisition runtime with explicit source and preparation context.
      - Forward commands from the command_queue to AcquisitionRuntime.execute().
    """

    def __init__(
        self,
        command_queue: CommandQueue,
        data_manager: Optional[DataSink] = None,
        event_bus=None,
        *,
        settings_snapshot: dict,
        startup_reporter: StartupReporter | None = None,
        preview_queue=None,
        log_queue=None,
        processing_active=None,
        runtime_counters=None,
        stop_event=None,
        controller_roots: tuple[Path, ...] = (),
    ) -> None:
        super().__init__()
        self.data_source: SignalSource
        self.runtime: Optional[AcquisitionRuntime] = None
        self.command_queue = command_queue
        self.data_manager = data_manager
        # EventBus serialization retains only its multiprocessing queue.
        self.event_bus = event_bus
        self.settings_snapshot = deepcopy(settings_snapshot)
        self.startup_reporter = startup_reporter
        self.preview_queue = preview_queue
        self.log_queue = log_queue
        self.processing_active = processing_active
        self.runtime_counters = runtime_counters
        self.stop_event = stop_event
        self._controller_roots = controller_roots

    def run(self) -> None:
        with ignore_console_interrupts():
            try:
                self._startup_stage = "signal_source"
                with managed_worker_lifetime("acquisition", self._controller_roots, self.stop_event) as stopped:
                    self.stop_event = stopped
                    self._load_data_source()
                    self._startup_stage = "acquisition"
                    self._run()
            except BaseException as exc:
                if self.startup_reporter is not None:
                    self.startup_reporter.failed(self._startup_stage, exc)
                raise
            finally:
                if self.startup_reporter is not None:
                    self.startup_reporter.close()

    def _run(self) -> None:
        snapshot = self.settings_snapshot
        self.runtime = AcquisitionRuntime(
            data_source=self.data_source,
            command_queue=self.command_queue,
            data_manager=self.data_manager,
            event_bus=self.event_bus,
            source_id=source_id_for(snapshot) or type(self.data_source).__name__,
            generation=snapshot.get("CONFIG.generation"),
            acquisition_revision=snapshot.get("CONFIG.module_revisions", {}).get("acquisition"),
            engine_revision=snapshot.get("CONFIG.engine_revision"),
            processing_active=self.processing_active,
            runtime_counters=self.runtime_counters,
            stop_event=self.stop_event,
            **({"preview_queue": self.preview_queue} if self.preview_queue is not None else {}),
        )
        forwarding = (AcquisitionLogForwarder(
            self.log_queue, source_id=self.runtime.source_id, generation=self.runtime.generation,
        ) if self.log_queue is not None else nullcontext())
        with forwarding:
            if self.startup_reporter is not None:
                self.startup_reporter.ready(execution=execution_receipt(
                    snapshot, "acquisition", snapshot["CONFIG.operation_id"],
                ))
            self._startup_stage = "run"
            self.runtime.run()

    def _load_data_source(self) -> None:
        from omnibci.infrastructure.plugin_management.runtime import load_configured_plugin
        self.data_source = load_configured_plugin(
            self.settings_snapshot, "acquisition.source", "acquisition", SignalSource,  # type: ignore[type-abstract]
        )
