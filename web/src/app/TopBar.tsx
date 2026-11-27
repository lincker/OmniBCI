/** Unified top header bar: brand, host connection slot, preflight chip, and one-click session control. */
import type { ReactNode } from "react";
import type { ConfigurationModule } from "../api/plugin-config";
import type { ConsoleContextValue } from "./ConsoleProvider";
import { PreflightPopover } from "../features/session/PreflightPopover";
import type { SessionRunnerController } from "../features/session/useSessionRunner";
import { useI18n, type TranslationKey } from "../i18n";
import { WorkbenchIcon as Icon } from "../WorkbenchIcon";

export function TopBar({
  connected,
  spaceLabel,
  consoleCtx,
  runner,
  onConfigureModule,
  children,
}: {
  connected: boolean;
  spaceLabel: TranslationKey;
  consoleCtx: ConsoleContextValue;
  runner: SessionRunnerController;
  onConfigureModule: (module: ConfigurationModule, slot: string) => void;
  children?: ReactNode;
}) {
  const { t } = useI18n();
  return (
    <header className="title-bar">
      <span className="wordmark">
        <span className="brand-mark">Ω</span>OmniBCI
      </span>
      {children}
      <div className="workspace-title">
        <Icon name="folder" />
        <span>{t("app.console")}</span>
        <span className="title-separator">/</span>
        <span>{t(spaceLabel)}</span>
      </div>
      <div className="topbar-actions">
        <PreflightPopover consoleCtx={consoleCtx} onConfigure={onConfigureModule} />
        {runner.anyRunning || runner.phase === "stopping" ? (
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
            disabled={!connected || runner.phase === "starting"}
            onClick={() => void runner.startSession()}
          >
            <Icon name="play" />
            {runner.phase === "starting" && runner.progress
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
