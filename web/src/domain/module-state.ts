/** Pure module runtime derivation (zero React or hooks dependencies). */
import type { AcquisitionStatus, ActuationStatus, EngineStatus, StimulationStatus } from "../api/client";
import type { ConfigurationModule, ModuleActivation, PluginProfile, PluginSelection } from "../api/plugin-config";
import type { ModuleConfigurationRequest, RuntimeStatus } from "../api/runtime-config";
import type { ProcessingInput, SignalConfiguration } from "../api/signal-config";
import type { Translate, TranslationKey } from "../i18n";
import { schemaErrors, type ConfigurationSchema } from "./schema-validation";
import { processingInputErrors } from "./processing-input";
import { targetMappingErrors, type TargetMapping } from "./target-mapping";

export type CurrentPluginConfiguration = {
  sourceOrigin?: "new" | "current" | "profile";
  profile: PluginProfile | null;
  selection: PluginSelection | null;
  configurationVersion?: number;
  schema?: ConfigurationSchema | null;
  available?: boolean;
  requiresProcessingInputReview?: boolean;
  plugin: string;
  name: string;
  parameters: Record<string, unknown>;
  processingInput: ProcessingInput | null;
  targetMapping?: TargetMapping | null;
};

export const emptyCurrentConfiguration: CurrentPluginConfiguration = {
  profile: null,
  selection: null,
  plugin: "",
  name: "",
  parameters: {},
  processingInput: null,
};

export function isIndependentModule(module: string): module is "stimulation" | "actuation" {
  return module === "stimulation" || module === "actuation";
}

export interface ModuleActivity {
  /** Module is active and connected (fully running). */
  active: boolean;
  /** Module has already been launched/started (skip starting again; show Stop session). */
  started: boolean;
  /** Underlying peer or acquisition source is connected. */
  connected: boolean;
  /** Module holds live, connected, or prepared resources that Stop should tear down. */
  stoppable: boolean;
}

/** Single source of truth for module activity across TopBar, SessionRunner, and node cards. */
export function moduleActivity(
  name: ConfigurationModule,
  status: {
    engine?: EngineStatus | null;
    acquisition?: AcquisitionStatus | null;
    stimulation?: StimulationStatus | null;
    actuation?: ActuationStatus | null;
    runtimeStatus?: RuntimeStatus | null;
  },
): ModuleActivity {
  const running = !!status.engine?.running;
  if (name === "acquisition") {
    const connected = !!status.acquisition?.connected;
    const active = running && connected;
    const stoppable = Boolean(running || status.engine?.acquisition_alive || connected || status.acquisition?.streaming);
    return { active, started: active, connected, stoppable };
  }
  if (name === "processing") {
    const active = running && !!status.engine?.processor_alive;
    return { active, started: active, connected: active, stoppable: active };
  }
  const output = name === "stimulation" ? status.stimulation : status.actuation;
  const outputState = name === "stimulation" ? status.runtimeStatus?.stimulation_state : status.runtimeStatus?.actuation_state;
  const connected = !!output?.connected;
  const active = Boolean(output?.active && connected);
  const started = Boolean(output?.active && (output.process_alive || connected));
  const stoppable = Boolean(output?.active || output?.process_alive || connected || outputState === "prepared");
  return { active, started, connected, stoppable };
}

export function recordingPathMissing(
  source: Pick<ModuleActivation["bindings"][number], "selection" | "parameters"> | undefined,
): boolean {
  return (
    source?.selection.package_id === "omnibci.file_reader" &&
    !(typeof source.parameters.data_file_path === "string" && source.parameters.data_file_path.trim())
  );
}

/** Verify that a signal readiness receipt matches the active generation, connection, and revisions. */
export function signalReadinessMatches(
  signal: SignalConfiguration | null | undefined,
  expected: {
    generation: string;
    connectionId: string;
    acquisitionRevision: string;
    processingRevision: string;
  },
): boolean {
  const receipt = signal?.readiness?.receipt;
  return Boolean(
    signal?.readiness?.ready
    && !signal.source_error
    && receipt
    && receipt.generation === expected.generation
    && receipt.connection_id === expected.connectionId
    && receipt.acquisition_revision === expected.acquisitionRevision
    && receipt.processing_revision === expected.processingRevision,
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
  recoveryReason: string | null;
  faultNotice: string | null;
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

function formatActuationFault(fault: NonNullable<ActuationStatus["last_fault"]>): string {
  return fault.message ? `${fault.code}: ${fault.message}` : fault.code;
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
    const errors = entry.schema ? schemaErrors(entry.schema as ConfigurationSchema, entry.parameters, t) : [];
    if (binding.slot === "processing.decoder") errors.push(...processingInputErrors(entry.processingInput, t));
    if (binding.slot === "actuation.effector") errors.push(...targetMappingErrors(entry.targetMapping ?? null, undefined, t));
    if (errors.length) return errors[0];
  }
  return null;
}

interface RoleActionContext {
  input: ModuleDerivationInput;
  activity: ModuleActivity;
  running: boolean;
  external: boolean;
  acceptedExternal: boolean;
  recover: boolean;
  has: (slot: string) => boolean;
  engineReason: string | null;
  availabilityReason: string | null;
  baseStartReason: string | null;
  validation: () => string | null;
  sourceReason: string | null;
}

interface RoleActionLabels {
  startLabel: TranslationKey;
  stopLabel: TranslationKey;
  startReason: string | null;
  stopReason: string | null;
  readReason: string | null;
  stopReadReason: string | null;
}

function deriveAcquisitionActions(ctx: RoleActionContext): RoleActionLabels {
  const { input, activity, running, availabilityReason, baseStartReason, sourceReason } = ctx;
  const { acquisition, runtimeStatus, operationReason, enginePending, pendingModule, matchesApplied, changed, stopReadActionPending, t } = input;
  const startReason = baseStartReason ?? (activity.connected ? t("run.reason.alreadyConnected") : sourceReason);
  const stopReason = runtimeStatus?.recovery?.acquisition
    ? enginePending || pendingModule ? t("feedback.busy") : availabilityReason
    : operationReason(false) ?? availabilityReason ?? (!activity.connected ? t("run.reason.notConnected")
      : acquisition.data?.streaming ? t("run.reason.stopReading") : null);
  const readReason =
    operationReason(false) ?? availabilityReason ??
    (!running ? t("run.reason.startEngine") : !activity.connected ? t("run.reason.notConnected") : sourceReason) ??
    (!matchesApplied ? t("run.reason.selectionNotApplied")
      : acquisition.data?.streaming ? t("run.reason.alreadyReading")
        : changed ? t("run.reason.reconnectCurrentSource") : null);
  const stopReadReason = stopReadActionPending || acquisition.stopReadPending ? t("feedback.busy") : availabilityReason ??
    (!acquisition.data?.streaming && !acquisition.readPending && !input.readActionPending ? t("run.reason.notReading") : null);
  return { startLabel: "run.connect", stopLabel: "run.disconnect", startReason, stopReason, readReason, stopReadReason };
}

function deriveProcessingActions(ctx: RoleActionContext): RoleActionLabels {
  const { input, activity, has, engineReason, baseStartReason, validation } = ctx;
  const { engine, runtimeStatus, currentReason, startPending, stopPending, t } = input;
  const startReason = baseStartReason ?? currentReason ??
    (activity.active ? t("run.reason.processingActive")
      : !has("decoder") ? t("run.reason.selectDecoder")
        : !has("epoch_detector") ? t("run.reason.missingDetector") : validation());
  const stopReason = stopPending ? t("feedback.busy") : engineReason ??
    (!engine.data?.processor_alive && !startPending && !runtimeStatus?.recovery?.processing
      ? t("run.reason.processingStopped") : null);
  return { startLabel: "run.startProcessing", stopLabel: "run.stopProcessing", startReason, stopReason, readReason: null, stopReadReason: null };
}

function deriveIndependentOutputActions(ctx: RoleActionContext): RoleActionLabels {
  const { input, activity, external, acceptedExternal, recover, has, availabilityReason, baseStartReason, validation } = ctx;
  const { name, runtimeStatus, currentReason, changed, startPending, stopPending, noticeKey, t } = input;
  const isStim = name === "stimulation";
  const useExternal = recover ? acceptedExternal : external;
  const startLabel: TranslationKey = isStim
    ? useExternal ? (activity.connected ? "run.enableStimulation" : "run.prepareExternalStimulation") : "run.launchStimulation"
    : useExternal && !activity.connected ? "run.prepareExternalActuation" : "run.startActuation";
  const stopLabel: TranslationKey = isStim ? "run.stopStimulation" : "run.stopActuation";
  const startReason = baseStartReason ?? (recover ? null : currentReason ?? validation() ??
    (changed && activity.connected && (acceptedExternal || external) ? t("run.reason.disconnectExternal")
      : isStim
        ? (!has("paradigm") ? t("run.reason.selectParadigm") : activity.started ? t("run.reason.stimulationActive") : null)
        : (activity.started ? t("run.reason.actuationActive") : !has("effector") ? t("run.reason.selectEffector") : null)));
  const recoveryFlag = isStim ? runtimeStatus?.recovery?.stimulation : runtimeStatus?.recovery?.actuation;
  const stopReason = stopPending ? t("feedback.busy") : availabilityReason ??
    (!(activity.stoppable || startPending || noticeKey || recoveryFlag)
      ? t(isStim ? "run.reason.stimulationStopped" : "run.reason.actuationStopped") : null);
  return { startLabel, stopLabel, startReason, stopReason, readReason: null, stopReadReason: null };
}

export function deriveModuleState(input: ModuleDerivationInput): DerivedModuleLabels {
  const {
    name, engine, acquisition, stimulation, actuation, runtimeStatus, runtimeError, runtimeState,
    accepted, bindings, entries, settings, changed, readyForModule, matchesApplied, matchesAccepted,
    currentReason, moduleValidationError, operationReason, pendingModule, noticeKey, t,
  } = input;

  const running = !!engine.data?.running;
  const engineAvailable = engine.data !== null && !engine.error;
  const has = (slot: string) => bindings.some((binding) => binding.slot === `${name}.${slot}`);
  const external = settings[name]?.[`${name.toUpperCase()}.auto_spawn`] === false;
  const acceptedExternal = matchesAccepted && accepted?.settings[`${name.toUpperCase()}.auto_spawn`] === false;

  const activity = moduleActivity(name, {
    engine: engine.data,
    acquisition: acquisition.data,
    stimulation: stimulation.data,
    actuation: actuation.data,
    runtimeStatus,
  });
  const { connected, active } = activity;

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

  const roleCtx: RoleActionContext = {
    input,
    activity,
    running,
    external,
    acceptedExternal,
    recover,
    has,
    engineReason,
    availabilityReason,
    baseStartReason: operationReason(recover) ?? availabilityReason,
    validation,
    sourceReason,
  };
  const actions =
    name === "acquisition"
      ? deriveAcquisitionActions(roleCtx)
      : name === "processing"
        ? deriveProcessingActions(roleCtx)
        : deriveIndependentOutputActions(roleCtx);

  const lastActuationFault = name === "actuation" ? actuation.data?.last_fault ?? null : null;
  const recoveryReason =
    runtimeStatus?.recovery?.[name] ??
    (lastActuationFault?.quarantined ? formatActuationFault(lastActuationFault) : null);
  const faultNotice =
    !recoveryReason && lastActuationFault && !lastActuationFault.quarantined
      ? formatActuationFault(lastActuationFault)
      : null;

  const status = name === "actuation" && recoveryReason ? t("session.recoveryNeeded")
    : !confirmed ? t("runtime.statusUnknown")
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

  return {
    status,
    parameters,
    active,
    available,
    connected,
    engineLinked,
    waitingForEngine,
    restartNeeded,
    recoveryReason,
    faultNotice,
    ...actions,
    notice: !changed && (isIndependentModule(name) || running) && noticeKey ? t(noticeKey) : null,
    reading: running && !!acquisition.data?.streaming,
    readingLabel: t(running && acquisition.data?.streaming ? "run.reading" : "run.notReading"),
    progress: runtimeState.uncertain ? t("feedback.confirming")
      : runtimeState.inProgress ? t("feedback.applying")
        : pendingModule ? t("feedback.busy") : null,
    heading: t("runtime.moduleStatus"),
  };
}
