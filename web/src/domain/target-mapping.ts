/** Pure effector target-mapping helpers (zero React or CSS dependencies). */
import type { components } from "../api/rest-types";
import type { Translate } from "../i18n";

export type TargetMapping = components["schemas"]["TargetMappingModel"];
export type TargetBinding = components["schemas"]["TargetBindingModel"];
export type EffectorAction = components["schemas"]["EffectorActionResponse"];
export type DecoderTarget = components["schemas"]["DecoderTargetResponse"];

export const emptyTargetMapping = (): TargetMapping => ({ schema_version: 1, bindings: [] });

/** Replace, add, or clear (actionId === null) the single action bound to a target. */
export function bindTarget(value: TargetMapping, targetId: number, actionId: string | null): TargetMapping {
  const bindings = (value.bindings ?? []).filter((binding) => binding.target_id !== targetId);
  if (actionId) bindings.push({ target_id: targetId, action_id: actionId });
  bindings.sort((a, b) => a.target_id - b.target_id);
  return { schema_version: 1, bindings };
}

export function targetMappingErrors(value: TargetMapping | null, actions: EffectorAction[] | undefined, t: Translate): string[] {
  if (!value) return [];
  const bindings = value.bindings ?? [];
  const errors: string[] = [];
  const targets = bindings.map((binding) => binding.target_id);
  if (targets.some((target) => !Number.isSafeInteger(target) || target < 0)) errors.push(t("targets.invalidTarget"));
  if (new Set(targets).size !== targets.length) errors.push(t("targets.duplicate"));
  if (actions) {
    const declared = new Set(actions.map((action) => action.action_id));
    if (bindings.some((binding) => !declared.has(binding.action_id))) errors.push(t("targets.unknownAction"));
  }
  return errors;
}
