/** Stimulation trial trigger panel displayed on the Session workspace. */
import { useEffect, useRef, useState } from "react";
import { useConsole } from "../../app/ConsoleProvider";
import { pluginConfigApi, selectionId, selectionKey, type PluginDefinition } from "../../api/plugin-config";
import {
  MAX_TRIALS,
  buildTrialBatch,
  deriveSequenceSummary,
  readTrialControls,
  type TrialControl,
  type TrialValidationError,
} from "../../domain/trial-plan";
import { translateControlLabel, translatePluginName, useI18n, type TranslationKey, type TranslationParams } from "../../i18n";

export function TrialPanel() {
  const { t } = useI18n();
  const { current, runtimeControls } = useConsole();
  const currentRef = useRef(current);
  currentRef.current = current;
  const { stimulation, trigger, operationReason, currentReason, readyFor, matches } = runtimeControls;

  const [selectedParadigm, setSelectedParadigm] = useState<PluginDefinition | null>(null);
  const [controls, setControls] = useState<Record<string, TrialControl>>({});
  const [loadError, setLoadError] = useState<string | { key: TranslationKey; params?: TranslationParams } | null>(null);
  const [controlValues, setControlValues] = useState<Record<string, string>>({});
  const [trialError, setTrialError] = useState<TrialValidationError | null>(null);
  const [controlsLoading, setControlsLoading] = useState(false);
  const [reloadCount, setReloadCount] = useState(0);

  const activation = current.modules.stimulation.activation;
  const paradigmBinding = activation?.bindings.find((item) => item.slot === "stimulation.paradigm");
  const paradigmKey = paradigmBinding ? selectionKey(paradigmBinding.selection) : null;
  const externalStimulation = matches("stimulation") && activation?.settings["STIMULATION.auto_spawn"] === false;
  const stimulationAvailable = stimulation.data !== null && !stimulation.error;
  const selectedParadigmId = selectedParadigm ? selectionId(selectedParadigm.selection) : "";

  useEffect(() => {
    let alive = true;
    setLoadError(null); setControlsLoading(!!paradigmKey);
    if (!paradigmKey) { setSelectedParadigm(null); setControls({}); return; }
    void pluginConfigApi.catalog("paradigm").then((paradigms) => {
      if (!alive) return;
      const paradigm = paradigms.find((item) => selectionKey(item.selection) === paradigmKey);
      setControlsLoading(false); setSelectedParadigm(paradigm ?? null);
      const entry = currentRef.current.get("stimulation.paradigm");
      const nextAvailable = paradigm?.available ?? false;
      if (entry?.selection && selectionKey(entry.selection) === paradigmKey && (entry.available !== nextAvailable || entry.schema !== paradigm?.schema)) {
        currentRef.current.set("stimulation.paradigm", { ...entry, available: nextAvailable, schema: paradigm?.schema });
      }
      try {
        const next = readTrialControls(paradigm?.controls);
        setControls((prev) => (JSON.stringify(prev) === JSON.stringify(next) ? prev : next));
      } catch (err) { setLoadError({ key: "run.invalidTrialControls", params: { detail: String(err) } }); }
    }).catch((err) => {
      if (alive) { setControlsLoading(false); setLoadError({ key: "run.trialControlsUnavailable", params: { detail: String(err) } }); }
    });
    return () => { alive = false; };
  }, [paradigmKey, reloadCount]);

  const controlsKey = JSON.stringify([selectedParadigm?.selection, controls]);
  useEffect(() => {
    setControlValues(Object.fromEntries(Object.entries(controls).map(([name, c]) => [
      name, c.default_sequence ?? (c.default == null ? "" : String(c.default)),
    ])));
    setTrialError(null);
  }, [controlsKey]);

  if (!paradigmKey && !stimulation.data?.active) {
    const reason = currentReason("stimulation") ?? t("run.reason.selectParadigm");
    return (
      <section className="card trial-panel-empty" aria-label={t("run.stimulation")}>
        <h2>
          <span>{t("run.stimulation")}</span>
          <span className="meta" role="status">{reason}</span>
        </h2>
        <p className="meta">{t("session.trialPanelEmpty")}</p>
        <div className="actions">
          <button type="button" className="primary" disabled title={reason}>
            {t("run.triggerTrial")}
          </button>
        </div>
      </section>
    );
  }

  const controlsBlocked = !!operationReason("stimulation");
  const paradigmUnavailable = !selectedParadigm || (!externalStimulation && !selectedParadigm.available);
  const trialControlsReady =
    readyFor("stimulation") && !!selectedParadigm && (externalStimulation || selectedParadigm.available) &&
    selectionKey(selectedParadigm.selection) === paradigmKey && !loadError && !controlsLoading &&
    matches("stimulation", true) && (!stimulation.data?.active || externalStimulation || stimulation.data.paradigm === selectedParadigmId);

  const awaitingLaunch = !stimulation.data?.active && !loadError && !controlsLoading && !paradigmUnavailable;
  const trialSetupReason = currentReason("stimulation") ?? (trialControlsReady || awaitingLaunch ? null
    : t(loadError ? "run.reason.trialControlsUnavailable" : paradigmUnavailable ? "run.reason.selectParadigm"
      : stimulation.data?.active && !matches("stimulation", true) ? "run.reason.selectionNotApplied" : "run.reason.paradigmMismatch"));

  const triggerReason = operationReason("stimulation") ?? (!stimulationAvailable ? t("run.reason.stimulationUnavailable") : null) ??
    trialSetupReason ?? (!stimulation.data?.active ? t(externalStimulation ? "run.reason.enableStimulation" : "run.reason.launchStimulation")
      : !stimulation.data.connected ? t("run.reason.connectStimulation") : null);

  const hasTrialCount = Object.values(controls).some((c) => c.field === "n_trials");
  const { sequenceControl, targetSequence, repetitions, totalTrials } = deriveSequenceSummary(controls, controlValues);
  const currentParadigm = stimulation.data?.paradigm || selectedParadigmId;
  const paradigmName = translatePluginName(currentParadigm, selectedParadigm && selectedParadigmId === currentParadigm ? selectedParadigm.label : currentParadigm || t("run.none"), t);

  const submitTrial = () => {
    if (controlsBlocked || !trialControlsReady || !stimulationAvailable || !stimulation.data?.active || !stimulation.data.connected) return;
    const outcome = buildTrialBatch(controls, controlValues);
    if (!outcome.ok) { setTrialError(outcome.error); return; }
    setTrialError(null);
    void trigger.run(outcome.n_trials, outcome.trial_params);
  };

  return (
    <section className="card" aria-label={t("run.stimulation")}>
      <h2>
        <span>{t("run.stimulation")} · {paradigmName}</span>
        {triggerReason && <span className="meta" role="status">{triggerReason}</span>}
      </h2>
      {loadError && (
        <div className="inline-message error">
          <p role="alert">{typeof loadError === "string" ? loadError : t(loadError.key, loadError.params)}</p>
          <button type="button" onClick={() => setReloadCount((v) => v + 1)}>{t("run.retryConfiguration")}</button>
        </div>
      )}
      <form className="actions trial-controls" onSubmit={(e) => { e.preventDefault(); submitTrial(); }}>
        {sequenceControl && (
          <div className="trial-sequence">
            <label className="control">
              <span className="meta">{t("run.targetSequence")}</span>
              <input
                type="text" required disabled={controlsBlocked} maxLength={100000} aria-describedby="session-sequence-help"
                aria-invalid={trialError === "sequence" || undefined}
                value={controlValues[sequenceControl[0]] ?? sequenceControl[1].default_sequence}
                onChange={(e) => { setControlValues({ ...controlValues, [sequenceControl[0]]: e.target.value }); setTrialError(null); }}
              />
            </label>
            <button type="button" disabled={controlsBlocked} onClick={() => {
              setControlValues({ ...controlValues, [sequenceControl[0]]: sequenceControl[1].default_sequence! }); setTrialError(null);
            }}>{t("run.resetSequence")}</button>
            <p className="meta" id="session-sequence-help">
              {t("run.sequenceHelp")}
              {sequenceControl[1].min != null && sequenceControl[1].max != null && <> {t("run.sequenceRange", { min: sequenceControl[1].min, max: sequenceControl[1].max })}</>}
            </p>
          </div>
        )}
        {!hasTrialCount && (
          <label className="control">
            <span className="meta">{t(sequenceControl ? "run.sequenceRepetitions" : "run.numberOfTrials")}</span>
            <input
              aria-label={t(sequenceControl ? "run.sequenceRepetitions" : "run.numberOfTrials")}
              type="number" required min={1} max={MAX_TRIALS} step={1} disabled={controlsBlocked}
              value={controlValues.n_trials ?? "1"} onChange={(e) => setControlValues({ ...controlValues, n_trials: e.target.value })}
            />
          </label>
        )}
        {Object.entries(controls).filter(([, c]) => c.default_sequence === undefined).map(([name, c]) => (
          <label key={name} className="control">
            <span className="meta">{sequenceControl && c.field === "n_trials" ? t("run.sequenceRepetitions") : translateControlLabel(name, String(c.label ?? name), t)}</span>
            <input
              type="number" required disabled={controlsBlocked} value={controlValues[name] ?? ""}
              min={c.min == null ? (c.field === "n_trials" ? 1 : undefined) : Number(c.min)}
              max={c.max == null ? (c.field === "n_trials" ? 10000 : undefined) : Number(c.max)}
              step={c.field === "n_trials" || c.field === "trial_params" || c.type === "int" ? 1 : "any"}
              onChange={(e) => setControlValues({ ...controlValues, [name]: e.target.value })}
            />
          </label>
        ))}
        <button
          type="submit" className="primary" title={triggerReason ?? undefined}
          disabled={controlsBlocked || !trialControlsReady || !stimulationAvailable || !stimulation.data?.active || !stimulation.data.connected}
        >{t("run.triggerTrial")}</button>
        {totalTrials !== undefined && (
          <p className={`trial-sequence-summary meta${totalTrials > MAX_TRIALS ? " error" : ""}`} aria-live="polite">
            {t("run.sequenceSummary", { targets: targetSequence!.length, repetitions, total: totalTrials })}
          </p>
        )}
      </form>
      {trialError && (
        <p className="inline-message error" role="alert">
          {trialError === "count" ? t(sequenceControl ? "run.invalidSequenceCount" : "run.invalidTrialCount")
            : trialError === "sequence" ? t("run.invalidSequence")
              : t("run.invalidControl", { label: translateControlLabel(trialError.name, trialError.label, t) })}
        </p>
      )}
      {trigger.error && <p className="inline-message error" role="alert"><strong>{t("run.triggerTrial")}:</strong> {trigger.error}</p>}
    </section>
  );
}
