/** Collapsible module host settings and revision history inside ConfigDrawer. */
import type { ConfigurationModule, PluginProfile } from "../../api/plugin-config";
import { ConfigurationHistory } from "../../ConfigurationHistory";
import type { CurrentConfigurationController } from "../../hooks/useCurrentConfiguration";
import type { RuntimeConfiguration } from "../../hooks/useRuntimeConfiguration";
import { useI18n } from "../../i18n";
import { Disclosure } from "../../shared/ui";

const parseNumericInput = (raw: string): number | "" => (raw === "" ? "" : Number(raw));

export function DrawerAdvancedSettings({
  module,
  profile,
  busy,
  current,
  runtime,
  validationError,
  embedded = false,
  onProfileRestored,
}: {
  module: ConfigurationModule;
  profile: PluginProfile | null;
  busy: boolean;
  current: CurrentConfigurationController;
  runtime: RuntimeConfiguration;
  validationError?: string | null;
  embedded?: boolean;
  onProfileRestored: (restored: PluginProfile) => void;
}) {
  const { t } = useI18n();
  const moduleSettings = current.settings[module] ?? {};
  const prefix = module.toUpperCase();
  const settingAlert =
    validationError && !validationError.startsWith("Configure the decoder input") ? validationError : null;

  const content = (
    <>
      {settingAlert && <p className="inline-message error" role="alert">{settingAlert}</p>}

      {module === "processing" && (
        <>
          <label className="setting-row">
            <span className="setting-label">{t("settings.baselineDuration")}</span>
            <input
              aria-label={t("settings.baselineDuration")}
              type="number"
              min={0}
              step="any"
              disabled={busy}
              value={String(moduleSettings["ALGORITHM.baseline_duration"] ?? 0)}
              onChange={(e) => current.setSetting("processing", "ALGORITHM.baseline_duration", parseNumericInput(e.target.value))}
            />
          </label>
          <p className="setting-description">{t("settings.preTriggerDescription")}</p>
        </>
      )}

      {(module === "stimulation" || module === "actuation") && (
        <>
          <label className="setting-row">
            <span className="setting-label">{t("profiles.runMode")}</span>
            <select
              disabled={busy}
              value={moduleSettings[`${prefix}.auto_spawn`] === false ? "external" : "managed"}
              onChange={(e) => current.setSetting(module, `${prefix}.auto_spawn`, e.target.value === "managed")}
            >
              <option value="managed">{t("profiles.managedProcess")}</option>
              <option value="external">{t("profiles.externalNode")}</option>
            </select>
          </label>
          {module === "stimulation" && (
            <label className="setting-row">
              <span className="setting-label">{t("profiles.renderer")}</span>
              <select
                aria-label={t("profiles.renderer")}
                disabled={busy}
                value={String(moduleSettings["STIMULATION.renderer"] ?? "moderngl")}
                onChange={(e) => current.setSetting("stimulation", "STIMULATION.renderer", e.target.value)}
              >
                <option value="moderngl">ModernGL</option>
                <option value="pyopengl">PyOpenGL</option>
              </select>
            </label>
          )}
          <label className="setting-row">
            <span className="setting-label">{t("profiles.listenAddress")}</span>
            <input
              aria-label={t("profiles.listenAddress")}
              type="text"
              disabled={busy}
              value={String(moduleSettings[`${prefix}.server_ip`] ?? "127.0.0.1")}
              onChange={(e) => current.setSetting(module, `${prefix}.server_ip`, e.target.value)}
            />
          </label>
          <label className="setting-row">
            <span className="setting-label">{t("profiles.listenPort")}</span>
            <input
              aria-label={t("profiles.listenPort")}
              type="number"
              min={1}
              max={65535}
              disabled={busy}
              value={String(moduleSettings[`${prefix}.server_port`] ?? (module === "stimulation" ? 8765 : 8001))}
              onChange={(e) => current.setSetting(module, `${prefix}.server_port`, parseNumericInput(e.target.value))}
            />
          </label>
          <p className="setting-description">{t("profiles.listenerHint")}</p>
          {module === "actuation" && (
            <>
              <label className="setting-row">
                <span className="setting-label">{t("profiles.watchdogTimeout")}</span>
                <input
                  aria-label={t("profiles.watchdogTimeout")}
                  type="number"
                  min={0}
                  step="any"
                  disabled={busy}
                  value={String(moduleSettings["ACTUATION.watchdog_timeout_s"] ?? 1)}
                  onChange={(e) => current.setSetting("actuation", "ACTUATION.watchdog_timeout_s", parseNumericInput(e.target.value))}
                />
              </label>
              <label className="setting-row">
                <span className="setting-label">{t("profiles.maxCommandAge")}</span>
                <input
                  aria-label={t("profiles.maxCommandAge")}
                  type="number"
                  min={0}
                  step="any"
                  disabled={busy}
                  value={String(moduleSettings["ACTUATION.max_command_age_s"] ?? 0)}
                  onChange={(e) => current.setSetting("actuation", "ACTUATION.max_command_age_s", parseNumericInput(e.target.value))}
                />
              </label>
              <p className="setting-description">{t("profiles.commandAgeHint")}</p>
            </>
          )}
        </>
      )}

      <ConfigurationHistory
        module={module}
        profile={profile}
        runtime={runtime}
        onProfileRestored={onProfileRestored}
      />
    </>
  );

  if (embedded) return content;
  return (
    <Disclosure title={t("drawer.advanced")} className="drawer-section">
      {content}
    </Disclosure>
  );
}
