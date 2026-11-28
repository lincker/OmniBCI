/** Unified Preset selector bar replacing duplicated sidebar profile lists. */
import type { PluginProfile } from "../../api/plugin-config";
import type { CurrentPluginConfiguration } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";

export function PresetBar({
  editor,
  profiles,
  dirty,
  busy,
  saveDisabled,
  canReset,
  onSelectProfile,
  onSave,
  onSaveAs,
  onDelete,
  onReset,
}: {
  editor: CurrentPluginConfiguration;
  profiles: PluginProfile[];
  dirty: boolean;
  busy: boolean;
  saveDisabled: boolean;
  canReset: boolean;
  onSelectProfile: (profileId: string) => void;
  onSave: () => void;
  onSaveAs: () => void;
  onDelete: () => void;
  onReset: () => void;
}) {
  const { t } = useI18n();
  return (
    <div className="preset-bar" role="region" aria-label={t("drawer.preset")}>
      <div className="preset-bar-row">
        <label className="setting-label" htmlFor="drawer-preset-select">
          {t("drawer.preset")}
          {dirty && <span className="ui-pill ui-pill-warn">{t("drawer.modified")}</span>}
        </label>
        <select
          id="drawer-preset-select"
          aria-label={t("profiles.profile")}
          value={editor.profile?.profile_id ?? ""}
          disabled={busy || !editor.plugin}
          onChange={(event) => onSelectProfile(event.target.value)}
        >
          {!editor.profile && <option value="">{t("profiles.newUnsaved")}</option>}
          {profiles.map((profile) => (
            <option key={profile.profile_id} value={profile.profile_id}>
              {profile.name}
            </option>
          ))}
        </select>
      </div>
      <div className="preset-bar-row">
        {editor.profile && (
          <button
            type="button"
            className={dirty ? "primary" : undefined}
            disabled={saveDisabled || !dirty}
            onClick={onSave}
          >
            {t("drawer.save")}
          </button>
        )}
        <button type="button" disabled={saveDisabled} onClick={onSaveAs}>
          {t("drawer.saveAs")}
        </button>
        <button type="button" disabled={busy || !canReset} onClick={onReset}>
          {t("drawer.reset")}
        </button>
        {editor.profile && (
          <button type="button" className="text-button danger" disabled={busy} onClick={onDelete}>
            {t("profiles.deleteProfile")}
          </button>
        )}
      </div>
    </div>
  );
}
