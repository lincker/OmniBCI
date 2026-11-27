/** Pure preflight readiness checklist derivation (zero React dependencies). */
import type { ConfigurationModule } from "../api/plugin-config";
import type { ModuleConfigurationRequest } from "../api/runtime-config";
import type { CurrentPluginConfiguration } from "../hooks/useCurrentConfiguration";
import type { Translate } from "../i18n";
import { recordingPathMissing, validateModuleEntries } from "./module-state";

export type PreflightItemStatus = "ok" | "missing" | "optional";

export interface PreflightItem {
  id: ConfigurationModule;
  module: ConfigurationModule;
  slot: string;
  label: string;
  status: PreflightItemStatus;
  detail: string;
}

export interface PreflightReport {
  items: PreflightItem[];
  readyCount: number;
  requiredCount: number;
  allReady: boolean;
}

export function derivePreflightReport(params: {
  readyByModule: Record<ConfigurationModule, boolean>;
  conflictedByModule?: Partial<Record<ConfigurationModule, boolean>>;
  bindingsByModule: Record<ConfigurationModule, ModuleConfigurationRequest["bindings"]>;
  entries: Record<string, CurrentPluginConfiguration>;
  settings: Partial<Record<ConfigurationModule, Record<string, unknown>>>;
  validationError: (module: ConfigurationModule) => string | null;
  t: Translate;
}): PreflightReport {
  const { readyByModule, conflictedByModule, bindingsByModule, entries, settings, validationError, t } = params;

  const checkModule = (
    module: ConfigurationModule,
    mainSlot: string,
    label: string,
    missingMessage: string,
    optional = false,
  ): PreflightItem => {
    if (conflictedByModule?.[module]) {
      return { id: module, module, slot: mainSlot, label, status: "missing", detail: t("profiles.acceptedChanged") };
    }
    if (!readyByModule[module]) {
      return { id: module, module, slot: mainSlot, label, status: "missing", detail: t("run.loading") };
    }
    const bindings = bindingsByModule[module] ?? [];
    const main = bindings.find((item) => item.slot === mainSlot);
    if (!main) {
      return {
        id: module,
        module,
        slot: mainSlot,
        label,
        status: optional ? "optional" : "missing",
        detail: optional ? t("pipeline.optional") : missingMessage,
      };
    }
    if (module === "acquisition" && recordingPathMissing(main)) {
      return { id: module, module, slot: mainSlot, label, status: "missing", detail: t("run.missingRecording") };
    }
    if (module === "processing" && !bindings.some((item) => item.slot === "processing.epoch_detector")) {
      return {
        id: module,
        module,
        slot: "processing.epoch_detector",
        label,
        status: "missing",
        detail: t("run.reason.missingDetector"),
      };
    }
    const external = settings[module]?.[`${module.toUpperCase()}.auto_spawn`] === false;
    const issue = validateModuleEntries(validationError(module), bindings, entries, external, t);
    if (issue) {
      return { id: module, module, slot: mainSlot, label, status: "missing", detail: issue };
    }
    return {
      id: module,
      module,
      slot: mainSlot,
      label,
      status: "ok",
      detail: `${main.selection.package_id}/${main.selection.contribution_id}`,
    };
  };

  const items: PreflightItem[] = [
    checkModule("acquisition", "acquisition.source", t("run.acquisition"), t("run.reason.selectSource")),
    checkModule("processing", "processing.decoder", t("run.signalProcessing"), t("run.reason.selectDecoder")),
    checkModule("stimulation", "stimulation.paradigm", t("run.stimulation"), t("run.reason.selectParadigm")),
    checkModule("actuation", "actuation.effector", t("run.actuation"), t("run.reason.selectEffector"), true),
  ];

  const required = items.filter((item) => item.id !== "actuation" || item.status !== "optional");
  const readyCount = required.filter((item) => item.status === "ok").length;
  return {
    items,
    readyCount,
    requiredCount: required.length,
    allReady: readyCount === required.length,
  };
}
