/** Derive preflight readiness report from shared console configuration state. */
import { configurationModules, type ConfigurationModule } from "../../api/plugin-config";
import { useConsole } from "../../app/ConsoleProvider";
import { derivePreflightReport, type PreflightReport } from "../../domain/preflight";
import { currentBindings } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";

export interface PreflightView extends PreflightReport {
  /** True when at least one module is ready and eligible for partial or full session start. */
  hasRunnableModule: boolean;
}

export function usePreflight(): PreflightView {
  const { t } = useI18n();
  const { current, runtimeControls } = useConsole();

  const readyByModule = Object.fromEntries(
    configurationModules.map((mod) => [mod, runtimeControls.readyFor(mod)]),
  ) as Record<ConfigurationModule, boolean>;

  const conflictedByModule = Object.fromEntries(
    configurationModules.map((mod) => [mod, !!current.modules[mod].conflicted]),
  ) as Record<ConfigurationModule, boolean>;

  const bindingsByModule = Object.fromEntries(
    configurationModules.map((mod) => [
      mod,
      currentBindings(mod, current.entries, current.filterOrder, current.modules[mod].activation),
    ]),
  ) as Record<ConfigurationModule, ReturnType<typeof currentBindings>>;

  const report = derivePreflightReport({
    readyByModule,
    conflictedByModule,
    bindingsByModule,
    entries: current.entries,
    settings: current.settings,
    validationError: current.validationError,
    t,
  });

  return {
    ...report,
    hasRunnableModule: report.items.some((item) => item.status === "ok"),
  };
}
