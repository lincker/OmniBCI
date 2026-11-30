/** Consolidated Results page: decoded trials, paginated epochs, and stimulation acks. */
import { useConsole } from "../../app/ConsoleProvider";
import { EpochProcessing } from "./EpochProcessing";
import { MAX_ACKS } from "../../hooks/useResultsFeed";
import { useI18n } from "../../i18n";
import { Disclosure } from "../../shared/ui";
import { TrialResults } from "./TrialResults";
import { WorkbenchIcon as Icon } from "../../shared/ui/WorkbenchIcon";

export function ResultsPage({ onOpenSession }: { onOpenSession: () => void }) {
  const { t } = useI18n();
  const { feed, runtimeControls } = useConsole();

  return (
    <div className="runtime-content">
      <div className="breadcrumbs">
        {t("app.results")} <Icon name="chevron" /> {t("app.liveResults")}
      </div>
      <header className="editor-heading">
        <div>
          <p className="eyebrow">{t("app.liveData")}</p>
          <h1 tabIndex={-1}>{t("app.trialResults")}</h1>
          <p>{t("app.resultsDescription")}</p>
        </div>
        <button type="button" onClick={onOpenSession}>
          <Icon name="play" />
          {t("app.session")}
        </button>
      </header>
      {feed.error && <p className="error" role="alert">{feed.error}</p>}
      <section className="card">
        <h2>
          {t("app.results")} <span className="count">{feed.trials.length}</span>
        </h2>
        <TrialResults trials={feed.trials} generation={feed.generation} stale={!!feed.error} />
      </section>

      <EpochProcessing disabled={!!runtimeControls.operationReason("processing")} />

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
  );
}
