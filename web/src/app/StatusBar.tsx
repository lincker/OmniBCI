/** Compact persistent bottom status bar showing feed, engine, and stream dimensions. */
import type { EngineStatus } from "../api/client";
import type { AcquisitionController } from "../hooks/useAcquisition";
import type { ProjectedStatusController } from "../hooks/usePoll";
import type { ResultsFeed } from "../hooks/useResultsFeed";
import { useI18n, type TranslationKey } from "../i18n";

export function StatusBar({
  feed,
  engine,
  acquisition,
  busy,
  dirty,
  spaceLabel,
}: {
  feed: ResultsFeed;
  engine: ProjectedStatusController<EngineStatus>;
  acquisition: AcquisitionController;
  busy: boolean;
  dirty: boolean;
  spaceLabel: TranslationKey;
}) {
  const { t } = useI18n();
  const engineRunning = engine.data?.running ?? false;
  return (
    <footer className="status-bar" aria-label={t("app.consoleStatus")}>
      <span className={`connection-status connection-${feed.connection}`}>
        <span className="status-dot" />
        {feed.connection === "open"
          ? t("app.connected")
          : feed.connection === "connecting"
            ? t("app.connecting")
            : t("app.disconnected")}
      </span>
      <span>
        {engine.error
          ? t("app.engineUnavailable")
          : !engine.data
            ? t("app.checkingEngine")
            : engineRunning
              ? t("app.engineRunning")
              : t("app.engineStopped")}
      </span>
      <span className="status-spacer" />
      {!engine.error && !acquisition.error && acquisition.data?.sample_rate != null && (
        <span>{acquisition.data.sample_rate} Hz</span>
      )}
      {!engine.error && !acquisition.error && acquisition.data?.channel_count != null && (
        <span className="status-source">
          {t("app.channels", { count: acquisition.data.channel_count })}
        </span>
      )}
      <span className="status-context">
        {busy ? t("app.working") : dirty ? t("app.unsaved") : t(spaceLabel)}
      </span>
    </footer>
  );
}
