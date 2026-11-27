/** Pure module runtime derivation (zero React dependencies). */
import type { AcquisitionStatus, ActuationStatus, EngineStatus, StimulationStatus } from "../api/client";
import type { ConfigurationModule, ModuleActivation } from "../api/plugin-config";
import type { ModuleConfigurationRequest, RuntimeStatus } from "../api/runtime-config";
import type { Translate, TranslationKey } from "../i18n";
import { schemaErrors, type ConfigurationSchema } from "../SchemaForm";
import { processingInputErrors } from "../ProcessingInput";
import type { CurrentPluginConfiguration } from "../hooks/useCurrentConfiguration";

export function isIndependentModule(module: string): module is "stimulation" | "actuation" {
  return module === "stimulation" || module === "actuation";
}

export function recordingPathMissing(
  source: Pick<ModuleActivation["bindings"][number], "selection" | "parameters"> | undefined,
): boolean {
  return (
    source?.selection.package_id === "OmniBCI.file_reader" &&
    !(typeof source.parameters.data_file_path === "string" && source.parameters.data_file_path.trim())
  );
}

export interface ModuleDerivationInput {
  name: ConfigurationModule;
  engine: { data: EngineStatus | null; error: Error | null };
  acquisition: {
    data: AcquisitionStatus | null;
    error: Error | null;
    readPending: boolean;
    stopReadPending: boolean;
  };
  stimulation: { data: StimulationStatus | null; error: Error | null };
  actuation: { data: ActuationStatus | null; error: Error | null };
  runtimeStatus: RuntimeStatus | null;
  runtimeError: string | null;
  runtimeState: { inProgress: boolean; uncertain: boolean; recoveryRequired: boolean };
  accepted: ModuleActivation | null;
  bindings: ModuleConfigurationRequest["bindings"];
  entries: Record<string, CurrentPluginConfiguration>;
  settings: Partial<Record<ConfigurationModule, Record<string, unknown>>>;
  changed: boolean;
  readyForModule: boolean;
  matchesApplied: boolean;
  matchesAccepted: boolean;
  currentReason: string | null;
  moduleValidationError: string | null;
  operationReason: (allowRecovery?: boolean) => string | null;
  pendingModule: boolean;
  enginePending: boolean;
  startPending: boolean;
  stopPending: boolean;
  readActionPending: boolean;
  stopReadActionPending: boolean;
  noticeKey?: TranslationKey;
  t: Translate;
}

export interface DerivedModuleLabels {
  status: string;
  parameters: string;
  active: boolean;
  available: boolean;
  connected: boolean;
  engineLinked: boolean;
  waitingForEngine: boolean;
  restartNeeded: boolean;
  startLabel: TranslationKey;
  stopLabel: TranslationKey;
  startReason: string | null;
  stopReason: string | null;
  readReason: string | null;
  stopReadReason: string | null;
  notice: string | null;
  reading: boolean;
  readingLabel: string;
  progress: string | null;
  heading: string;
}

export function validateModuleEntries(
  moduleValidationError: string | null,
  bindings: ModuleConfigurationRequest["bindings"],
  entries: Record<string, CurrentPluginConfiguration>,
  external: boolean,
  t: Translate,
): string | null {
  if (moduleValidationError) return moduleValidationError;
  for (const binding of bindings) {
    const entry = entries[binding.slot];
    if (!entry) continue;
    if (entry.available === false && !external) return t("profiles.pluginUnavailable");
    if (entry.schema === null) return t("profiles.schemaRequired");
    const errors = entry.schema ? schemaErrors(entry.schema as ConfigurationSchema, entry.parameters, undefined, t) : [];
    if (binding.slot === "processing.decoder") errors.push(...processingInputErrors(entry.processingInput, t));
    if (errors.length) return errors[0];
  }
  return null;
}

export function deriveModuleState(input: ModuleDerivationInput): DerivedModuleLabels {
  const {
    name, engine, acquisition, stimulation, actuation, runtimeStatus, runtimeError, runtimeState,
    accepted, bindings, entries, settings, changed, readyForModule, matchesApplied, matchesAccepted,
    currentReason, moduleValidationError, operationReason, pendingModule, enginePending,
    startPending, stopPending, readActionPending, stopReadActionPending, noticeKey, t,
  } = input;

  const running = !!engine.data?.running;
  const engineAvailable = engine.data !== null && !engine.error;
  const has = (slot: string) => bindings.some((binding) => binding.slot === `${name}.${slot}`);
  const external = settings[name]?.[`${name.toUpperCase()}.auto_spawn`] === false;
  const acceptedExternal = matchesAccepted && accepted?.settings[`${name.toUpperCase()}.auto_spawn`] === false;

  const connected =
    name === "acquisition" ? !!acquisition.data?.connected
      : name === "stimulation" ? !!stimulation.data?.connected
        : !!actuation.data?.connected;

  const active =
    (isIndependentModule(name) || running) &&
    (name === "acquisition" ? connected
      : name === "processing" ? !!engine.data?.processor_alive
        : name === "stimulation" ? !!stimulation.data?.active && connected
          : !!actuation.data?.active && connected);

  const engineLinked =
    name === "stimulation" ? !!stimulation.data?.engine_linked
      : name === "actuation" ? !!actuation.data?.engine_linked
        : running && active;

  const waitingForEngine = isIndependentModule(name) && active && !engineLinked;

  const available =
    (isIndependentModule(name) || (engineAvailable && !runtimeStatus?.errors?.engine)) &&
    !runtimeError &&
    !!runtimeStatus &&
    !runtimeStatus.errors?.[name] &&
    (name === "acquisition" ? acquisition.data !== null && !acquisition.error
      : name === "stimulation" ? stimulation.data !== null && !stimulation.error
        : name === "actuation" ? actuation.data !== null && !actuation.error
          : true);

  const confirmed =
    available &&
    (isIndependentModule(name) || engine.data?.running === runtimeStatus?.running) &&
    !runtimeState.uncertain &&
    !runtimeState.recoveryRequired &&
    !runtimeStatus?.recovery?.[name] &&
    (isIndependentModule(name) || !runtimeStatus?.recovery?.engine);

  const recover = acceptedExternal && !!runtimeStatus?.recovery?.[name] && !connected;
  const engineReason = !isIndependentModule(name) && !engineAvailable ? t("run.reason.engineUnavailable") : null;
  const availabilityReason =
    engineReason ??
    (name === "acquisition" && !available ? t("run.reason.acquisitionUnavailable")
      : name === "stimulation" && !available ? t("run.reason.stimulationUnavailable")
        : name === "actuation" && !available ? t("run.reason.actuationUnavailable") : null);

  const validation = () => validateModuleEntries(moduleValidationError, bindings, entries, external, t);
  const source = bindings.find((binding) => binding.slot === "acquisition.source");
  const sourceReason =
    currentReason ??
    (!has("source") ? t("run.reason.selectSource")
      : recordingPathMissing(source) ? t("run.missingRecording") : validation());

  let startReason = operationReason(recover) ?? availabilityReason;
  let stopReason: string | null = null;
  let startLabel: TranslationKey;
  let stopLabel: TranslationKey;

  if (name === "acquisition") {
    startLabel = "run.connect";
    stopLabel = "run.disconnect";
    startReason ??= connected ? t("run.reason.alreadyConnected") : sourceReason;
    stopReason = runtimeStatus?.recovery?.acquisition
      ? enginePending || pendingModule ? t("feedback.busy") : availabilityReason
      : operationReason(false) ?? availabilityReason ?? (!connected ? t("run.reason.notConnected")
        : acquisition.data?.streaming ? t("run.reason.stopReading") : null);
  } else if (name === "processing") {
    startLabel = "run.startProcessing";
    stopLabel = "run.stopProcessing";
    startReason ??=
      currentReason ??
      (active ? t("run.reason.processingActive")
        : !has("decoder") ? t("run.reason.selectDecoder")
          : !has("epoch_detector") ? t("run.reason.missingDetector") : validation());
    stopReason = stopPending ? t("feedback.busy") : engineReason ??
      (!engine.data?.processor_alive && !startPending && !runtimeStatus?.recovery?.processing
        ? t("run.reason.processingStopped") : null);
  } else if (name === "stimulation") {
    startLabel = (recover ? acceptedExternal : external)
      ? connected ? "run.enableStimulation" : "run.prepareExternalStimulation"
      : "run.launchStimulation";
    stopLabel = "run.stopStimulation";
    startReason ??= recover ? null : currentReason ?? validation() ??
      (changed && connected && (acceptedExternal || external) ? t("run.reason.disconnectExternal")
        : !has("paradigm") ? t("run.reason.selectParadigm")
          : stimulation.data?.active && (stimulation.data.process_alive || connected)
            ? t("run.reason.stimulationActive") : null);
    stopReason = stopPending ? t("feedback.busy") : availabilityReason ??
      (!(stimulation.data?.process_alive || stimulation.data?.active || connected || startPending ||
        runtimeStatus?.stimulation_state === "prepared" || noticeKey || runtimeStatus?.recovery?.stimulation)
        ? t("run.reason.stimulationStopped") : null);
  } else {
    startLabel = (recover ? acceptedExternal : external) && !connected
      ? "run.prepareExternalActuation"
      : "run.startActuation";
    stopLabel = "run.stopActuation";
    startReason ??= recover ? null : currentReason ?? validation() ??
      (changed && connected && (acceptedExternal || external) ? t("run.reason.disconnectExternal")
        : actuation.data?.active && (actuation.data.process_alive || connected)
          ? t("run.reason.actuationActive")
          : !has("effector") ? t("run.reason.selectEffector") : null);
    stopReason = stopPending ? t("feedback.busy") : availabilityReason ??
      (!(actuation.data?.process_alive || actuation.data?.active || connected || startPending ||
        runtimeStatus?.actuation_state === "prepared" || noticeKey || runtimeStatus?.recovery?.actuation)
        ? t("run.reason.actuationStopped") : null);
  }

  const status = !confirmed ? t("runtime.statusUnknown")
    : active ? t(name === "acquisition" ? "run.sourceConnected" : "run.running")
      : name === "acquisition" ? t("run.sourceNotConnected")
        : !isIndependentModule(name) && !running ? t("runtime.stopped")
          : (name === "stimulation" && (stimulation.data?.process_alive || (!connected && runtimeStatus?.stimulation_state === "prepared"))) ||
            (name === "actuation" && (actuation.data?.process_alive || (!connected && runtimeStatus?.actuation_state === "prepared")))
            ? t("runtime.waitingConnection")
            : isIndependentModule(name) && connected ? t("runtime.connected") : t("runtime.stopped");

  const restartNeeded = Boolean(confirmed && !runtimeState.inProgress && !pendingModule && active && accepted?.revision && readyForModule && matchesApplied && changed);

  const parameters = !confirmed || runtimeState.inProgress || pendingModule ? t("runtime.parametersUnconfirmed")
    : active ? !accepted?.revision || !readyForModule || !matchesApplied ? t("runtime.parametersUnconfirmed")
      : changed ? t(name === "acquisition" ? "runtime.pendingSource" : "runtime.pendingParameters")
        : t("runtime.currentInUse")
      : t("runtime.nextStart");

  const readReason = name === "acquisition"
    ? operationReason(false) ?? availabilityReason ??
      (!running ? t("run.reason.startEngine") : !connected ? t("run.reason.notConnected") : sourceReason) ??
      (!matchesApplied ? t("run.reason.selectionNotApplied")
        : acquisition.data?.streaming ? t("run.reason.alreadyReading")
          : changed ? t("run.reason.reconnectCurrentSource") : null)
    : null;

  const stopReadReason = stopReadActionPending || acquisition.stopReadPending ? t("feedback.busy") : availabilityReason ??
    (!acquisition.data?.streaming && !acquisition.readPending && !readActionPending ? t("run.reason.notReading") : null);

  return {
    status,
    parameters,
    active,
    available,
    connected,
    engineLinked,
    waitingForEngine,
    restartNeeded,
    startLabel,
    stopLabel,
    startReason,
    stopReason,
    readReason,
    stopReadReason,
    notice: !changed && (isIndependentModule(name) || running) && noticeKey ? t(noticeKey) : null,
    reading: running && !!acquisition.data?.streaming,
    readingLabel: t(running && acquisition.data?.streaming ? "run.reading" : "run.notReading"),
    progress: runtimeState.uncertain ? t("feedback.confirming")
      : runtimeState.inProgress ? t("feedback.applying")
        : pendingModule ? t("feedback.busy") : null,
    heading: t("runtime.moduleStatus"),
  };
}
