/** Unified top header bar: brand, host connection slot, preflight chip, and one-click session control. */
import { useState, type ReactNode } from "react";
import type { ConfigurationModule } from "../api/plugin-config";
import { useConsole } from "./ConsoleProvider";
import { PreflightPopover } from "../features/session/PreflightPopover";
import { usePreflight } from "../features/session/usePreflight";
import { useI18n } from "../i18n";
import { WorkbenchIcon as Icon } from "../shared/ui/WorkbenchIcon";

export function TopBar({
  onConfigureModule,
  children,
}: {
  onConfigureModule: (module: ConfigurationModule, slot: string) => void;
  children?: ReactNode;
}) {
  const { t } = useI18n();
  const { connected, runner } = useConsole();
  const [preflightOpen, setPreflightOpen] = useState(false);
  const preflight = usePreflight();

  const handleStartClick = async () => {
    if (!preflight.hasRunnableModule || !runner) {
      setPreflightOpen(true);
      return;
    }
    setPreflightOpen(false);
    const outcome = await runner.startSession();
    if (outcome.planned === 0) setPreflightOpen(true);
  };

  return (
    <header className="title-bar">
      <span className="wordmark">
        <span className="brand-mark">Ω</span>OmniBCI
      </span>
      {children}
      <div className="topbar-actions">
        {runner?.notice && (
          <span className="ui-pill ui-pill-ok topbar-notice" role="status">
            <Icon name="check" />
            <span>{runner.notice}</span>
          </span>
        )}
        <PreflightPopover
          report={preflight}
          open={preflightOpen}
          onOpenChange={setPreflightOpen}
          onConfigure={onConfigureModule}
        />
        {runner && (runner.anyRunning || runner.phase === "stopping") ? (
          <button
            type="button"
            className="danger"
            disabled={!connected || runner.phase === "stopping"}
            onClick={() => void runner.stopSession()}
          >
            {runner.phase === "stopping" ? t("session.stoppingProgress") : t("session.stopSession")}
          </button>
        ) : (
          <button
            type="button"
            className="primary"
            disabled={!connected || runner?.phase === "starting"}
            onClick={() => void handleStartClick()}
          >
            <Icon name="play" />
            {runner?.phase === "starting" && runner.progress
              ? t("session.startingProgress", {
                  done: runner.progress.done,
                  total: runner.progress.total,
                  current: runner.progress.current,
                })
              : t("session.startSession")}
          </button>
        )}
      </div>
    </header>
  );
}
