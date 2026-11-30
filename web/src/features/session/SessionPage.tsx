/** Unified Session workspace combining pipeline configuration, execution, and live results. */
import type { ConfigurationModule } from "../../api/plugin-config";
import { useConsole } from "../../app/ConsoleProvider";
import { SessionFailureBanner } from "../../app/WorkspaceChrome";
import { EpochProcessing } from "../results/EpochProcessing";
import { MAX_ACKS } from "../../hooks/useResultsFeed";
import { useI18n } from "../../i18n";
import { LiveResults } from "../results/LiveResults";
import { Disclosure } from "../../shared/ui";
import { ConfigDrawer } from "./ConfigDrawer";
import { PipelineBoard } from "./PipelineBoard";
import { SignalPreviewCard } from "./SignalPreviewCard";
import { TrialPanel } from "./TrialPanel";
import "./Session.css";

export function SessionPage({
  activeDrawer,
  drawerSlot,
  onOpenModule,
  onCloseDrawer,
  onResults,
}: {
  activeDrawer: ConfigurationModule | null;
  drawerSlot?: string | null;
  onOpenModule: (module: ConfigurationModule, slot?: string) => void;
  onCloseDrawer: () => void;
  onResults: () => void;
}) {
  const { t } = useI18n();
  const { engine, acquisition, feed, runtimeControls } = useConsole();
  const allCoreRunning =
    !!engine.data?.running &&
    !!acquisition.data?.streaming &&
    !!engine.data?.processor_alive;

  return (
    <div className="session-page">
      <div className="session-main">
        <SessionFailureBanner />
        <header className="session-section-head">
          <h1 tabIndex={-1}>{t("session.pipelineTitle")}</h1>
          <span className="meta">
            {allCoreRunning ? t("session.pipelineRunning") : t("session.pipelineIdle")}
          </span>
        </header>

        <PipelineBoard activeDrawer={activeDrawer} onOpenModule={(mod) => onOpenModule(mod)} />
        <TrialPanel />
        <SignalPreviewCard />

        <Disclosure title={t("epoch.title")}>
          <EpochProcessing onResults={onResults} disabled={!!runtimeControls.operationReason("processing")} />
        </Disclosure>

        <Disclosure title={t("run.acknowledgements")} count={feed.acks.length} className="ack-panel">
          <p className="meta">{t("run.acknowledgementsScope", { limit: MAX_ACKS })}</p>
          {!feed.acks.length ? (
            <p className="meta">{t("run.acknowledgementsHelp")}</p>
          ) : (
            <ul className="acks">
              {feed.acks.map((ack, index) => (
                <li key={index}>
                  <code>{ack.command}</code>
                  {ack.trial_params &&
                    Object.entries(ack.trial_params).map(([key, value]) => (
                      <span key={key}>
                        {" "}
                        → {key}: {typeof value === "string" ? value : JSON.stringify(value)}
                      </span>
                    ))}
                  {" · "}
                  {ack.status === "ok" || ack.status === "error" ? t(`run.ack.${ack.status}`) : ack.status}
                  {ack.message && <span className="meta"> {ack.message}</span>}
                </li>
              ))}
            </ul>
          )}
        </Disclosure>
      </div>

      <div className="session-side">
        <LiveResults feed={feed} onResults={onResults} />
      </div>

      <ConfigDrawer module={activeDrawer} initialSlot={drawerSlot} onClose={onCloseDrawer} />
    </div>
  );
}
