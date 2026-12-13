/** Module configurations used by console tests; runtime APIs always receive separate sections. */
import React from "react";

export function elements(tree) {
  if (Array.isArray(tree)) return tree.flatMap(elements);
  return React.isValidElement(tree) ? [tree, ...elements(tree.props.children)] : [];
}

export function text(tree) {
  if (Array.isArray(tree)) return tree.map(text).join("");
  if (React.isValidElement(tree)) return text(tree.props.children);
  return tree == null || typeof tree === "boolean" ? "" : String(tree);
}

export const moduleNames = ["acquisition", "processing", "stimulation", "actuation"];
export const revisionMap = (revision) => ({
  ...Object.fromEntries(moduleNames.map((module) => [module, revision ?? null])),
  engine: revision ? "engine-revision" : null,
});
export function moduleConfiguration({ revision, bindings = [], settings = {}, revisions = revisionMap(revision) } = {}) {
  return {
    modules: Object.fromEntries(moduleNames.map((module) => [module, {
      module, revision: revisions[module],
      bindings: bindings.filter((binding) => binding.slot.startsWith(`${module}.`)),
      settings: Object.fromEntries(Object.entries(settings).filter(([key]) => key.startsWith(`${module.toUpperCase()}.`)
        || module === "processing" && key === "ALGORITHM.baseline_duration")),
    }])),
    engine: { revision: revisions.engine, settings: {} },
  };
}

/** Scoped controller stubs for presentation tests. Real command tests use the hooks. */
export function runtimeController(value = {}) {
  return { status: { operations: {}, recovery: {}, accepted: {}, applied: null },
    async execute(module, configuration, send, onApplied) {
      const operation = await send({ operation_id: crypto.randomUUID(), configuration });
      if (operation?.result?.configuration_applied) onApplied?.(operation);
      return operation;
    },
    ...value,
    state(module) {
      const operation = this.status?.operations?.[module] ?? this.operation ?? null;
      const scoped = this.scopes?.[module] ?? {};
      return { operation, blocked: false, inProgress: false, uncertain: false, reviewing: false, submitting: false,
        recoveryRequired: false, requestError: null, ...this, ...scoped,
        ownUncertain: scoped.uncertain ?? this.uncertain ?? false,
        recoveryError: this.status?.recovery?.[module] ?? (this.recoveryRequired ? "Recovery required" : undefined) };
    },
  };
}

export function projectedRuntimeFixture({
  instanceId = "test-instance",
  revision = 1,
  engine = { running: false, acquisition_alive: false, processor_alive: false, stimulation_connected: false, actuation_connected: false },
  acquisition = { connected: false, streaming: false, connection_id: null },
  stimulation = { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, paradigm: null },
  actuation = { active: false, process_alive: false, connected: false, engine_linked: false, engine_connected: false, effector: null, last_fault: null, last_state: null },
  runtime = { running: false, generation: null, accepted: {}, applied: null, operations: {}, recovery: {}, errors: {} },
  signal = null,
  error = null,
  onRefresh = null,
} = {}) {
  let snapshot = {
    instance_id: instanceId,
    revision,
    engine,
    acquisition,
    stimulation,
    actuation,
    runtime,
    signal,
  };
  let currentError = error;
  let refreshCount = 0;
  let observationSequence = 0;
  let currentObservationSeq = 0;

  const markWriteStart = () => ++observationSequence;
  const setSnapshot = (next) => {
    snapshot = typeof next === "function"
      ? next(snapshot)
      : { ...snapshot, ...next, revision: next?.revision ?? (snapshot?.revision ?? 0) + 1 };
    currentObservationSeq = ++observationSequence;
    return snapshot;
  };
  const setError = (next) => {
    currentError = next;
  };
  const refreshSnapshot = async () => {
    refreshCount += 1;
    const startedSeq = ++observationSequence;
    if (onRefresh) {
      try {
        const result = await onRefresh(snapshot);
        if (result === null) return null;
        if (result && typeof result === "object") {
          snapshot = {
            ...snapshot,
            ...result,
            revision: result.revision ?? (snapshot?.revision ?? 0) + 1,
          };
          currentObservationSeq = startedSeq;
          currentError = null;
        }
      } catch (cause) {
        currentError = cause instanceof Error ? cause : new Error(String(cause));
        return null;
      }
    } else if (startedSeq > currentObservationSeq) {
      currentObservationSeq = startedSeq;
    }
    return snapshot;
  };

  const view = () => {
    const rev = snapshot?.revision ?? 0;
    const err = currentError;
    const outputs = {
      stimulation: { data: snapshot?.stimulation ?? null, error: err, revision: rev, refresh: async () => (await refreshSnapshot())?.stimulation ?? null },
      actuation: { data: snapshot?.actuation ?? null, error: err, revision: rev, refresh: async () => (await refreshSnapshot())?.actuation ?? null },
      signal: { data: snapshot?.signal ?? null, error: err, revision: rev, refresh: async () => (await refreshSnapshot())?.signal ?? null },
    };
    return {
      engine: { data: snapshot?.engine ?? null, error: err, revision: rev, refresh: async () => (await refreshSnapshot())?.engine ?? null },
      runtime: {
        status: snapshot?.runtime ?? null,
        error: err ? err.message : null,
        refresh: async () => (await refreshSnapshot())?.runtime ?? null,
        observationSeq: currentObservationSeq,
        markWriteStart,
      },
      acquisition: { data: snapshot?.acquisition ?? null, error: err, revision: rev, refresh: async () => (await refreshSnapshot())?.acquisition ?? null },
      outputs,
      liveTelemetry: {
        actuationFault: null,
        actuationState: null,
        refreshSnapshot,
        projected: outputs,
      },
      feed: {
        connection: "open",
        generation: snapshot?.runtime?.generation ?? null,
        trials: [],
        acks: [],
        stimulationStatus: snapshot?.stimulation ?? null,
        runtimeSnapshot: snapshot,
        runtimeObservationSeq: currentObservationSeq,
        runtimeError: err,
        instanceVersion: 0,
        refreshRuntimeSnapshot: refreshSnapshot,
        markRuntimeWriteStart: markWriteStart,
        actuationFault: null,
        actuationState: null,
        error: null,
      },
    };
  };

  return {
    get snapshot() { return snapshot; },
    get error() { return currentError; },
    get refreshCount() { return refreshCount; },
    resetRefreshCount() { refreshCount = 0; },
    markWriteStart,
    setSnapshot,
    setError,
    refreshSnapshot,
    view,
  };
}

export function currentController(activation, value = {}) {
  const selected = activation?.modules ? activation : moduleConfiguration(activation ?? {});
  return { entries: {}, filterOrder: [], settings: Object.fromEntries(moduleNames.map((module) => [module, selected.modules[module].settings])), acknowledge: () => {}, setSetting: () => {},
    get(slot) { return this.entries[slot]; },
    set(slot, entry) { this.entries[slot] = entry; },
    hasChanges: () => false, validationError: () => null,
    request: (module) => ({ expected_revision: selected.modules[module].revision,
      settings: selected.modules[module].settings, bindings: selected.modules[module].bindings }),
    ...value, modules: Object.fromEntries(moduleNames.map((module) => [module, {
      activation: selected.modules[module], ready: value.ready ?? true, error: value.error ?? null,
      ...value.modules?.[module],
    }])) };
}
