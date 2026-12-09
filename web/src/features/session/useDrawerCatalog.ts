/** Drawer catalog, preset CRUD, and editor hydration state hook. */
import { useCallback, useEffect, useRef, useState } from "react";
import { stripObservedSourceDefaults } from "./AcquisitionMetadata";
import { errorMessage } from "../../api/client";
import {
  pluginConfigApi as api,
  selectionKey,
  type ConfigurationModule,
  type PluginDefinition,
  type PluginKind,
  type PluginProfile,
} from "../../api/plugin-config";
import type { ConfigDialogProps } from "../../shared/ui/ConfigDialog";
import {
  emptyCurrentConfiguration,
  type CurrentConfigurationController,
  type CurrentPluginConfiguration,
} from "../../hooks/useCurrentConfiguration";
import { useI18n, type TranslationKey } from "../../i18n";
import { emptyProcessingInput } from "./ProcessingInput";
import { emptyTargetMapping } from "../../domain/target-mapping";
import { initialSchemaValue } from "../../shared/ui/SchemaForm";

export type SlotSpec = { slot: string; kind: PluginKind; label: TranslationKey };

export const MODULE_SLOTS: Record<ConfigurationModule, SlotSpec[]> = {
  acquisition: [{ slot: "acquisition.source", kind: "acquisition", label: "profiles.slotSource" }],
  processing: [
    { slot: "processing.decoder", kind: "decoder", label: "profiles.slotDecoder" },
    { slot: "processing.epoch_detector", kind: "epoch_detector", label: "profiles.slotEpochDetector" },
    { slot: "processing.filters", kind: "filter", label: "profiles.slotFilters" },
  ],
  stimulation: [
    { slot: "stimulation.paradigm", kind: "paradigm", label: "profiles.slotParadigm" },
    { slot: "stimulation.trigger", kind: "trigger", label: "profiles.slotTrigger" },
  ],
  actuation: [{ slot: "actuation.effector", kind: "effector", label: "profiles.slotEffector" }],
};

export function editorFromProfile(
  profile: PluginProfile | undefined,
  definitions: PluginDefinition[],
  pluginKeyArg?: string,
  profiles: PluginProfile[] = [],
): CurrentPluginConfiguration {
  if (profile) {
    const def = definitions.find((d) => selectionKey(d.selection) === selectionKey(profile.selection));
    return {
      sourceOrigin: "profile",
      profile,
      selection: structuredClone(profile.selection),
      configurationVersion: profile.configuration_version,
      schema: def?.schema,
      available: def?.available ?? false,
      requiresProcessingInputReview: profile.kind === "decoder" && !profile.processing_input,
      plugin: selectionKey(profile.selection),
      name: profile.name,
      parameters: structuredClone(profile.parameters),
      processingInput: profile.processing_input
        ? { ...structuredClone(profile.processing_input), outputs: structuredClone(profile.processing_input.outputs ?? []) }
        : null,
      targetMapping: profile.target_mapping ? structuredClone(profile.target_mapping)
        : profile.kind === "effector" ? emptyTargetMapping() : null,
    };
  }
  const def =
    pluginKeyArg !== undefined
      ? definitions.find((d) => selectionKey(d.selection) === pluginKeyArg)
      : definitions.find((d) => d.schema && d.available) ?? definitions.find((d) => d.schema);
  const defaults = def?.schema ? (initialSchemaValue(def.schema) as Record<string, unknown>) : {};
  const plugin = pluginKeyArg ?? (def ? selectionKey(def.selection) : "");
  const existingNames = new Set(
    profiles.filter((p) => p.kind === def?.kind && selectionKey(p.selection) === plugin).map((p) => p.name),
  );
  let index = 1;
  while (existingNames.has(`new profile ${index}`)) index += 1;
  return {
    sourceOrigin: "new",
    profile: null,
    selection: def?.selection ?? null,
    configurationVersion: def?.configuration_version ?? undefined,
    schema: def?.schema,
    available: def?.available,
    plugin,
    name: `new profile ${index}`,
    parameters: stripObservedSourceDefaults(def?.schema, defaults),
    processingInput: def?.kind === "decoder" ? emptyProcessingInput() : null,
    targetMapping: def?.kind === "effector" ? emptyTargetMapping() : null,
  };
}

export function useDrawerCatalog(
  module: ConfigurationModule | null,
  slot: SlotSpec,
  editorSlot: string,
  current: CurrentConfigurationController,
) {
  const { t } = useI18n();
  const [definitions, setDefinitions] = useState<PluginDefinition[]>([]);
  const [profiles, setProfiles] = useState<PluginProfile[]>([]);
  const [localBusy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState<TranslationKey | null>(null);
  const [dialog, setDialog] = useState<Omit<ConfigDialogProps, "onCancel"> | null>(null);
  const loadGen = useRef(0);
  const currentRef = useRef(current);
  currentRef.current = current;

  const editor = current.entries[editorSlot] ?? emptyCurrentConfiguration;
  const setEditor = (next: CurrentPluginConfiguration) => currentRef.current.set(editorSlot, next);
  const definition = definitions.find((d) => selectionKey(d.selection) === editor.plugin);

  const reload = useCallback(async () => {
    if (!module) return;
    const gen = ++loadGen.current;
    setBusy(true);
    try {
      const [defs, profs] = await Promise.all([api.catalog(slot.kind), api.profiles(slot.kind)]);
      if (gen !== loadGen.current) return;
      setDefinitions(defs);
      setProfiles(profs);
      const existing = currentRef.current.get(slot.slot);
      if (existing?.selection) {
        const def = defs.find((d) => selectionKey(d.selection) === existing.plugin);
        const prof = existing.profile ? profs.find((p) => p.profile_id === existing.profile!.profile_id) ?? existing.profile : null;
        currentRef.current.set(slot.slot, { ...existing, profile: prof, schema: def?.schema ?? null, available: def?.available ?? false });
      } else if (slot.kind !== "trigger") {
        currentRef.current.set(slot.slot, editorFromProfile(undefined, defs, undefined, profs));
      }
      if (module === "processing" && slot.slot !== "processing.epoch_detector" && !currentRef.current.get("processing.epoch_detector")?.selection) {
        try {
          const [edDefs, edProfs] = await Promise.all([api.catalog("epoch_detector"), api.profiles("epoch_detector")]);
          if (gen === loadGen.current && !currentRef.current.get("processing.epoch_detector")?.selection) {
            const fallback = editorFromProfile(undefined, edDefs, undefined, edProfs);
            if (fallback.selection) currentRef.current.set("processing.epoch_detector", fallback);
          }
        } catch {
          // Keep decoder editing usable even if epoch detector catalog lookup fails.
        }
      }
      setError("");
    } catch (cause) {
      if (gen === loadGen.current) setError(errorMessage(cause));
    } finally {
      if (gen === loadGen.current) setBusy(false);
    }
  }, [module, slot.kind, slot.slot]);

  useEffect(() => { void reload(); }, [reload]);

  const saveProfile = async (name: string) => {
    if (!definition) return;
    setBusy(true); setError("");
    try {
      const saved = await api.create(
        slot.kind,
        definition.selection,
        name,
        editor.parameters,
        slot.kind === "decoder" ? editor.processingInput ?? undefined : undefined,
        slot.kind === "effector" ? editor.targetMapping ?? undefined : undefined,
      );
      if (saved) {
        const profs = await api.profiles(slot.kind);
        setProfiles(profs);
        setEditor(editorFromProfile(saved, definitions));
        setNotice("profiles.saved");
      }
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  };

  const updateLoadedProfile = async () => {
    if (!editor.profile) return;
    setBusy(true); setError("");
    try {
      const updated = await api.update(
        editor.profile,
        editor.profile.name,
        editor.parameters,
        slot.kind === "decoder" ? editor.processingInput : undefined,
        slot.kind === "effector" ? editor.targetMapping ?? emptyTargetMapping() : undefined,
      );
      if (updated) {
        const profs = await api.profiles(slot.kind);
        setProfiles(profs);
        setEditor(editorFromProfile(updated, definitions));
        setNotice("profiles.profileUpdated");
      }
    } catch (cause) { setError(errorMessage(cause)); }
    finally { setBusy(false); }
  };

  const deleteLoadedProfile = () => {
    if (!editor.profile) return;
    const target = editor.profile;
    setDialog({
      title: t("profiles.deleteProfile"),
      message: t("profiles.deletePrompt", { name: target.name }),
      confirmLabel: t("profiles.deleteProfile"),
      onConfirm: () => {
        setDialog(null);
        setBusy(true);
        void api.delete(target).then(async () => {
          const profs = await api.profiles(slot.kind);
          setProfiles(profs);
          setEditor(editorFromProfile(undefined, definitions, editor.plugin, profs));
          setNotice("profiles.deleted");
        }).catch((cause: unknown) => setError(errorMessage(cause))).finally(() => setBusy(false));
      },
    });
  };

  const promptSaveAs = () =>
    setDialog({
      title: t("profiles.save"),
      message: t("profiles.saveHelp"),
      confirmLabel: t("profiles.create"),
      initialValue: editor.profile ? t("profiles.copyName", { name: editor.profile.name }) : editor.name || "preset 1",
      onConfirm: (name) => { setDialog(null); void saveProfile(name); },
    });

  return {
    definitions,
    profiles,
    definition,
    editor,
    setEditor,
    localBusy,
    error,
    setError,
    notice,
    setNotice,
    dialog,
    setDialog,
    reload,
    updateLoadedProfile,
    deleteLoadedProfile,
    promptSaveAs,
  };
}
