/** Pure pipeline board and step phase derivation (v2 dependency topology). */
import type { ConfigurationModule } from "../api/plugin-config";
import type { Translate, TranslationKey } from "../i18n";

export type StepPhase = "done" | "working" | "failed" | "partial" | "waiting" | "unconfigured";

export interface ModuleSnapshotForPipeline {
  active: boolean;
  connected: boolean;
  reading: boolean;
  readingLabel: string;
  status: string;
  progress: string | null;
  waitingForEngine?: boolean;
  restartNeeded?: boolean;
  recoveryReason?: string | null;
  faultNotice?: string | null;
  startPending: boolean;
  stopPending: boolean;
  readPending?: boolean;
  stopReadPending?: boolean;
  hasError: boolean;
}

export interface PipelineStepView {
  id: ConfigurationModule;
  label: TranslationKey;
  slot: string;
  optional: boolean;
  inEngine: boolean;
  configured: boolean;
  done: boolean;
  phase: StepPhase;
  status: string;
  waitingForEngine: boolean;
  restartNeeded: boolean;
  recoveryReason: string | null;
  faultNotice: string | null;
}

export const PIPELINE_STEPS: readonly {
  id: ConfigurationModule;
  label: TranslationKey;
  slot: string;
  optional?: boolean;
  inEngine: boolean;
}[] = [
  { id: "acquisition", label: "run.acquisition", slot: "acquisition.source", inEngine: true },
  { id: "processing", label: "run.signalProcessing", slot: "processing.decoder", inEngine: true },
  { id: "stimulation", label: "run.stimulation", slot: "stimulation.paradigm", inEngine: false },
  { id: "actuation", label: "run.actuation", slot: "actuation.effector", optional: true, inEngine: false },
];

export function derivePipelineOverview(params: {
  configuredByModule: Record<ConfigurationModule, boolean>;
  modules: Record<ConfigurationModule, ModuleSnapshotForPipeline>;
  t: Translate;
}): {
  steps: PipelineStepView[];
} {
  const { configuredByModule, modules, t } = params;

  const steps: PipelineStepView[] = PIPELINE_STEPS.map((step) => {
    const state = modules[step.id];
    const configured = configuredByModule[step.id];
    const done = step.id === "acquisition" ? state.reading : state.active;
    const working =
      !!state.progress ||
      state.startPending ||
      state.stopPending ||
      !!state.readPending ||
      !!state.stopReadPending;
    const failed = state.hasError || Boolean(state.recoveryReason);
    const phase: StepPhase = failed
      ? "failed"
      : working
        ? "working"
        : !configured
          ? "unconfigured"
          : done
            ? "done"
            : state.active || state.connected
              ? "partial"
              : "waiting";
    const status =
      phase === "unconfigured"
        ? t("pipeline.notConfigured")
        : step.id === "acquisition" && state.active
          ? state.readingLabel
          : state.status;
    return {
      id: step.id,
      label: step.label,
      slot: step.slot,
      optional: !!step.optional,
      inEngine: step.inEngine,
      configured,
      done,
      phase,
      status,
      waitingForEngine: !!state.waitingForEngine,
      restartNeeded: !!state.restartNeeded,
      recoveryReason: state.recoveryReason ?? null,
      faultNotice: state.faultNotice ?? null,
    };
  });

  return { steps };
}
