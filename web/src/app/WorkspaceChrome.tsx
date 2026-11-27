/** Activity rail, settings navigation, interface preferences, and session failure banner helpers for App. */
import type { SessionRunnerController } from "../features/session/useSessionRunner";
import { useI18n, type Language, type Translate } from "../i18n";
import { WorkbenchIcon as Icon } from "../WorkbenchIcon";
import type { SettingsPageId, WorkspaceSpace } from "./routes";

export type Appearance = "system" | "light" | "dark";

const settingsPages: readonly [SettingsPageId, "app.general" | "app.logs", "settings" | "profile"][] = [
  ["general", "app.general", "settings"],
  ["logs", "app.logs", "profile"],
];

export function renderActivityRail(
  t: Translate,
  activeSpace: WorkspaceSpace,
  onNavigate: (space: WorkspaceSpace, settingsPage?: SettingsPageId) => void,
) {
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
        </button>
      </div>
    </nav>
  );
}

export function renderSettingsNavigation(
  t: Translate,
  page: SettingsPageId,
  onNavigatePage: (page: SettingsPageId) => void,
) {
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

export function renderInterfacePreferences(
  t: Translate,
  language: Language,
  setLanguage: (next: Language) => void,
  appearance: Appearance,
  setAppearance: (next: Appearance) => void,
) {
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

export function SessionFailureBanner({ runner }: { runner: SessionRunnerController }) {
  const { t } = useI18n();
  if (runner.failures.length === 0) return null;
  return (
    <div className="session-failure-banner" role="alert">
      <div>
        <strong className="error">{t("session.partialFailure")}</strong>
        <ul>{runner.failures.map((f) => <li key={f.id}><strong>{f.label}:</strong> {f.error}</li>)}</ul>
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
