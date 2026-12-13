/** Own command continuations and feedback independently of the visible page. */
import { useEffect, useRef, useState } from "react";
import { api, ApiError, type AcquisitionStatus, type ActuationStatus, type EngineStatus, type RuntimeSnapshot, type StimulationStatus } from "../api/client";
import type { ActuationFaultMessage, ActuationStateMessage } from "../api/ws-types";
import type { RuntimeStatus, StartReadingRequest } from "../api/runtime-config";
import type { SignalConfiguration } from "../api/signal-config";
import { useI18n, type TranslationKey } from "../i18n";
import { useProjectedStatus, type ProjectedStatus, type ProjectedStatusController } from "./usePoll";
import type { AcquisitionController } from "./useAcquisition";
import { currentBindings, type CurrentConfigurationController } from "./useCurrentConfiguration";
import { sharesRuntimeScope, type ConfigurationSection, type RuntimeConfiguration } from "./useRuntimeConfiguration";
import type { ConfigurationModule } from "../api/plugin-config";
import { runtimeBlockReason } from "../features/session/RuntimeConfiguration";
import {
  deriveModuleState,
  isIndependentModule,
  moduleActivity,
  recordingPathMissing,
  signalReadinessMatches,
} from "../domain/module-state";

export { recordingPathMissing };

export type RuntimeActionRefreshed = {
  engine?: EngineStatus | null;
  runtime?: RuntimeStatus | null;
  acquisition?: AcquisitionStatus | null;
  stimulation?: StimulationStatus | null;
  actuation?: ActuationStatus | null;
  signal?: SignalConfiguration | null;
};

export type RuntimeActionResult<T = unknown> = {
  ok: boolean;
  error: string | null;
  value?: T;
  refreshed?: RuntimeActionRefreshed;
};

type ActionName = "start" | "stop" | "connectCurrent" | "launch" | "stopStim" | "trigger" | "readCurrent" | "stopRead" | "startProcessing" | "stopProcessing" | "startActuation" | "stopActuation";
type ActionState = { pending: boolean; error: string | null };
const actionModules: Record<ActionName, ConfigurationSection> = {
  start: "engine", stop: "engine", connectCurrent: "acquisition", launch: "stimulation", stopStim: "stimulation", trigger: "stimulation",
  readCurrent: "acquisition", stopRead: "acquisition", startProcessing: "processing", stopProcessing: "processing", startActuation: "actuation", stopActuation: "actuation",
};

export interface LiveOutputTelemetry {
  actuationFault?: ActuationFaultMessage | null;
  actuationState?: ActuationStateMessage | null;
  refreshSnapshot: () => Promise<RuntimeSnapshot | null>;
  projected: {
    stimulation: ProjectedStatus<StimulationStatus>;
    actuation: ProjectedStatus<ActuationStatus>;
    signal: ProjectedStatus<SignalConfiguration>;
  };
}

export function useRuntimeControls(
  runtime: RuntimeConfiguration,
  current: CurrentConfigurationController,
  acquisition: AcquisitionController,
  engine: ProjectedStatusController<EngineStatus>,
  telemetry: LiveOutputTelemetry,
) {
  const { t } = useI18n();
  const telemetryRef = useRef(telemetry);
  telemetryRef.current = telemetry;
  const stimulation = useProjectedStatus(telemetry.projected.stimulation);
  const actuation = useProjectedStatus(telemetry.projected.actuation);
  const signal = useProjectedStatus(telemetry.projected.signal);
  const liveActuationFault = telemetry.actuationFault ?? null;
  const liveActuationState = telemetry.actuationState ?? null;
  useEffect(() => {
    if (!liveActuationFault) return;
    actuation.seed?.((previous) => {
      const fault = {
        code: liveActuationFault.code,
        source: liveActuationFault.source,
        command_id: liveActuationFault.command_id,
        target_id: liveActuationFault.target_id,
        message: liveActuationFault.message,
        quarantined: liveActuationFault.quarantined,
        session: liveActuationFault.session,
        received_at: liveActuationFault.received_at,
      };
      if (!previous) return previous;
      return {
        ...previous,
        ...(liveActuationFault.quarantined ? { active: false, engine_linked: false } : {}),
        last_fault: fault,
      };
    });
    if (liveActuationFault.quarantined) void runtime.refresh();
  }, [liveActuationFault]);
  useEffect(() => {
    if (!liveActuationState) return;
    actuation.seed?.((previous) => (previous ? { ...previous, last_state: liveActuationState.state } : previous));
  }, [liveActuationState]);
  const engineRef = useRef(engine.data);
  engineRef.current = engine.data;
  const acquisitionRef = useRef(acquisition.data);
  acquisitionRef.current = acquisition.data;
  const runtimeStatusRef = useRef(runtime.status);
  runtimeStatusRef.current = runtime.status;
  const aliveRef = useRef(true);
  useEffect(() => {
    aliveRef.current = true;
    return () => { aliveRef.current = false; };
  }, []);
  const acquisitionEpochRef = useRef(0);
  const observingPreDisconnectRef = useRef(false);
  const sawProcessingBeforeDisconnectRef = useRef(false);
  const awaitingPostConnectRef = useRef(false);
  if (observingPreDisconnectRef.current && moduleActivity("processing", { engine: engine.data }).active) {
    sawProcessingBeforeDisconnectRef.current = true;
  }
  if (awaitingPostConnectRef.current && (acquisition.pending || acquisition.data?.streaming)) {
    acquisitionEpochRef.current += 1;
  }
  const [actions, setActions] = useState<Partial<Record<ActionName, ActionState>>>({});
  const values = useRef(actions);
  const [restarting, setRestarting] = useState<Partial<Record<ConfigurationModule, boolean>>>({});
  const restartingRef = useRef(restarting);
  const [reconnectPause, setReconnectPause] = useState<{
    reason: string;
    connectionId: string | null;
    previousConnectionId: string | null;
    generation: string | null;
  } | null>(null);
  const boundPauseRef = useRef<{ pause: NonNullable<typeof reconnectPause>; connectionId: string } | null>(null);
  const invalidatedPauseRef = useRef<typeof reconnectPause>(null);
  if (
    reconnectPause
    && !restartingRef.current.acquisition
    && (acquisition.disconnect.pending || acquisition.connect.pending || acquisition.read.pending)
  ) {
    invalidatedPauseRef.current = reconnectPause;
  }
  const observedConnectionId = acquisition.data?.connected ? acquisition.data.connection_id ?? null : null;
  if (
    reconnectPause
    && invalidatedPauseRef.current !== reconnectPause
    && reconnectPause.connectionId === null
    && observedConnectionId
    && observedConnectionId !== reconnectPause.previousConnectionId
    && (reconnectPause.generation === null || runtime.status?.generation === reconnectPause.generation)
    && boundPauseRef.current?.pause !== reconnectPause
  ) {
    boundPauseRef.current = { pause: reconnectPause, connectionId: observedConnectionId };
  }
  useEffect(() => {
    if (!reconnectPause) return;
    if (invalidatedPauseRef.current === reconnectPause) {
      setReconnectPause((currentPause) => (currentPause === reconnectPause ? null : currentPause));
      return;
    }
    if (reconnectPause.connectionId === null && boundPauseRef.current?.pause === reconnectPause) {
      const boundId = boundPauseRef.current.connectionId;
      setReconnectPause((currentPause) => (
        currentPause === reconnectPause ? { ...currentPause, connectionId: boundId } : currentPause
      ));
    }
  }, [reconnectPause, observedConnectionId, acquisition.disconnect.pending, acquisition.connect.pending, acquisition.read.pending]);
  const [notices, setNotices] = useState<Partial<Record<ConfigurationModule, TranslationKey>>>({});
  useEffect(() => {
    setNotices((previous) => ({ stimulation: previous.stimulation, actuation: previous.actuation }));
    setReconnectPause(null);
  }, [runtime.status?.generation]);
  const update = (name: ActionName, value: ActionState) => {
    values.current = { ...values.current, [name]: value }; setActions(values.current);
  };
  const pending = (module: ConfigurationSection) => Object.entries(values.current).some(([name, state]) =>
    state.pending && sharesRuntimeScope(module, actionModules[name as ActionName]))
    || ((module === "engine" || module === "acquisition") && acquisition.pending);
  const run = async <R,>(name: ActionName, action: () => Promise<R>, stop = false): Promise<RuntimeActionResult<R>> => {
    const module = actionModules[name];
    if (values.current[name]?.pending || !stop && pending(module)) return { ok: false, error: null };
    if (sharesRuntimeScope("engine", module)) {
      acquisitionEpochRef.current += 1;
      if (name === "connectCurrent" || name === "readCurrent" || name === "start" || name === "stop" || name === "startProcessing") {
        setReconnectPause(null);
      }
    }
    update(name, { pending: true, error: null });
    let outcome: RuntimeActionResult<R> = { ok: false, error: null };
    const refreshed: RuntimeActionRefreshed = {};
    try {
      const value = await action();
      outcome = { ok: true, error: null, value };
    } catch (cause) {
      const message = cause instanceof ApiError ? `[${cause.code}] ${cause.message}` : cause instanceof Error ? cause.message : String(cause);
      update(name, { pending: true, error: message });
      outcome = { ok: false, error: message };
    } finally {
      const snap = await telemetryRef.current.refreshSnapshot();
      if (snap) {
        Object.assign(refreshed, {
          engine: snap.engine ?? null,
          runtime: snap.runtime ?? null,
          acquisition: snap.acquisition ?? null,
          stimulation: snap.stimulation ?? null,
          actuation: snap.actuation ?? null,
          signal: snap.signal ?? null,
        });
      }
      update(name, { pending: false, error: values.current[name]?.error ?? null });
    }
    return { ...outcome, refreshed };
  };
  const startModule = async (module: Exclude<ConfigurationModule, "acquisition">) => {
    const configuration = current.request(module);
    const result = await runtime.execute(module, configuration,
      (body) => api.moduleStart(module, body),
      (operation) => current.acknowledge(module, configuration, operation.target_revisions[module]));
    if (result.status !== "succeeded") throw new Error(result.error ?? t("session.error.moduleFailed"));
    if (result.result?.action === "prepared" && module !== "processing") {
      setNotices((previous) => ({ ...previous, [module]: module === "stimulation" ? "run.externalPrepared" : "run.externalActuationPrepared" }));
    }
    return result;
  };
  const action = <A extends unknown[], R>(name: ActionName, fn: (...args: A) => Promise<R>, stop = false) => ({
    ...(actions[name] ?? { pending: false, error: null }), run: (...args: A) => run(name, () => fn(...args), stop),
  });
  const controls = { stimulation, actuation, signal, notices, pending,
    busy: pending("engine"),
    enginePending: !!actions.start?.pending || !!actions.stop?.pending,
    start: action("start", async () => api.engineStart()),
    stop: action("stop", async () => { await api.engineStop(); }, true),
    connectCurrent: action("connectCurrent", async () => {
      const res = await acquisition.connect.run(current.request("acquisition"));
      if (!res.ok) throw new Error(res.error ?? t("session.error.connectFailed"));
      return { revision: res.value ?? null, status: res.status ?? null };
    }),
    launch: action("launch", async () => {
      setNotices((previous) => ({ ...previous, stimulation: undefined }));
      if (runtime.status?.recovery?.stimulation) return api.modulePrepare("stimulation");
      return startModule("stimulation");
    }),
    stopStim: action("stopStim", async () => {
      setNotices((previous) => ({ ...previous, stimulation: undefined })); await api.moduleStop("stimulation");
    }, true),
    trigger: action("trigger", api.trialStart),
    readCurrent: action("readCurrent", async (override?: Partial<StartReadingRequest>) => {
      let expectedRevision = override?.expected_revision;
      if (!expectedRevision) {
        const accepted = current.modules.acquisition.activation;
        if (!accepted?.revision || current.hasChanges("acquisition", accepted)) throw new Error(t("run.reason.reconnectCurrentSource"));
        expectedRevision = accepted.revision;
      }
      const generation = override?.generation ?? runtime.status?.generation;
      const connectionId = override?.connection_id ?? acquisition.data?.connection_id;
      if (!generation || !connectionId) throw new Error(t("run.reason.notConnected"));
      const res = await acquisition.read.run({ expected_revision: expectedRevision, generation, connection_id: connectionId });
      if (!res.ok) throw new Error(res.error ?? t("session.error.moduleFailed"));
      return res.status ?? null;
    }),
    stopRead: action("stopRead", async () => {
      const res = await acquisition.stopRead.run();
      if (!res.ok) throw new Error(res.error ?? t("session.error.moduleFailed"));
      return res.status ?? null;
    }, true),
    startProcessing: action("startProcessing", () => startModule("processing")),
    stopProcessing: action("stopProcessing", async () => api.moduleStop("processing"), true),
    startActuation: action("startActuation", async () => {
      setNotices((previous) => ({ ...previous, actuation: undefined }));
      if (runtime.status?.recovery?.actuation) return api.modulePrepare("actuation");
      return startModule("actuation");
    }),
    stopActuation: action("stopActuation", async () => {
      setNotices((previous) => ({ ...previous, actuation: undefined })); await api.moduleStop("actuation");
    }, true),
  };

  const restartModule = async (name: ConfigurationModule): Promise<RuntimeActionResult> => {
    if (restartingRef.current[name]) return { ok: false, error: null };
    restartingRef.current = { ...restartingRef.current, [name]: true };
    setRestarting(restartingRef.current);
    try {
      if (name === "acquisition") {
        setReconnectPause(null);
        if (!values.current.readCurrent?.pending && values.current.readCurrent?.error) {
          update("readCurrent", { pending: false, error: null });
        }
        const wasReading = Boolean(acquisition.data?.streaming);
        const previousConnectionId = acquisition.data?.connection_id ?? null;
        observingPreDisconnectRef.current = true;
        sawProcessingBeforeDisconnectRef.current = moduleActivity("processing", { engine: engine.data }).active;
        if (wasReading) {
          const stopReadRes = await controls.stopRead.run();
          if (!stopReadRes.ok) return stopReadRes;
          if (moduleActivity("processing", { engine: stopReadRes.refreshed?.engine ?? engineRef.current }).active) {
            sawProcessingBeforeDisconnectRef.current = true;
          }
        }
        const discRes = await acquisition.disconnect.run(async () => {
          const preDisconnectSnap = await telemetryRef.current.refreshSnapshot();
          if (moduleActivity("processing", { engine: preDisconnectSnap?.engine }).active) {
            sawProcessingBeforeDisconnectRef.current = true;
          }
          return preDisconnectSnap?.acquisition ?? null;
        });
        if (moduleActivity("processing", { engine: engineRef.current }).active) {
          sawProcessingBeforeDisconnectRef.current = true;
        }
        observingPreDisconnectRef.current = false;
        if (!discRes.ok) return { ok: false, error: discRes.error };
        const connRes = await controls.connectCurrent.run();
        if (!connRes.ok) return connRes;
        if (wasReading) {
          const continuationEpoch = acquisitionEpochRef.current;
          const isSuperseded = () => !aliveRef.current || acquisitionEpochRef.current !== continuationEpoch;
          const connectedId = connRes.value?.status?.connection_id ?? null;
          const hasRefreshedSnapshot = Boolean(
            connRes.refreshed
            && "engine" in connRes.refreshed
            && "runtime" in connRes.refreshed
            && "acquisition" in connRes.refreshed
            && "signal" in connRes.refreshed,
          );
          const toRefreshed = (latest: RuntimeSnapshot): RuntimeActionRefreshed => ({
            engine: latest.engine ?? null,
            runtime: latest.runtime ?? null,
            acquisition: latest.acquisition ?? null,
            stimulation: latest.stimulation ?? null,
            actuation: latest.actuation ?? null,
            signal: latest.signal ?? null,
          });
          const fetchLatestSnapshot = async (): Promise<RuntimeActionRefreshed | null> => {
            awaitingPostConnectRef.current = true;
            try {
              const latest = await telemetryRef.current.refreshSnapshot();
              return latest ? toRefreshed(latest) : null;
            } catch {
              return null;
            } finally {
              awaitingPostConnectRef.current = false;
            }
          };
          let postSnap: RuntimeActionRefreshed | null = hasRefreshedSnapshot ? (connRes.refreshed ?? null) : null;
          if (
            !postSnap
            || (connectedId && postSnap.acquisition?.connection_id !== connectedId)
            || (previousConnectionId && postSnap.acquisition?.connection_id === previousConnectionId)
          ) {
            const latest = await fetchLatestSnapshot();
            if (latest) postSnap = latest;
          }
          if (isSuperseded()) return { ok: false, error: null };
          const pauseConnectionId = [
            connectedId,
            postSnap?.acquisition?.connection_id ?? null,
            acquisitionRef.current?.connection_id ?? null,
          ].find((id) => Boolean(id) && id !== previousConnectionId) ?? null;
          const pauseGeneration = postSnap?.runtime?.generation
            ?? connRes.refreshed?.runtime?.generation
            ?? runtimeStatusRef.current?.generation
            ?? null;
          const pauseWithReason = (reason: string, scopePause = true): RuntimeActionResult => {
            if (scopePause) {
              setReconnectPause({
                reason,
                connectionId: pauseConnectionId,
                previousConnectionId,
                generation: pauseGeneration,
              });
            }
            return { ok: false, error: reason, refreshed: postSnap ?? connRes.refreshed };
          };
          if (!postSnap || !postSnap.engine || !postSnap.runtime || !postSnap.acquisition) {
            return pauseWithReason(t("run.reason.reconnectInputNotReady"));
          }
          if (!postSnap.acquisition.connected) {
            return pauseWithReason(t("run.reason.notConnected"), false);
          }
          const connectionId = (connectedId && connectedId !== previousConnectionId ? connectedId : null)
            ?? postSnap.acquisition.connection_id
            ?? null;
          const connectionMatches = Boolean(
            postSnap.acquisition.connected
            && connectionId
            && (!connectedId || connectedId === previousConnectionId || postSnap.acquisition.connection_id === connectedId)
            && postSnap.acquisition.connection_id === connectionId
            && (!previousConnectionId || connectionId !== previousConnectionId),
          );
          if (postSnap.acquisition.streaming && connectionMatches) {
            return { ok: true, error: null, refreshed: postSnap };
          }
          const requireReadiness = sawProcessingBeforeDisconnectRef.current
            || moduleActivity("processing", { engine: postSnap.engine }).active;
          if (!requireReadiness) {
            if (!connectionMatches) {
              return pauseWithReason(t("run.reason.reconnectInputNotReady"));
            }
            const expectedRevision = connRes.value?.revision
              ?? postSnap.runtime.applied?.acquisition
              ?? current.modules.acquisition.activation?.revision
              ?? undefined;
            const generation = postSnap.runtime.generation ?? runtimeStatusRef.current?.generation ?? undefined;
            return await controls.readCurrent.run({
              expected_revision: expectedRevision,
              generation,
              connection_id: connectionId!,
            });
          }
          if (!moduleActivity("processing", { engine: postSnap.engine }).active) {
            return pauseWithReason(t("run.reason.reconnectProcessingStopped"));
          }
          const generation = postSnap.runtime.generation ?? null;
          const targetedAcqRevision = connRes.value?.revision ?? null;
          const appliedAcqRevision = postSnap.runtime.applied?.acquisition ?? null;
          const appliedProcessingRevision = postSnap.runtime.applied?.processing ?? null;
          const expectedRevision = targetedAcqRevision ?? appliedAcqRevision;
          const revisionsMatch = Boolean(
            expectedRevision
            && appliedAcqRevision
            && appliedProcessingRevision
            && (!targetedAcqRevision || appliedAcqRevision === targetedAcqRevision),
          );
          if (
            !connectionMatches
            || !generation
            || !revisionsMatch
            || !signalReadinessMatches(postSnap.signal, {
              generation,
              connectionId: connectionId!,
              acquisitionRevision: expectedRevision!,
              processingRevision: appliedProcessingRevision!,
            })
          ) {
            const detail = connectionMatches ? postSnap.signal?.source_error : null;
            return pauseWithReason(
              detail ? t("run.reason.reconnectPausedWithError", { detail }) : t("run.reason.reconnectInputNotReady"),
            );
          }
          if (isSuperseded()) return { ok: false, error: null };
          return await controls.readCurrent.run({
            expected_revision: expectedRevision!,
            generation,
            connection_id: connectionId!,
          });
        }
        return connRes;
      }
      const stopRes = name === "processing"
        ? await controls.stopProcessing.run()
        : name === "stimulation"
          ? await controls.stopStim.run()
          : await controls.stopActuation.run();
      if (!stopRes.ok) return stopRes;
      return name === "processing"
        ? await controls.startProcessing.run()
        : name === "stimulation"
          ? await controls.launch.run()
          : await controls.startActuation.run();
    } finally {
      if (name === "acquisition") {
        observingPreDisconnectRef.current = false;
        awaitingPostConnectRef.current = false;
      }
      restartingRef.current = { ...restartingRef.current, [name]: false };
      setRestarting(restartingRef.current);
    }
  };

  const running = !!engine.data?.running;
  const activation = (module: ConfigurationModule) => current.modules[module].activation;
  const matches = (module: ConfigurationModule, applied = false) => current.modules[module].ready
    && activation(module)?.revision === runtime.status?.accepted[module]
    && (!applied || (isIndependentModule(module)
      ? activation(module)?.revision === runtime.status?.applied?.[module]
      : !running || (activation(module)?.revision === runtime.status?.applied?.[module]
        && runtime.status?.accepted.engine === runtime.status?.applied?.engine)));
  const readyFor = (module: ConfigurationModule) => !current.modules[module].error && !runtime.error && matches(module);
  const currentReason = (module: ConfigurationModule) => current.modules[module].error
    ?? (current.modules[module].conflicted ? t("profiles.acceptedChanged") : !readyFor(module) ? t("run.reason.configurationLoading") : null);
  const operationReason = (module: ConfigurationSection, allowModuleRecovery = false) => {
    let reason = runtimeBlockReason(runtime, module);
    if (allowModuleRecovery && reason === "feedback.recovery" && (isIndependentModule(module) || !runtime.status?.recovery?.engine)) {
      reason = runtime.error || !isIndependentModule(module) && runtime.status?.errors?.engine || runtime.status?.errors?.[module] ? "feedback.runtimeUnavailable" : null;
    }
    return pending(module) ? t("feedback.busy") : reason ? t(reason) : null;
  };

  const module = (name: ConfigurationModule) => {
    const accepted = activation(name);
    const bindings = currentBindings(name, current.entries, current.filterOrder, accepted);
    const changed = current.hasChanges(name, accepted);
    const startAction = name === "acquisition"
      ? { ...controls.connectCurrent, error: controls.connectCurrent.error ?? acquisition.connect.error }
      : name === "processing" ? controls.startProcessing
        : name === "stimulation" ? controls.launch : controls.startActuation;
    const stopAction = name === "acquisition"
      ? {
        ...acquisition.disconnect,
        run: () => {
          acquisitionEpochRef.current += 1;
          setReconnectPause(null);
          return acquisition.disconnect.run();
        },
      }
      : name === "processing" ? controls.stopProcessing
        : name === "stimulation" ? controls.stopStim : controls.stopActuation;
    const boundPauseConnectionId = reconnectPause
      ? reconnectPause.connectionId
        ?? (boundPauseRef.current?.pause === reconnectPause ? boundPauseRef.current.connectionId : null)
      : null;
    const activeReconnectPause = name === "acquisition"
      && reconnectPause
      && invalidatedPauseRef.current !== reconnectPause
      && acquisition.data?.connected
      && !acquisition.data?.streaming
      && Boolean(acquisition.data?.connection_id)
      && (!reconnectPause.previousConnectionId
        || acquisition.data?.connection_id !== reconnectPause.previousConnectionId)
      && (boundPauseConnectionId === null
        || acquisition.data?.connection_id === boundPauseConnectionId)
      && (reconnectPause.generation === null
        || runtime.status?.generation === reconnectPause.generation)
      ? reconnectPause.reason
      : null;

    const derived = deriveModuleState({
      name,
      engine,
      acquisition: {
        data: acquisition.data,
        error: acquisition.error,
        readPending: acquisition.read.pending,
        stopReadPending: acquisition.stopRead.pending,
      },
      stimulation,
      actuation,
      runtimeStatus: runtime.status,
      runtimeError: runtime.error,
      runtimeState: runtime.state(name),
      accepted,
      bindings,
      entries: current.entries,
      settings: current.settings,
      changed,
      readyForModule: readyFor(name),
      matchesApplied: matches(name, true),
      matchesAccepted: matches(name, false),
      currentReason: currentReason(name),
      moduleValidationError: current.validationError(name),
      operationReason: (allowRecovery = false) => operationReason(name, allowRecovery),
      pendingModule: pending(name),
      enginePending: controls.enginePending,
      startPending: startAction.pending,
      stopPending: stopAction.pending,
      readActionPending: controls.readCurrent.pending,
      stopReadActionPending: controls.stopRead.pending,
      noticeKey: notices[name],
      t,
    });

    return {
      status: derived.status,
      parameters: derived.parameters,
      active: derived.active,
      available: derived.available,
      connected: derived.connected,
      engineLinked: derived.engineLinked,
      waitingForEngine: derived.waitingForEngine,
      restartNeeded: derived.restartNeeded,
      recoveryReason: derived.recoveryReason,
      faultNotice: derived.faultNotice,
      start: { ...startAction, label: t(derived.startLabel), reason: derived.startReason },
      stop: { ...stopAction, label: t(derived.stopLabel), reason: derived.stopReason },
      read: { ...controls.readCurrent, error: controls.readCurrent.error ?? acquisition.read.error ?? activeReconnectPause, label: t("run.startReading"), reason: derived.readReason },
      stopRead: { ...controls.stopRead, error: controls.stopRead.error ?? acquisition.stopRead.error, label: t("run.stopReading"), reason: derived.stopReadReason },
      restart: { pending: !!restarting[name], run: () => restartModule(name) },
      notice: derived.notice,
      reading: derived.reading,
      readingLabel: derived.readingLabel,
      progress: derived.progress,
      heading: derived.heading,
    };
  };

  return { ...controls, module, restartModule, readyFor, matches, currentReason, operationReason };
}

export type RuntimeControls = ReturnType<typeof useRuntimeControls>;
