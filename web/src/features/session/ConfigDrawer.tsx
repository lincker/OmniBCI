/** Slide-over module configuration drawer unifying plugin selection, presets, and controls. */
import { useEffect, useState } from "react";
import {
  AcquisitionMetadata,
  acquisitionConnectionSchema,
  deriveAcquisitionObservationState,
  observedParameters,
  renderAcquisitionDimensions,
} from "../../AcquisitionMetadata";
import { selectionId, selectionKey, type ConfigurationModule } from "../../api/plugin-config";
import { useConsole } from "../../app/ConsoleProvider";
import { ConfigDialog } from "../../ConfigDialog";
import { emptyCurrentConfiguration } from "../../hooks/useCurrentConfiguration";
import { translatePluginName, useI18n } from "../../i18n";
import { ModuleRuntime } from "../../ModuleRuntime";
import { ProcessingInput, processingInputErrors } from "../../ProcessingInput";
import { SchemaForm, sameParameters, schemaErrors } from "../../SchemaForm";
import { Drawer } from "../../shared/ui";
import { DrawerAdvancedSettings } from "./DrawerAdvancedSettings";
import { PresetBar } from "./PresetBar";
import { MODULE_SLOTS, editorFromProfile, useDrawerCatalog } from "./useDrawerCatalog";

export function ConfigDrawer({
  module,
  initialSlot,
  onClose,
}: {
  module: ConfigurationModule | null;
  initialSlot?: string | null;
  onClose: () => void;
}) {
  const { t } = useI18n();
  const { engine, runtime, current, acquisition, runtimeControls } = useConsole();
  const slots = MODULE_SLOTS[module ?? "acquisition"];
  const [slotName, setSlotName] = useState(slots[0].slot);
  const slot = slots.find((s) => s.slot === slotName) ?? slots[0];
  const [filterSlot, setFilterSlot] = useState<string | null>(null);
  const editorSlot = slot.kind === "filter" && filterSlot && current.filterOrder.includes(filterSlot) ? filterSlot : slot.slot;

  const {
    definitions, profiles, definition, editor, setEditor, localBusy, error, setError,
    notice, setNotice, dialog, setDialog, reload, updateLoadedProfile, deleteLoadedProfile, promptSaveAs,
  } = useDrawerCatalog(module, slot, editorSlot, current);

  useEffect(() => {
    if (!module) return;
    const nextSlots = MODULE_SLOTS[module];
    setSlotName(initialSlot && nextSlots.some((s) => s.slot === initialSlot) ? initialSlot : nextSlots[0].slot);
    setFilterSlot(null); setError(""); setNotice(null);
  }, [module, initialSlot, setError, setNotice]);

  if (!module) return null;

  const currentState = current.modules[module];
  const busy = localBusy || (module === "acquisition" && acquisition.pending) || (!currentState.ready && !currentState.error);
  const noTrigger = slot.kind === "trigger" && editor.plugin === "";
  const pluginProfiles = profiles.filter((p) => p.kind === slot.kind && selectionKey(p.selection) === editor.plugin);
  const baseline = editor.profile ? editorFromProfile(editor.profile, definitions) : emptyCurrentConfiguration;
  const dirty = !!editor.profile && (!sameParameters(editor.parameters, baseline.parameters) || !sameParameters(editor.processingInput, baseline.processingInput));
  const fieldErrors = [
    ...(definition?.schema ? schemaErrors(definition.schema, editor.parameters, undefined, t) : []),
    ...(slot.kind === "decoder" ? processingInputErrors(editor.processingInput, t) : []),
  ];
  const saveDisabled = busy || !definition?.schema || fieldErrors.length > 0 || (slot.kind === "decoder" && !editor.processingInput);

  const sourceState = slot.kind === "acquisition"
    ? deriveAcquisitionObservationState({
        schema: definition?.schema, plugin: editor.plugin, parameters: editor.parameters,
        activation: currentState.activation, runtime, acquisition, engineAvailable: engine.data !== null && !engine.error,
      })
    : null;
  const parameterSchema = slot.kind === "acquisition" ? acquisitionConnectionSchema(definition?.schema) : definition?.schema;

  return (
    <Drawer
      open={true}
      title={slot.kind === "acquisition" ? t("profiles.acquisitionSource") : t(slot.label)}
      subtitle={t(`profiles.module.${module}`)}
      closeLabel={t("drawer.close")}
      onClose={onClose}
    >
      <div onKeyDown={(event) => {
        if ((event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey && event.key.toLowerCase() === "s") {
          event.preventDefault();
          if (noTrigger || saveDisabled || dialog) return;
          if (editor.profile) { if (dirty) void updateLoadedProfile(); } else promptSaveAs();
        }
      }}>
        {slots.length > 1 && (
          <div className="drawer-slot-tabs" role="tablist">
            {slots.map((item) => (
              <button key={item.slot} type="button" role="tab" aria-selected={slot.slot === item.slot} disabled={busy} onClick={() => setSlotName(item.slot)}>
                {t(item.label)}
              </button>
            ))}
          </div>
        )}

        {(error || currentState.error) && <p className="inline-message error" role="alert">{error || currentState.error}</p>}
        {notice && <p className="inline-message success" role="status">{t(notice)}</p>}

        <section className="drawer-section">
          <label className="setting-row">
            <span className="setting-label">{t("profiles.pluginAndVersion")}</span>
            <select
              aria-label={t("profiles.pluginAndVersion")}
              value={editor.plugin}
              disabled={busy}
              onChange={(e) => setEditor(e.target.value === "" ? { ...emptyCurrentConfiguration, sourceOrigin: "new" } : editorFromProfile(undefined, definitions, e.target.value, profiles))}
            >
              {slot.kind === "trigger" && <option value="">{t("profiles.noTrigger")}</option>}
              {definitions.map((item) => (
                <option key={selectionKey(item.selection)} value={selectionKey(item.selection)}>
                  {translatePluginName(selectionId(item.selection), item.label, t)}
                  {item.available ? "" : t("profiles.platformUnavailable")}
                </option>
              ))}
            </select>
            {definition && <span className="setting-detail">v{definition.selection.version} · {definition.selection.package_id}/{definition.selection.contribution_id}</span>}
          </label>
        </section>

        {!noTrigger && (
          <PresetBar
            editor={editor} profiles={pluginProfiles} dirty={dirty} busy={busy} saveDisabled={saveDisabled} canReset={!!definition?.schema}
            onSelectProfile={(id) => setEditor(editorFromProfile(pluginProfiles.find((p) => p.profile_id === id), definitions, editor.plugin, profiles))}
            onSave={() => void updateLoadedProfile()} onSaveAs={promptSaveAs} onDelete={deleteLoadedProfile}
            onReset={() => setEditor(editorFromProfile(undefined, definitions, editor.plugin, profiles))}
          />
        )}

        {slot.kind === "filter" && (
          <section className="drawer-section">
            <h3>{t("profiles.filterChain")}</h3>
            <ol className="filter-chain">
              {current.filterOrder.map((fSlot, idx) => (
                <li key={fSlot}>
                  <button type="button" aria-pressed={editorSlot === fSlot} onClick={() => setFilterSlot(fSlot)}>
                    {t("profiles.editFilter", { index: idx + 1 })} · {current.entries[fSlot]?.selection?.package_id}
                  </button>
                  <button type="button" onClick={() => current.setFilterOrder(current.filterOrder.filter((s) => s !== fSlot))}>{t("profiles.remove")}</button>
                </li>
              ))}
            </ol>
            {editorSlot === "processing.filters" && (
              <button type="button" className="primary" disabled={saveDisabled} onClick={() => {
                const nextSlot = `processing.filter.${crypto.randomUUID()}`;
                current.set(nextSlot, editor); current.setFilterOrder([...current.filterOrder, nextSlot]); setFilterSlot(nextSlot);
              }}>{t("profiles.addFilter")}</button>
            )}
          </section>
        )}

        {!noTrigger && (
          <section className="drawer-section">
            <h3>{t("profiles.currentConfiguration")}</h3>
            {parameterSchema
              ? <SchemaForm schema={parameterSchema} value={editor.parameters} disabled={busy} onChange={(parameters) => setEditor({ ...editor, parameters })} />
              : <p className="meta">{t("profiles.schemaRequired")}</p>}
          </section>
        )}

        {slot.kind === "decoder" && (
          <section className="drawer-section">
            <ProcessingInput
              value={editor.processingInput} busy={busy} configurationRevision={currentState.activation?.revision ?? ""}
              decoderSelection={definition?.selection} channelRequirements={definition?.channel_requirements}
              onChange={(processingInput) => setEditor({ ...editor, requiresProcessingInputReview: false, processingInput })}
            />
          </section>
        )}

        {slot.kind === "acquisition" && sourceState && (
          <section className="drawer-section">
            {renderAcquisitionDimensions({
              schema: definition?.schema, sourceMode: editor.sourceOrigin ?? (editor.profile ? "profile" : "new"),
              parameters: editor.parameters, disabled: busy, onChange: (parameters) => setEditor({ ...editor, parameters }), t,
            })}
            <AcquisitionMetadata
              value={sourceState.visibleMetadata} busy={busy} canRead={sourceState.canRead}
              readHint={t(sourceState.sourceStatus?.streaming ? "profiles.stopBeforeRead" : sourceState.canRead ? "profiles.readReady" : "profiles.connectBeforeRead")}
              onRead={() => void acquisition.inspect.run()} canUseObserved={sourceState.canUseObserved} showComparison={true}
              onUseObserved={sourceState.reportedSource && sourceState.sourceSelected && sourceState.visibleMetadata
                ? () => setEditor({ ...editor, parameters: observedParameters(sourceState.visibleMetadata!, definition?.schema, editor.parameters) })
                : undefined}
            />
          </section>
        )}

        <DrawerAdvancedSettings
          module={module} profile={editor.profile} busy={busy} current={current} runtime={runtime}
          onProfileRestored={(restored) => { setEditor(editorFromProfile(restored, definitions)); void reload(); }}
        />

        <section className="drawer-section">
          <h3>{t("drawer.runtimeControl")}</h3>
          <ModuleRuntime module={module} controls={runtimeControls} disabled={busy} actions="all" />
        </section>

        {dialog && <ConfigDialog {...dialog} onCancel={() => setDialog(null)} />}
      </div>
    </Drawer>
  );
}
