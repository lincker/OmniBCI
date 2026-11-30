/** Activity rail, settings navigation, interface preferences, and session failure banner components. */
import { useConsole } from "./ConsoleProvider";
import type { SessionRunnerController } from "../features/session/useSessionRunner";
import { useI18n, type Language } from "../i18n";
import { WorkbenchIcon as Icon } from "../shared/ui/WorkbenchIcon";
import type { SettingsPageId, WorkspaceSpace } from "./routes";

export type Appearance = "system" | "light" | "dark";

const settingsPages: readonly [SettingsPageId, "app.general" | "app.logs", "settings" | "profile"][] = [
  ["general", "app.general", "settings"],
  ["logs", "app.logs", "profile"],
];

export function ActivityRail({
  activeSpace,
  onNavigate,
}: {
  activeSpace: WorkspaceSpace;
  onNavigate: (space: WorkspaceSpace, settingsPage?: SettingsPageId) => void;
}) {
  const { t } = useI18n();
  return (
    <nav className="activity-bar" aria-label={t("app.workspaces")}>
      {([["session", "app.session", "play"], ["results", "app.results", "results"], ["plugins", "app.plugins", "plug"]] as const).map(([space, label, icon]) => (
        <button
          key={space}
          className={`activity-item ${activeSpace === space ? "selected" : ""}`}
          aria-label={t(label)}
          title={t(label)}
          aria-current={activeSpace === space ? "page" : undefined}
          onClick={() => onNavigate(space)}
        >
          <Icon name={icon} />
          <span className="activity-label">{t(label)}</span>
        </button>
      ))}
      <div className="activity-bottom">
        <button
          className={`activity-item ${activeSpace === "settings" ? "selected" : ""}`}
          aria-label={t("app.settings")}
          title={t("app.settings")}
          aria-current={activeSpace === "settings" ? "page" : undefined}
          onClick={() => onNavigate("settings", "general")}
        >
          <Icon name="gear" />
          <span className="activity-label">{t("app.settings")}</span>
        </button>
      </div>
    </nav>
  );
}

export function SettingsNavigation({
  page,
  onNavigatePage,
}: {
  page: SettingsPageId;
  onNavigatePage: (page: SettingsPageId) => void;
}) {
  const { t } = useI18n();
  return (
    <>
      <div className="explorer-heading">{t("app.preferences")}</div>
      <nav className="workspace-navigation" aria-label={t("app.settingsPages")}>
        {settingsPages.map(([id, label, icon]) => (
          <button
            key={id}
            className={`explorer-item ${page === id ? "selected" : ""}`}
            aria-current={page === id ? "page" : undefined}
            onClick={() => onNavigatePage(id)}
          >
            <Icon name={icon} /><span>{t(label)}</span>
          </button>
        ))}
      </nav>
    </>
  );
}

export function InterfacePreferences({
  language,
  setLanguage,
  appearance,
  setAppearance,
}: {
  language: Language;
  setLanguage: (next: Language) => void;
  appearance: Appearance;
  setAppearance: (next: Appearance) => void;
}) {
  const { t } = useI18n();
  return (
    <div className="setting-group">
      <h2>{t("app.interface")}</h2>
      <label className="setting-row">
        <span className="setting-label">{t("app.language")}</span>
        <select aria-label={t("app.interfaceLanguage")} value={language} onChange={(e) => setLanguage(e.target.value as Language)}>
          <option value="en">English</option><option value="zh">中文</option>
        </select>
      </label>
      <label className="setting-row">
        <span className="setting-label">{t("app.appearance")}</span>
        <select aria-label={t("app.appearance")} value={appearance} onChange={(e) => setAppearance(e.target.value as Appearance)}>
          <option value="system">{t("app.system")}</option><option value="light">{t("app.light")}</option><option value="dark">{t("app.dark")}</option>
        </select>
      </label>
    </div>
  );
}

export function SessionFailureBanner({ runner: runnerProp }: { runner?: SessionRunnerController } = {}) {
  const { t } = useI18n();
  const consoleCtx = useConsole();
  const runner = runnerProp ?? consoleCtx.runner;
  if (!runner || runner.failures.length === 0) return null;
  return (
    <div className="session-failure-banner" role="alert">
      <div>
        <strong className="error">{t("session.partialFailure")}</strong>
        <ul>{runner.failures.map((f) => <li key={f.id}><strong>{f.label}:</strong> {f.error}</li>)}</ul>
        {runner.skipped.length > 0 && (
          <p className="meta">
            {t("session.skippedAfterEngine", { modules: runner.skipped.map((s) => s.label).join(", ") })}
          </p>
        )}
      </div>
      <div className="node-actions">
        <button type="button" className="primary" disabled={runner.phase !== "idle"} onClick={() => void runner.startSession()}>
          {t("session.retryFailed")}
        </button>
        <button type="button" onClick={runner.dismissFailures}>{t("session.dismissBanner")}</button>
      </div>
    </div>
  );
}
