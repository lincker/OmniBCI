/** Effector target-to-action binding editor, the actuation analogue of the decoder channel mapping. */
import { useEffect, useState } from "react";
import { pluginConfigApi as api, selectionId, selectionKey, type PluginDefinition, type PluginSelection } from "../../api/plugin-config";
import { bindTarget, targetMappingErrors, type EffectorAction, type TargetMapping } from "../../domain/target-mapping";
import { translatePluginName, useI18n } from "../../i18n";

export function TargetMappingEditor({ value, busy, actions, decoderSelection, onChange }: {
  value: TargetMapping;
  busy: boolean;
  actions: EffectorAction[];
  decoderSelection?: PluginSelection | null;
  onChange: (value: TargetMapping) => void;
}) {
  const { t } = useI18n();
  const [decoder, setDecoder] = useState<PluginDefinition | null>(null);
  const [newTarget, setNewTarget] = useState("");
  const [newAction, setNewAction] = useState("");
  const decoderKey = decoderSelection ? selectionKey(decoderSelection) : "";

  useEffect(() => {
    let cancelled = false;
    setDecoder(null);
    if (!decoderKey) return;
    api.catalog("decoder")
      .then((definitions) => { if (!cancelled) setDecoder(definitions.find((item) => selectionKey(item.selection) === decoderKey) ?? null); })
      .catch(() => { if (!cancelled) setDecoder(null); });
    return () => { cancelled = true; };
  }, [decoderKey]);

  const declared = decoder?.targets ?? [];
  const bindings = value.bindings ?? [];
  const labels = new Map(declared.map((target) => [target.target_id, target.label]));
  const targetIds = [...new Set([...declared.map((target) => target.target_id), ...bindings.map((binding) => binding.target_id)])]
    .sort((a, b) => a - b);
  const actionFor = (targetId: number) => bindings.find((binding) => binding.target_id === targetId)?.action_id ?? "";
  const targetName = (targetId: number) => labels.has(targetId) ? `${targetId} · ${labels.get(targetId)}` : String(targetId);
  const errors = targetMappingErrors(value, actions, t);
  const trimmedTarget = newTarget.trim();
  const manualId = /^\d+$/.test(trimmedTarget) ? Number(trimmedTarget) : Number.NaN;
  const manualAction = actions.some((action) => action.action_id === newAction)
    ? newAction
    : (actions[0]?.action_id ?? "");
  const canAdd = !busy && Number.isSafeInteger(manualId) && manualId >= 0
    && !targetIds.includes(manualId) && !!manualAction;

  return <div className="setting-group processing-input"><h2>{t("targets.heading")}</h2>
    <div className="mapping-content">
      <p className="setting-description">{t("targets.intro")}</p>
      {decoder && <p className="setting-description">{t("targets.decoderSource", { decoder: translatePluginName(selectionId(decoder.selection), decoder.label, t) })}</p>}
      {(!decoder || !declared.length) && <p className="setting-description">{t("targets.noDecoderTargets")}</p>}
      {!actions.length ? <p className="inline-message error" role="alert">{t("targets.noActions")}</p> : <>
        {targetIds.length > 0 && <div className="mapping-table" role="region" aria-label={t("targets.heading")} tabIndex={0}>
          <table aria-label={t("targets.heading")}>
            <thead><tr><th scope="col">{t("targets.target")}</th><th scope="col">{t("targets.action")}</th><th scope="col" /></tr></thead>
            <tbody>{targetIds.map((targetId) => <tr key={targetId}>
              <th scope="row">{targetName(targetId)}</th>
              <td><select aria-label={t("targets.actionLabel", { target: targetName(targetId) })} disabled={busy} value={actionFor(targetId)}
                onChange={(event) => onChange(bindTarget(value, targetId, event.target.value || null))}>
                <option value="">{t("targets.unbound")}</option>
                {actionFor(targetId) && !actions.some((action) => action.action_id === actionFor(targetId))
                  && <option value={actionFor(targetId)}>{actionFor(targetId)}</option>}
                {actions.map((action) => <option key={action.action_id} value={action.action_id} title={action.description ?? undefined}>{action.label}</option>)}
              </select></td>
              <td>{!labels.has(targetId) && <button disabled={busy} aria-label={t("targets.removeLabel", { target: targetName(targetId) })}
                onClick={() => onChange(bindTarget(value, targetId, null))}>{t("targets.remove")}</button>}</td>
            </tr>)}</tbody>
          </table>
        </div>}
        <p className="setting-description" role="status">{t("targets.boundCount", { count: bindings.length, total: targetIds.length })}</p>
        <div className="mapping-add">
          <span>{t("targets.addTarget")}</span>
          <input type="text" inputMode="numeric" aria-label={t("targets.addTarget")} disabled={busy} value={newTarget}
            onChange={(event) => setNewTarget(event.target.value)} />
          <select aria-label={t("targets.action")} disabled={busy} value={manualAction} onChange={(event) => setNewAction(event.target.value)}>
            {actions.map((action) => <option key={action.action_id} value={action.action_id}>{action.label}</option>)}
          </select>
          <button disabled={!canAdd} onClick={() => { onChange(bindTarget(value, manualId, manualAction)); setNewTarget(""); }}>{t("targets.add")}</button>
        </div>
      </>}
      {errors.map((message) => <p className="inline-message error" key={message} role="alert">{message}</p>)}
    </div>
  </div>;
}
