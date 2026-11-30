/** Top-bar preflight readiness chip and popover with one-click drawer navigation. */
import { useState } from "react";
import type { ConfigurationModule } from "../../api/plugin-config";
import { useI18n } from "../../i18n";
import { Popover, StatusRing } from "../../shared/ui";
import { WorkbenchIcon as Icon } from "../../shared/ui/WorkbenchIcon";
import { usePreflight, type PreflightView } from "./usePreflight";

export function PreflightPopover({
  report: reportProp,
  open: controlledOpen,
  onOpenChange,
  onConfigure,
}: {
  report?: PreflightView;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  onConfigure: (module: ConfigurationModule, slot: string) => void;
}) {
  const { t } = useI18n();
  const [uncontrolledOpen, setUncontrolledOpen] = useState(false);
  const derivedReport = usePreflight();
  const report = reportProp ?? derivedReport;
  const open = controlledOpen ?? uncontrolledOpen;
  const setOpen = (next: boolean) => {
    if (onOpenChange) onOpenChange(next);
    else setUncontrolledOpen(next);
  };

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
          onClick={() => setOpen(!open)}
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
