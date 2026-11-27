/** Top-bar preflight readiness chip and popover with one-click drawer navigation. */
import { useState } from "react";
import { configurationModules, type ConfigurationModule } from "../../api/plugin-config";
import type { ConsoleContextValue } from "../../app/ConsoleProvider";
import { derivePreflightReport } from "../../domain/preflight";
import { currentBindings } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";
import { Popover, StatusRing } from "../../shared/ui";
import { WorkbenchIcon as Icon } from "../../WorkbenchIcon";

export function PreflightPopover({
  consoleCtx,
  onConfigure,
}: {
  consoleCtx: ConsoleContextValue;
  onConfigure: (module: ConfigurationModule, slot: string) => void;
}) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const { current, runtimeControls } = consoleCtx;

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

  const chipLabel = report.allReady
    ? t("preflight.ready")
    : t("preflight.count", { ready: report.readyCount, total: report.requiredCount });

  return (
    <Popover
      open={open}
      onClose={() => setOpen(false)}
      label={t("preflight.title")}
      trigger={
        <button
          type="button"
          className={`ui-pill ${report.allReady ? "ui-pill-ok" : "ui-pill-warn"}`}
          aria-expanded={open}
          onClick={() => setOpen((prev) => !prev)}
        >
          {report.allReady ? <Icon name="check" /> : <StatusRing tone="warn" />}
          <span>{chipLabel}</span>
        </button>
      }
    >
      <div className="preflight-popover-content">
        <div className="session-section-head">
          <strong>{t("preflight.title")}</strong>
          <span className="meta">
            {report.readyCount}/{report.requiredCount}
          </span>
        </div>
        <ul className="preflight-checklist">
          {report.items.map((item) => (
            <li key={item.id} className={`preflight-item preflight-${item.status}`}>
              <StatusRing
                tone={item.status === "ok" ? "ok" : item.status === "missing" ? "err" : "empty"}
              />
              <div className="preflight-item-text">
                <strong>{item.label}</strong>
                <span className="meta">{item.detail}</span>
              </div>
              <button
                type="button"
                className="text-button"
                onClick={() => {
                  setOpen(false);
                  onConfigure(item.module, item.slot);
                }}
              >
                {t("preflight.fix")}
              </button>
            </li>
          ))}
        </ul>
        <p className="meta preflight-foot">{t("preflight.hint")}</p>
      </div>
    </Popover>
  );
}
