"""Plan configuration changes against pinned, acknowledged runtime state."""
from collections import OrderedDict
import asyncio
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from threading import RLock
from time import monotonic
from uuid import UUID, uuid4

from omnibci.application.configuration.definitions import ENGINE_MODULES, MODULES, OUTPUT_MODULES, SECTIONS, ENGINE_SETTING_DEFAULTS
from omnibci.application.configuration.models import ActivationSet, ModuleActivation, EngineSettings, MODULE_KINDS
from omnibci.application.configuration.errors import ProfileRevisionConflict
from omnibci.application.plugin_management.schema import PluginSchemaError
from omnibci.application.processing_source import processing_input
from omnibci.application.services.command_result_service import CommandDeliveryError, CommandTimeoutError
from omnibci.domain.target_mapping import TargetMapping


def read_configuration(repository, sections):
    """Read only the persisted inputs owned or consumed by this operation."""
    return ActivationSet({module: repository.get_module(module) for module in MODULES if module in sections},
                         repository.get_engine() if "engine" in sections else None)


def operation_scopes(stored):
    plan = stored.plan
    if plan.module == "engine" or stored.engine is not None:
        return ENGINE_MODULES
    if plan.module == "acquisition" and plan.running and plan.strategy not in ("select_on_start", "no_change"):
        return ("acquisition", "processing")
    return (plan.module,)


def owner_identity(module, engine, stimulation, dependencies, actuation=None):
    if module in OUTPUT_MODULES:
        owner = stimulation if module == "stimulation" else actuation
        state, session, revision = owner.owner_identity() if owner is not None else ("stopped", None, None)
        return state, session, {module: revision} if state != "stopped" else None
    if not engine.is_engine_ready:
        return "stopped", None, None
    applied = engine.applied_revisions or {}
    return "active", engine.generation, {key: applied.get(key) for key in dependencies}


def plan_matches(plan, engine, stimulation, actuation=None):
    return (plan.owner_state, plan.generation, plan.applied_revisions) == owner_identity(
        plan.module, engine, stimulation, plan.expected_revisions, actuation)


def validate_external_peers(activation_set, candidates, strategy, stimulation=None, actuation=None):
    if strategy == "no_change":
        return
    for role, owner in (("stimulation", stimulation), ("actuation", actuation)):
        if role in candidates and owner is not None and owner.is_connected:
            active = owner.applied_snapshot or {}
            key = f"{role.upper()}.auto_spawn"
            if not active.get(key, True) or not activation_set.settings().get(key, True):
                raise PluginSchemaError(f"{role.title()} is externally managed; disconnect its node before changing configuration")


_APPLY_STRATEGIES = frozenset({"select_on_start", "no_change", "rebuild", "trial_boundary", "module"})


@dataclass(frozen=True)
class ConfigurationPlan:
    plan_id: str
    module: str
    expected_revision: str | None
    expected_revisions: dict[str, str | None]
    target_revisions: dict[str, str]
    applied_revisions: dict[str, str | None] | None
    generation: str | None
    running: bool
    owner_state: str
    strategy: str
    changed_slots: tuple[str, ...]
    changed_settings: tuple[str, ...]
    errors: tuple[str, ...]
    signal_summary: str | None = None

    def __post_init__(self):
        if self.strategy not in _APPLY_STRATEGIES:
            raise ValueError(f"Unsupported apply strategy: {self.strategy!r}")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class PlannedConfiguration:
    plan: ConfigurationPlan
    candidates: dict[str, ModuleActivation]
    engine: EngineSettings | None
    created_at: float
    restored_from: str | None = None

    def activation_set(self, current):
        return ActivationSet({**current.modules, **self.candidates},
                             self.engine if self.engine is not None else current.engine)


class RuntimeConfigurationService:
    """Keep review plans immutable even if a profile is edited before Apply."""

    _PLAN_TTL_S = 300
    _MAX_PLANS = 32

    def __init__(self, profiles, engine, *, executor=None, reference_guard=None, stimulation=None, actuation=None,
                 package_epoch=None):
        self.stimulation = stimulation
        self.actuation = actuation
        self.profiles = profiles
        self.engine = engine
        self.executor = executor
        self.reference_guard = reference_guard or nullcontext
        self._package_epoch = package_epoch
        self._plans: OrderedDict[str, PlannedConfiguration] = OrderedDict()
        self._operations: OrderedDict[str, dict] = OrderedDict()
        self._active_operations: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._pending_packages: dict[str, tuple] = {}
        self._current_requests: dict[str, tuple] = {}
        self._revision_epochs: dict[str, int] = {section: 0 for section in SECTIONS}
        self._active_writes: dict[str, int] = {section: 0 for section in SECTIONS}
        self._lock = RLock()
        self._state_listeners = []

    def add_state_listener(self, callback) -> None:
        """Register a non-blocking callback invoked on runtime operation state transitions."""
        with self._lock:
            if callback not in self._state_listeners:
                self._state_listeners.append(callback)

    def _notify_state_changed(self) -> None:
        with self._lock:
            listeners = tuple(self._state_listeners)
        for listener in listeners:
            try:
                listener()
            except Exception:
                pass

    @property
    def _admission(self):
        return self.engine.admission

    @property
    def pending_package_snapshots(self):
        with self._lock:
            for identifier, (scopes, _) in tuple(self._pending_packages.items()):
                if identifier not in self._tasks and not self._admission.requires_recovery(scopes):
                    self._pending_packages.pop(identifier)
            return tuple(deepcopy(snapshot) for _, snapshot in self._pending_packages.values())

    def status(self) -> dict:
        accepted, errors = {}, {}
        for section in SECTIONS:
            try:
                value = (self.profiles.get_engine() if section == "engine"
                         else self.profiles.get_module(section))
                accepted[section] = value.revision if value is not None else None
            except (ValueError, KeyError, RuntimeError, OSError) as exc:
                accepted[section] = None
                errors[section] = str(exc)
        state, generation, applied = owner_identity("engine", self.engine, self.stimulation, (*ENGINE_MODULES, "engine"))
        stim_state, session, stim_applied = owner_identity("stimulation", self.engine, self.stimulation, ("stimulation",))
        act_state, act_session, act_applied = owner_identity("actuation", self.engine, self.stimulation, ("actuation",), self.actuation)
        with self._lock:
            operations = {section: self.operation(self._active_operations[section])
                          if section in self._active_operations else None for section in SECTIONS}
        return {
            "running": state == "active",
            "stimulation_state": stim_state,
            "stimulation_session": session,
            "actuation_state": act_state,
            "actuation_session": act_session,
            "recovery": self._admission.recovery_status,
            "accepted": accepted,
            "applied": {**(applied or {}), **(stim_applied or {}), **(act_applied or {})} if applied or stim_applied or act_applied else None,
            "generation": generation,
            "operations": operations,
            "errors": errors,
        }

    def plan(self, module: str, bindings: list[dict], *, expected_revision: str | None,
             settings: dict | None = None, refresh_slots: list[str] | None = None) -> ConfigurationPlan:
        if module not in SECTIONS:
            raise PluginSchemaError("Unsupported configuration section")
        if module == "engine":
            if bindings or refresh_slots:
                raise PluginSchemaError("Engine settings cannot contain plugin bindings")
            if settings is None:
                raise PluginSchemaError("Current Engine settings are required")
            candidate = self.profiles.propose_engine(settings)
        else:
            if settings is None:
                raise PluginSchemaError("Current module settings are required")
            candidate = self.profiles.propose(module, bindings, settings=settings, refresh_slots=refresh_slots)
        return self._plan(module, candidate, expected_revision)

    def revert_plan(self, module: str, entry_id: str) -> ConfigurationPlan:
        if module not in MODULES:
            raise PluginSchemaError("Unsupported configuration module")
        entry = self.profiles.module_history_entry(module, entry_id)
        if entry is None:
            raise KeyError(entry_id)
        current = self.profiles.get_module(module)
        candidate = ModuleActivation(
            entry.activation.module,
            entry.activation.settings,
            tuple(
                replace(binding, target_mapping=TargetMapping())
                if binding.kind == "effector" and binding.target_mapping is None
                else binding
                for binding in entry.activation.bindings
            ),
        )
        return self._plan(module, candidate, current.revision if current else None,
                          restored_from=entry_id)

    def _plan(self, module, candidate, expected_revision, *, restored_from=None):
        stored = self._prepare(module, candidate, expected_revision, restored_from=restored_from)
        with self._lock:
            self._plans[stored.plan.plan_id] = stored
            while len(self._plans) > self._MAX_PLANS:
                self._plans.popitem(last=False)
        return deepcopy(stored.plan)

    def _prepare(self, module, candidate, expected_revision, *, restored_from=None):
        dependencies = {module} if module in OUTPUT_MODULES else {module, "engine"}
        if module == "processing":
            dependencies.add("acquisition")
        if module == "acquisition" and self.engine.is_module_running("processing"):
            dependencies.add("processing")
        if module == "engine":
            dependencies.update(ENGINE_MODULES)
        current = self.profiles.selected_configuration(dependencies - {"engine"})
        revisions = current.revisions()
        if revisions[module] != expected_revision:
            raise ProfileRevisionConflict("The module configuration changed; reload before planning")
        candidates = {} if module == "engine" else {module: candidate}
        engine_settings = candidate if module == "engine" else None
        if module not in OUTPUT_MODULES and engine_settings is None and current.engine is None:
            engine_settings = self.profiles.propose_engine(ENGINE_SETTING_DEFAULTS)
        combined = ActivationSet({**current.modules, **candidates}, engine_settings or current.engine)
        targets = {name: value.revision for name, value in candidates.items()}
        if engine_settings is not None:
            targets["engine"] = engine_settings.revision
        before = current.engine if module == "engine" else current.modules[module]
        old = {b.slot: b for b in before.bindings} if module != "engine" and before else {}
        new = {b.slot: b for b in candidate.bindings} if module != "engine" else {}
        slots = sorted(s for s in old.keys() | new.keys()
                       if self._binding_values(old.get(s)) != self._binding_values(new.get(s)))
        if [s for s in old if s.startswith("processing.filter.")] != [s for s in new if s.startswith("processing.filter.")]:
            slots = sorted(set(slots) | {s for s in old.keys() | new.keys() if s.startswith("processing.filter.")})
        old_settings = before.settings if before else {}
        changed_settings = tuple(sorted(k for k in old_settings.keys() | candidate.settings.keys()
                                        if old_settings.get(k) != candidate.settings.get(k)))
        changed = any(revisions[k] != v for k, v in targets.items())
        owner_state, generation, applied = owner_identity(module, self.engine, self.stimulation, dependencies, self.actuation)
        running = owner_state != "stopped"
        strategy = self._strategy(module, slots, changed_settings, old, new) if changed else "no_change"
        if changed and engine_settings is not None and engine_settings.revision != revisions["engine"]:
            strategy = "rebuild"
        if changed and (not running or module in ("acquisition", "processing")
                        and not self.engine.is_module_running(module)):
            strategy = "select_on_start"
        if (running and module in ENGINE_MODULES and not self.engine.is_module_running(module)
                and applied.get(module) != candidate.revision):
            strategy = "select_on_start"
        expected = {key: revisions[key] for key in SECTIONS if key in dependencies}
        errors = []
        try:
            self._validate_runtime(combined, candidates, strategy)
        except (ValueError, KeyError) as exc:
            errors.append(str(exc))
        if running and any(applied.get(key) != revision for key, revision in expected.items()
                           if revision is not None and (key in ("engine", *OUTPUT_MODULES) or self.engine.is_module_running(key))):
            errors.append("Applied and selected module revisions differ; reconcile the runtime before applying")
        projection = {"PLUGINS.bindings": [b.to_dict() for b in combined.bindings()]}
        plan = ConfigurationPlan(
            str(uuid4()), module, expected_revision, expected, targets,
            {key: applied.get(key) for key in expected} if applied is not None else None,
            generation, running, owner_state, strategy,
            tuple(slots), changed_settings, tuple(errors),
            self._signal_summary(projection) if module == "processing" else None,
        )
        return PlannedConfiguration(plan, candidates, engine_settings, monotonic(), restored_from)

    @staticmethod
    def _signal_summary(snapshot):
        try:
            value = processing_input(snapshot)
            if value is None:
                return None
            outputs = value.to_dict()["outputs"]
        except (ValueError, TypeError):
            return "Invalid channel mapping; correct the validation errors before applying"
        descriptions = []
        for item in outputs:
            source = item.get("source_channel_id")
            if source is None:
                source = f"row {item['source_channel_index'] + 1}"
            description = item["name"] if item["name"] == source else f"{source} → {item['name']}"
            if item.get("signal_type"):
                description += f" ({item['signal_type']})"
            descriptions.append(description)
        return "Channels: " + (", ".join(descriptions) or "all source channels")

    def resolve_plan(self, plan_id: str) -> PlannedConfiguration:
        with self._lock:
            stored = self._plans.get(plan_id)
        if stored is None or monotonic() - stored.created_at > self._PLAN_TTL_S:
            raise ProfileRevisionConflict("Configuration plan expired; create a new plan")
        plan = stored.plan
        if plan.errors:
            raise PluginSchemaError("; ".join(plan.errors))
        current = self.profiles.selected_configuration(set(plan.expected_revisions) - {"engine"})
        revisions = current.revisions()
        if (any(revisions[k] != v for k, v in plan.expected_revisions.items())
                or not plan_matches(plan, self.engine, self.stimulation, self.actuation)):
            raise ProfileRevisionConflict("Runtime or module configuration changed; create a new plan")
        self._validate_runtime(stored.activation_set(current), stored.candidates, plan.strategy)
        if (plan.running and plan.module in ("acquisition", "processing") and plan.strategy != "no_change"
                and self.engine.is_module_running(plan.module) == (plan.strategy == "select_on_start")):
            raise ProfileRevisionConflict("Module state changed; create a new plan")
        return deepcopy(stored)

    def _validate_runtime(self, activation_set, candidates, strategy):
        if not set(candidates).intersection(OUTPUT_MODULES) and not self.engine.is_engine_ready and self.engine.foundation_requires_cleanup:
            raise PluginSchemaError("The previous engine still owns resources; stop it before selecting configuration")
        validate_external_peers(activation_set, candidates, strategy, self.stimulation, self.actuation)
        usage = getattr(self.executor, "active_kinds", None)
        active_kinds = usage(activation_set) if callable(usage) else None
        modules = activation_set.modules if strategy == "rebuild" and not candidates else candidates
        for candidate in modules.values():
            if candidate is not None:
                self.profiles.validate_module(candidate, active_kinds=active_kinds)
        if (("acquisition" in candidates or strategy == "rebuild" and not candidates)
                and self.engine.is_module_running("acquisition")
                and not any(binding.slot == "acquisition.source" for binding in activation_set.bindings())):
            raise PluginSchemaError("The running Acquisition module requires acquisition.source")

    def operation(self, operation_id: str):
        with self._lock:
            if operation_id not in self._operations:
                raise KeyError(operation_id)
            return deepcopy(self._operations[operation_id])

    @staticmethod
    def _validate_operation_id(operation_id):
        try:
            if str(UUID(operation_id)) != operation_id:
                raise ValueError
        except (ValueError, AttributeError) as exc:
            raise PluginSchemaError("operation_id must be a canonical UUID") from exc

    def notify_section_changed(self, section: str) -> None:
        with self._lock:
            if section in self._revision_epochs:
                self._revision_epochs[section] += 1

    def _begin_write_locked(self, sections) -> tuple[str, ...]:
        tracked = tuple(section for section in sections if section in self._active_writes)
        for section in tracked:
            self._active_writes[section] += 1
        return tracked

    def _end_write_locked(self, sections, *, bump_epoch: bool = True) -> None:
        for section in sections:
            if section in self._active_writes:
                self._active_writes[section] -= 1
                if bump_epoch:
                    self._revision_epochs[section] += 1

    def _finish_write(self, sections) -> None:
        if sections:
            with self._lock:
                self._end_write_locked(sections)

    def _sections_conflicted_locked(self, expected_revisions, snapshot_epochs) -> bool:
        return any(
            self._active_writes.get(section, 0) > 0
            or self._revision_epochs.get(section) != snapshot_epochs.get(section)
            for section in expected_revisions
        )

    def _existing_operation_locked(self, plan_id: str, operation_id: str):
        if operation_id not in self._operations:
            return None
        operation = self._operations[operation_id]
        if operation["plan_id"] != plan_id:
            raise ProfileRevisionConflict("Operation ID was already used for a different plan")
        return deepcopy(operation)

    def _recheck_plan_runtime(self, plan: ConfigurationPlan) -> None:
        if not plan_matches(plan, self.engine, self.stimulation, self.actuation):
            raise ProfileRevisionConflict("Runtime or module configuration changed; create a new plan")
        if plan.module not in OUTPUT_MODULES and not plan.running and self.engine.foundation_requires_cleanup:
            raise ProfileRevisionConflict(
                "The previous engine still owns resources; stop it before selecting configuration"
            )
        if (plan.running and plan.module in ("acquisition", "processing") and plan.strategy != "no_change"
                and self.engine.is_module_running(plan.module) == (plan.strategy == "select_on_start")):
            raise ProfileRevisionConflict("Module state changed; create a new plan")

    def _existing_current_operation_locked(self, operation_id: str, request):
        if operation_id not in self._operations:
            return False, None
        if self._current_requests.get(operation_id) != request:
            raise ProfileRevisionConflict("Operation ID was already used for a different request")
        return True, self._tasks.get(operation_id)

    async def execute_current(self, module, action, *, operation_id, configuration):
        """Apply the submitted values and finish their action under one owner."""
        if module not in MODULES or action != ("connect" if module == "acquisition" else "start"):
            raise PluginSchemaError("Unsupported current configuration action")
        self._validate_operation_id(operation_id)
        request = module, action, deepcopy(configuration)
        with self._lock:
            already_recorded, existing_task = self._existing_current_operation_locked(operation_id, request)
        if already_recorded:
            if existing_task is not None:
                await asyncio.shield(existing_task)
            return self.operation(operation_id)
        engine_missing = False
        engine_epoch: int | None = None
        module_epoch: int | None = None
        if module not in OUTPUT_MODULES and self.engine.is_engine_ready:
            engine_epoch = self._admission.quarantine_epoch("engine")
            module_epoch = self._admission.quarantine_epoch(module)
            try:
                engine_missing = (await asyncio.to_thread(self.profiles.get_engine)) is None
            except Exception:
                with self._lock:
                    already_recorded, existing_task = self._existing_current_operation_locked(operation_id, request)
                if already_recorded:
                    if existing_task is not None:
                        await asyncio.shield(existing_task)
                    return self.operation(operation_id)
                raise
        with self.reference_guard(), self._lock:
            already_recorded, task = self._existing_current_operation_locked(operation_id, request)
            if not already_recorded:
                if (engine_epoch is not None and (
                    not self.engine.is_engine_ready
                    or self._admission.quarantine_epoch("engine") != engine_epoch
                    or self._admission.quarantine_epoch(module) != module_epoch
                )):
                    raise ProfileRevisionConflict("Runtime state changed; retry the current action")
                if self.executor is None:
                    raise RuntimeError("Runtime configuration executor is unavailable")
                if self._admission.requires_recovery(module):
                    raise ProfileRevisionConflict("Resolve or stop the uncertain runtime module before starting")
                start_foundation = module in ("acquisition", "processing") and not self.engine.is_engine_ready
                scopes = ENGINE_MODULES if (start_foundation or engine_missing) else (module,)
                reservation = self._admission.reserve_transition(scopes, recovery=start_foundation)
                self._current_requests[operation_id] = request
                self._operations[operation_id] = dict(
                    operation_id=operation_id, plan_id=operation_id, module=module,
                    affected_modules=list(scopes), target_revisions={}, status="queued", stage="queued",
                    error=None, rolled_back=False, result=None,
                )
                self._active_operations[module] = operation_id
                self._pending_packages[operation_id] = scopes, {"PLUGINS.bindings": []}
                try:
                    task = asyncio.create_task(self._execute_current(operation_id, module, action, request[2], scopes, reservation))
                    self._tasks[operation_id] = task
                except BaseException:
                    self._admission.release_reservation(reservation)
                    self._operations.pop(operation_id)
                    self._current_requests.pop(operation_id)
                    self._active_operations.pop(module)
                    self._pending_packages.pop(operation_id)
                    raise
                self._trim_operations()
                self._notify_state_changed()
        if task is not None:
            await asyncio.shield(task)
        return self.operation(operation_id)

    async def _execute_current(self, operation_id, module, action, configuration, scopes, reservation):
        operation = self._operations[operation_id]
        write_sections: tuple[str, ...] = ()
        def progress(stage):
            with self._lock:
                operation.update(status="applying", stage=stage)
            self._notify_state_changed()
        try:
            with self._admission.transition(scopes, reservation=reservation):
                try:
                    progress("validating")

                    def _validate_current():
                        candidate = self.profiles.propose(module, configuration["bindings"], settings=configuration["settings"])
                        previous = self.profiles.get_module(module)
                        if (previous.revision if previous else None) != configuration["expected_revision"]:
                            raise ProfileRevisionConflict("The module configuration changed; reload before starting")
                        kinds = MODULE_KINDS[module] if candidate.settings.get(f"{module.upper()}.auto_spawn", True) else set()
                        self.profiles.validate_module(candidate, active_kinds=kinds)
                        required = {"acquisition": {"acquisition.source"},
                                    "processing": {"processing.decoder", "processing.epoch_detector"},
                                    "stimulation": {"stimulation.paradigm"}, "actuation": {"actuation.effector"}}[module]
                        if required - {binding.slot for binding in candidate.bindings}:
                            raise PluginSchemaError("Missing required selections: " + ", ".join(sorted(required)))
                        return candidate, previous, kinds

                    candidate, previous, kinds = await asyncio.to_thread(_validate_current)
                    if module == "acquisition":
                        status = self.executor.acquisition_status()
                        if status.connected or status.streaming:
                            raise ProfileRevisionConflict("Stop reading and disconnect before connecting the source")
                        if (previous is None or previous.revision != candidate.revision) and self.engine.is_module_running(module):
                            await self.engine.stop_module_for_configuration(module)
                    stored = await asyncio.to_thread(self._prepare, module, candidate, configuration["expected_revision"])
                    if stored.plan.errors:
                        raise PluginSchemaError("; ".join(stored.plan.errors))
                    if not self._admission.owns(operation_scopes(stored)):
                        raise ProfileRevisionConflict("Runtime scope changed; retry the current action")

                    planned_writes = tuple(stored.plan.target_revisions) if stored.plan.strategy != "no_change" else ()

                    def _pin_candidate():
                        nonlocal write_sections
                        with self.reference_guard():
                            self.profiles.validate_module(candidate, active_kinds=kinds)
                            with self._lock:
                                operation.update(plan_id=stored.plan.plan_id, target_revisions=stored.plan.target_revisions)
                                self._pending_packages[operation_id] = scopes, {
                                    "PLUGINS.bindings": [binding.to_dict() for binding in candidate.bindings],
                                }
                                write_sections = self._begin_write_locked(planned_writes)

                    await asyncio.to_thread(_pin_candidate)
                    try:
                        result = await self.executor.execute(stored, progress, operation_id=operation_id)
                    finally:
                        self._finish_write(write_sections)
                        write_sections = ()
                    with self._lock:
                        operation["result"] = {**result, "configuration_applied": True}
                    progress(action)
                    outcome = await self.executor.execute_current_action(stored, action)
                    with self._lock:
                        operation["result"]["action"] = outcome
                except (CommandTimeoutError, CommandDeliveryError) as exc:
                    if isinstance(exc, CommandTimeoutError) or exc.execution_unknown:
                        self._admission.quarantine(str(exc), module)
                    raise
            if module in ("acquisition", "processing"):
                await self.executor.prepare_processing()
        except BaseException as exc:
            with self._lock:
                operation.update(status="recovery_required" if self._admission.requires_recovery(module)
                                 or getattr(exc, "recovery_required", False) else "failed",
                                 error=str(exc), rolled_back=getattr(exc, "rolled_back", False))
        else:
            with self._lock:
                operation.update(status="succeeded", stage="complete")
        finally:
            self._finish_write(write_sections)
            write_sections = ()
            with self._lock:
                self._tasks.pop(operation_id, None)
                if operation["status"] != "recovery_required":
                    self._pending_packages.pop(operation_id, None)
            self._notify_state_changed()

    def _trim_operations(self):
        for identifier in tuple(self._operations):
            if len(self._operations) <= 32:
                break
            if identifier not in self._active_operations.values() and identifier not in self._tasks:
                self._operations.pop(identifier)
                self._current_requests.pop(identifier, None)

    def _enqueue_plan_locked(self, plan_id: str, operation_id: str, stored: PlannedConfiguration):
        scopes = operation_scopes(stored)
        if self._admission.requires_recovery(scopes):
            raise ProfileRevisionConflict("Resolve or stop the uncertain runtime modules before applying again")
        if self.executor is None:
            raise RuntimeError("Runtime configuration executor is unavailable")
        reservation = self._admission.reserve_transition(scopes)
        write_sections = self._begin_write_locked(
            stored.plan.target_revisions if stored.plan.strategy != "no_change" else ()
        )
        operation = dict(operation_id=operation_id, plan_id=plan_id,
                         module=stored.plan.module, affected_modules=list(scopes),
                         target_revisions=stored.plan.target_revisions, status="queued", stage="queued",
                         error=None, rolled_back=False, result=None)
        self._operations[operation_id] = operation
        self._active_operations[stored.plan.module] = operation_id
        self._pending_packages[operation_id] = scopes, {
            "PLUGINS.bindings": [binding.to_dict() for candidate in stored.candidates.values()
                                 for binding in candidate.bindings],
        }
        self._trim_operations()
        try:
            self._tasks[operation_id] = asyncio.create_task(
                self._execute(operation_id, stored, reservation, write_sections)
            )
        except BaseException:
            self._end_write_locked(write_sections, bump_epoch=False)
            self._admission.release_reservation(reservation)
            self._operations.pop(operation_id)
            self._active_operations.pop(stored.plan.module)
            self._pending_packages.pop(operation_id)
            raise
        self._notify_state_changed()
        return deepcopy(operation)

    def submit(self, plan_id: str, operation_id: str):
        self._validate_operation_id(operation_id)
        with self.reference_guard(), self._lock:
            existing = self._existing_operation_locked(plan_id, operation_id)
            if existing is not None:
                return existing
            stored = self.resolve_plan(plan_id)
            return self._enqueue_plan_locked(plan_id, operation_id, stored)

    async def submit_async(self, plan_id: str, operation_id: str):
        self._validate_operation_id(operation_id)
        with self._lock:
            existing = self._existing_operation_locked(plan_id, operation_id)
            if existing is not None:
                return existing
            revision_epochs = dict(self._revision_epochs)
            planned = self._plans.get(plan_id)
            candidate_packages = (
                tuple(dict.fromkeys(
                    (binding.selection.package_id, binding.selection.version)
                    for candidate in planned.candidates.values()
                    for binding in candidate.bindings
                ))
                if planned is not None else ()
            )
        pkg_epochs = (
            tuple(self._package_epoch(package_id, version) for package_id, version in candidate_packages)
            if self._package_epoch is not None and candidate_packages else ()
        )
        try:
            stored = await asyncio.to_thread(self.resolve_plan, plan_id)
        except Exception:
            with self._lock:
                existing = self._existing_operation_locked(plan_id, operation_id)
                if existing is not None:
                    return existing
            raise
        with self.reference_guard(), self._lock:
            existing = self._existing_operation_locked(plan_id, operation_id)
            if existing is not None:
                return existing
            current_plan = self._plans.get(plan_id)
            if (current_plan is None
                    or monotonic() - current_plan.created_at > self._PLAN_TTL_S
                    or self._sections_conflicted_locked(stored.plan.expected_revisions, revision_epochs)
                    or (
                        self._package_epoch is not None
                        and candidate_packages
                        and tuple(self._package_epoch(package_id, version) for package_id, version in candidate_packages)
                        != pkg_epochs
                    )):
                raise ProfileRevisionConflict("Runtime or module configuration changed; create a new plan")
            scopes = operation_scopes(stored)
            if self._admission.requires_recovery(scopes):
                raise ProfileRevisionConflict("Resolve or stop the uncertain runtime modules before applying again")
            if self._admission.has_foreign_stop_or_transition(scopes):
                raise ProfileRevisionConflict("Runtime transition already in progress; retry applying the plan")
            self._recheck_plan_runtime(stored.plan)
            return self._enqueue_plan_locked(plan_id, operation_id, stored)

    async def _execute(self, operation_id, stored, reservation, write_sections: tuple[str, ...] = ()):
        operation = self._operations[operation_id]

        def progress(stage):
            with self._lock:
                operation.update(status="applying", stage=stage)
            self._notify_state_changed()

        try:
            with self._admission.transition(operation_scopes(stored), reservation=reservation):
                progress("validating")
                try:
                    result = await self.executor.execute(stored, progress, operation_id=operation_id)
                finally:
                    self._finish_write(write_sections)
                    write_sections = ()
        except BaseException as exc:
            with self._lock:
                operation.update(
                    status="recovery_required" if getattr(exc, "recovery_required", False) else "failed",
                    error=str(exc), rolled_back=getattr(exc, "rolled_back", False),
                )
        else:
            with self._lock:
                operation.update(status="succeeded", stage="complete", result=result)
        finally:
            self._finish_write(write_sections)
            write_sections = ()
            with self._lock:
                self._tasks.pop(operation_id, None)
                if operation["status"] != "recovery_required":
                    self._pending_packages.pop(operation_id, None)
            self._notify_state_changed()

    async def wait_for_idle(self):
        """Shutdown waits for the owned operation; HTTP disconnect never cancels it."""
        while True:
            with self._lock:
                tasks = tuple(self._tasks.values())
            if not tasks:
                return
            await asyncio.shield(asyncio.gather(*tasks))

    @staticmethod
    def _binding_values(binding):
        if binding is None:
            return None
        return (binding.kind, binding.selection, binding.parameters, binding.configuration_version,
                binding.processing_input, binding.target_mapping)

    def _strategy(self, module, slots, settings, old, new):
        if module in ("engine", "acquisition"):
            return "rebuild"
        if module in ("stimulation", "actuation"):
            return "module"
        if settings or "processing.epoch_detector" in slots:
            return "rebuild"
        if (getattr(old.get("processing.decoder"), "processing_input", None)
                != getattr(new.get("processing.decoder"), "processing_input", None)):
            return "rebuild"
        if list(old) != list(new):
            return "module"
        for slot in slots:
            previous, following = old.get(slot), new.get(slot)
            if previous is None or following is None or previous.selection != following.selection:
                return "module"
            if previous.configuration_version != following.configuration_version:
                return "module"
            properties = (self.profiles.get_plugin_configuration(following.kind, following.selection).schema or {}).get("properties", {})
            for key in previous.parameters.keys() | following.parameters.keys():
                if previous.parameters.get(key) != following.parameters.get(key):
                    if properties.get(key, {}).get("x-apply") != "trial":
                        return "module"
        return "trial_boundary"
