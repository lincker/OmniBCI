/** Own command continuations and feedback independently of the visible page. */
import { useEffect, useRef, useState } from "react";
import { api, ApiError, type EngineStatus, type StimulationStatus } from "../api/client";
import { signalConfigApi } from "../api/signal-config";
import { useI18n, type TranslationKey } from "../i18n";
import { usePoll } from "./usePoll";
import type { AcquisitionController } from "./useAcquisition";
import { currentBindings, type CurrentConfigurationController } from "./useCurrentConfiguration";
import { isIndependentOutput, sharesRuntimeScope, type ConfigurationSection, type RuntimeConfiguration } from "./useRuntimeConfiguration";
import type { ConfigurationModule } from "../api/plugin-config";
import { runtimeBlockReason } from "../RuntimeConfiguration";
import { deriveModuleState, recordingPathMissing } from "../domain/module-state";

export { recordingPathMissing };

type ActionName = "start" | "stop" | "connectCurrent" | "launch" | "stopStim" | "trigger" | "readCurrent" | "stopRead" | "startProcessing" | "stopProcessing" | "startActuation" | "stopActuation";
type ActionState = { pending: boolean; error: string | null };
const actionModules: Record<ActionName, ConfigurationSection> = {
  start: "engine", stop: "engine", connectCurrent: "acquisition", launch: "stimulation", stopStim: "stimulation", trigger: "stimulation",
  readCurrent: "acquisition", stopRead: "acquisition", startProcessing: "processing", stopProcessing: "processing", startActuation: "actuation", stopActuation: "actuation",
};

export function useRuntimeControls(runtime: RuntimeConfiguration, current: CurrentConfigurationController,
  acquisition: AcquisitionController, engine: ReturnType<typeof usePoll<EngineStatus>>,
  liveStimulationStatus?: StimulationStatus | null) {
  const { t } = useI18n();
  const stimulation = usePoll(api.stimulationStatus);
  const actuation = usePoll(api.actuationStatus);
  const signal = usePoll(signalConfigApi.get);
  useEffect(() => {
    if (liveStimulationStatus) stimulation.seed?.(liveStimulationStatus);
  }, [liveStimulationStatus]);
  const [actions, setActions] = useState<Partial<Record<ActionName, ActionState>>>({});
  const values = useRef(actions);
  const [notices, setNotices] = useState<Partial<Record<ConfigurationModule, TranslationKey>>>({});
  useEffect(() => { setNotices((previous) => ({ stimulation: previous.stimulation, actuation: previous.actuation })); }, [runtime.status?.generation]);
  const update = (name: ActionName, value: ActionState) => {
    values.current = { ...values.current, [name]: value }; setActions(values.current);
  };
  const pending = (module: ConfigurationSection) => Object.entries(values.current).some(([name, state]) =>
    state.pending && sharesRuntimeScope(module, actionModules[name as ActionName]))
    || ((module === "engine" || module === "acquisition") && acquisition.pending);
  const run = async (name: ActionName, action: () => Promise<unknown>, stop = false) => {
    const module = actionModules[name];
    if (values.current[name]?.pending || !stop && pending(module)) return;
    update(name, { pending: true, error: null });
    try { await action(); }
    catch (cause) { update(name, { pending: true, error: cause instanceof ApiError ? `[${cause.code}] ${cause.message}` : String(cause) }); }
    finally {
      if (module === "engine") await Promise.all([engine.refresh(), runtime.refresh(), acquisition.refresh(), stimulation.refresh(), actuation.refresh(), signal.refresh()]);
      else if (module === "acquisition") await acquisition.refresh();
      else if (module === "stimulation") await Promise.all([stimulation.refresh(), runtime.refresh()]);
      else if (module === "actuation") await Promise.all([actuation.refresh(), runtime.refresh()]);
      else await Promise.all([engine.refresh(), runtime.refresh(), signal.refresh()]);
      update(name, { pending: false, error: values.current[name]?.error ?? null });
    }
  };
  const startModule = async (module: Exclude<ConfigurationModule, "acquisition">) => {
    const configuration = current.request(module);
    const result = await runtime.execute(module, configuration,
      (body) => api.moduleStart(module, body),
      (operation) => current.acknowledge(module, configuration, operation.target_revisions[module]));
    if (result.status !== "succeeded") throw new Error(result.error ?? "Module startup failed.");
    if (result.result?.action === "prepared" && module !== "processing") {
      setNotices((previous) => ({ ...previous, [module]: module === "stimulation" ? "run.externalPrepared" : "run.externalActuationPrepared" }));
    }
  };
  const action = <A extends unknown[],>(name: ActionName, fn: (...args: A) => Promise<unknown>, stop = false) => ({
    ...(actions[name] ?? { pending: false, error: null }), run: (...args: A) => run(name, () => fn(...args), stop),
  });
  const controls = { stimulation, actuation, signal, notices, pending,
    busy: pending("engine"),
    enginePending: !!actions.start?.pending || !!actions.stop?.pending,
    start: action("start", async () => api.engineStart()),
    stop: action("stop", async () => { await api.engineStop(); }, true),
    connectCurrent: action("connectCurrent", () => acquisition.connect.run(current.request("acquisition"))),
    launch: action("launch", async () => {
      setNotices((previous) => ({ ...previous, stimulation: undefined }));
      if (runtime.status?.recovery?.stimulation) return api.modulePrepare("stimulation");
      await startModule("stimulation");
    }),
    stopStim: action("stopStim", async () => {
      setNotices((previous) => ({ ...previous, stimulation: undefined })); await api.moduleStop("stimulation");
    }, true),
    trigger: action("trigger", api.trialStart),
    readCurrent: action("readCurrent", async () => {
      const accepted = current.modules.acquisition.activation;
      if (!accepted?.revision || current.hasChanges("acquisition", accepted)) throw new Error(t("run.reason.reconnectCurrentSource"));
      const generation = runtime.status?.generation;
      const connectionId = acquisition.data?.connection_id;
      if (!generation || !connectionId) throw new Error(t("run.reason.notConnected"));
      await acquisition.read.run({ expected_revision: accepted.revision, generation, connection_id: connectionId });
    }),
    stopRead: action("stopRead", async () => acquisition.stopRead.run(), true),
    startProcessing: action("startProcessing", () => startModule("processing")),
    stopProcessing: action("stopProcessing", async () => api.moduleStop("processing"), true),
    startActuation: action("startActuation", async () => {
      setNotices((previous) => ({ ...previous, actuation: undefined }));
      if (runtime.status?.recovery?.actuation) return api.modulePrepare("actuation");
      await startModule("actuation");
    }),
    stopActuation: action("stopActuation", async () => {
      setNotices((previous) => ({ ...previous, actuation: undefined })); await api.moduleStop("actuation");
    }, true),
  };

  const running = !!engine.data?.running;
  const activation = (module: ConfigurationModule) => current.modules[module].activation;
  const matches = (module: ConfigurationModule, applied = false) => current.modules[module].ready
    && activation(module)?.revision === runtime.status?.accepted[module]
    && (!applied || (isIndependentOutput(module)
      ? activation(module)?.revision === runtime.status?.applied?.[module]
      : !running || (activation(module)?.revision === runtime.status?.applied?.[module]
        && runtime.status?.accepted.engine === runtime.status?.applied?.engine)));
  const readyFor = (module: ConfigurationModule) => !current.modules[module].error && !runtime.error && matches(module);
  const currentReason = (module: ConfigurationModule) => current.modules[module].error
    ?? (current.modules[module].conflicted ? t("profiles.acceptedChanged") : !readyFor(module) ? t("run.reason.configurationLoading") : null);
  const operationReason = (module: ConfigurationSection, allowModuleRecovery = false) => {
    let reason = runtimeBlockReason(runtime, module);
    if (allowModuleRecovery && reason === "feedback.recovery" && (isIndependentOutput(module) || !runtime.status?.recovery?.engine)) {
      reason = runtime.error || !isIndependentOutput(module) && runtime.status?.errors?.engine || runtime.status?.errors?.[module] ? "feedback.runtimeUnavailable" : null;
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
      start: { ...startAction, label: t(derived.startLabel), reason: derived.startReason },
      stop: { ...stopAction, label: t(derived.stopLabel), reason: derived.stopReason },
      read: { ...controls.readCurrent, error: controls.readCurrent.error ?? acquisition.read.error, label: t("run.startReading"), reason: derived.readReason },
      stopRead: { ...controls.stopRead, error: controls.stopRead.error ?? acquisition.stopRead.error, label: t("run.stopReading"), reason: derived.stopReadReason },
      notice: derived.notice,
      reading: derived.reading,
      readingLabel: derived.readingLabel,
      progress: derived.progress,
      heading: derived.heading,
    };
  };

  return { ...controls, module, readyFor, matches, currentReason, operationReason };
}

export type RuntimeControls = ReturnType<typeof useRuntimeControls>;
