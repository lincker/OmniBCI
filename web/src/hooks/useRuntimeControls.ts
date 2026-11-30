/** Own command continuations and feedback independently of the visible page. */
import { useEffect, useRef, useState } from "react";
import { api, ApiError, type AcquisitionStatus, type ActuationStatus, type EngineStatus, type StimulationStatus } from "../api/client";
import type { ActuationFaultMessage, ActuationStateMessage } from "../api/ws-types";
import type { RuntimeStatus, StartReadingRequest } from "../api/runtime-config";
import { signalConfigApi, type SignalConfiguration } from "../api/signal-config";
import { useI18n, type TranslationKey } from "../i18n";
import { useProjectedStatus, type ProjectedStatus, type usePoll } from "./usePoll";
import type { AcquisitionController } from "./useAcquisition";
import { currentBindings, type CurrentConfigurationController } from "./useCurrentConfiguration";
import { sharesRuntimeScope, type ConfigurationSection, type RuntimeConfiguration } from "./useRuntimeConfiguration";
import type { ConfigurationModule } from "../api/plugin-config";
import { runtimeBlockReason } from "../features/session/RuntimeConfiguration";
import { deriveModuleState, isIndependentModule, recordingPathMissing } from "../domain/module-state";

export { recordingPathMissing };

export type RuntimeActionRefreshed = {
  engine?: EngineStatus | null;
  runtime?: RuntimeStatus | null;
  acquisition?: AcquisitionStatus | null;
  stimulation?: StimulationStatus | null;
  actuation?: ActuationStatus | null;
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
  stimulationStatus?: StimulationStatus | null;
  actuationFault?: ActuationFaultMessage | null;
  actuationState?: ActuationStateMessage | null;
  refreshSnapshot?: () => Promise<import("../api/client").RuntimeSnapshot | null>;
  projected?: {
    stimulation?: ProjectedStatus<StimulationStatus>;
    actuation?: ProjectedStatus<ActuationStatus>;
    signal?: ProjectedStatus<SignalConfiguration>;
  };
}

export function useRuntimeControls(runtime: RuntimeConfiguration, current: CurrentConfigurationController,
  acquisition: AcquisitionController, engine: ReturnType<typeof usePoll<EngineStatus>>,
  liveTelemetry?: StimulationStatus | LiveOutputTelemetry | null) {
  const { t } = useI18n();
  const telemetry: LiveOutputTelemetry = liveTelemetry && "active" in liveTelemetry
    ? { stimulationStatus: liveTelemetry }
    : (liveTelemetry ?? {});
  const stimulation = useProjectedStatus(api.stimulationStatus, telemetry.projected?.stimulation);
  const actuation = useProjectedStatus(api.actuationStatus, telemetry.projected?.actuation);
  const signal = useProjectedStatus(signalConfigApi.get, telemetry.projected?.signal);
  const liveStimulationStatus = telemetry.stimulationStatus ?? null;
  const liveActuationFault = telemetry.actuationFault ?? null;
  const liveActuationState = telemetry.actuationState ?? null;
  const hasProjectedStimulation = Boolean(telemetry.projected?.stimulation);
  useEffect(() => {
    if (liveStimulationStatus && !hasProjectedStimulation) stimulation.seed?.(liveStimulationStatus);
  }, [liveStimulationStatus, hasProjectedStimulation]);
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
  const [actions, setActions] = useState<Partial<Record<ActionName, ActionState>>>({});
  const values = useRef(actions);
  const [restarting, setRestarting] = useState<Partial<Record<ConfigurationModule, boolean>>>({});
  const restartingRef = useRef(restarting);
  const [notices, setNotices] = useState<Partial<Record<ConfigurationModule, TranslationKey>>>({});
  useEffect(() => { setNotices((previous) => ({ stimulation: previous.stimulation, actuation: previous.actuation })); }, [runtime.status?.generation]);
  const update = (name: ActionName, value: ActionState) => {
    values.current = { ...values.current, [name]: value }; setActions(values.current);
  };
  const pending = (module: ConfigurationSection) => Object.entries(values.current).some(([name, state]) =>
    state.pending && sharesRuntimeScope(module, actionModules[name as ActionName]))
    || ((module === "engine" || module === "acquisition") && acquisition.pending);
  const run = async <R,>(name: ActionName, action: () => Promise<R>, stop = false): Promise<RuntimeActionResult<R>> => {
    const module = actionModules[name];
    if (values.current[name]?.pending || !stop && pending(module)) return { ok: false, error: null };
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
      if (telemetry.refreshSnapshot) {
        const snap = await telemetry.refreshSnapshot();
        if (snap) {
          Object.assign(refreshed, {
            engine: snap.engine,
            runtime: snap.runtime,
            acquisition: snap.acquisition,
            stimulation: snap.stimulation,
            actuation: snap.actuation,
          });
        }
      } else if (module === "engine") {
        const [eng, rt, acq, stim, act] = await Promise.all([engine.refresh(), runtime.refresh(), acquisition.refresh(), stimulation.refresh(), actuation.refresh(), signal.refresh()]);
        Object.assign(refreshed, { engine: eng, runtime: rt, acquisition: acq, stimulation: stim, actuation: act });
      } else if (module === "acquisition") {
        refreshed.acquisition = await acquisition.refresh();
      } else if (module === "stimulation") {
        const [stim, rt] = await Promise.all([stimulation.refresh(), runtime.refresh()]);
        Object.assign(refreshed, { stimulation: stim, runtime: rt });
      } else if (module === "actuation") {
        const [act, rt] = await Promise.all([actuation.refresh(), runtime.refresh()]);
        Object.assign(refreshed, { actuation: act, runtime: rt });
      } else {
        const [eng, rt] = await Promise.all([engine.refresh(), runtime.refresh(), signal.refresh()]);
        Object.assign(refreshed, { engine: eng, runtime: rt });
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
        const wasReading = Boolean(acquisition.data?.streaming);
        if (wasReading) {
          const stopReadRes = await controls.stopRead.run();
          if (!stopReadRes.ok) return stopReadRes;
        }
        const discRes = await acquisition.disconnect.run();
        if (!discRes.ok) return { ok: false, error: discRes.error };
        const connRes = await controls.connectCurrent.run();
        if (!connRes.ok) return connRes;
        if (wasReading) {
          const expectedRevision = connRes.value?.revision ?? current.modules.acquisition.activation?.revision ?? undefined;
          const connectionId = connRes.value?.status?.connection_id ?? connRes.refreshed?.acquisition?.connection_id ?? undefined;
          const generation = runtime.status?.generation ?? (await runtime.refresh())?.generation ?? undefined;
          return await controls.readCurrent.run({
            expected_revision: expectedRevision,
            generation,
            connection_id: connectionId,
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
    const stopAction = name === "acquisition" ? acquisition.disconnect
      : name === "processing" ? controls.stopProcessing
        : name === "stimulation" ? controls.stopStim : controls.stopActuation;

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
      read: { ...controls.readCurrent, error: controls.readCurrent.error ?? acquisition.read.error, label: t("run.startReading"), reason: derived.readReason },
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
