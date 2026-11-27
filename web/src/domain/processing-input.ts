/** Pure decoder channel-mapping validation helpers (zero React or CSS dependencies). */
import type { ProcessingInput } from "../api/signal-config";
import type { Translate } from "../i18n";

export const DECLARED_SIGNAL_TYPES = ["eeg", "eog", "ecg", "emg", "misc"] as const;

export const emptyProcessingInput = (): ProcessingInput => ({ schema_version: 2, outputs: [] });

export function processingInputErrors(value: ProcessingInput | null, t: Translate): string[] {
  if (!value) return [];
  const errors: string[] = [];
  const names = value.outputs.map((output) => output.name);
  const sources = value.outputs.map((output) =>
    output.source_channel_index != null ? `row:${output.source_channel_index}` : `id:${output.source_channel_id}`,
  );
  if (names.some((name) => !name.trim())) errors.push(t("processing.emptyName"));
  if (new Set(names).size !== names.length) errors.push(t("processing.uniqueNames"));
  if (
    value.outputs.some(
      (output) =>
        (output.source_channel_id != null) === (output.source_channel_index != null) ||
        (output.source_channel_id != null && !output.source_channel_id.trim()),
    )
  ) {
    errors.push(t("processing.sourceError"));
  }
  if (
    value.outputs.some(
      (output) =>
        output.source_channel_index != null &&
        (!Number.isSafeInteger(output.source_channel_index) || output.source_channel_index < 0),
    )
  ) {
    errors.push(t("processing.sourceRowError"));
  }
  if (new Set(sources).size !== sources.length) errors.push(t("processing.uniqueSources"));
  if (value.outputs.some((output) => output.signal_type != null && !DECLARED_SIGNAL_TYPES.includes(output.signal_type))) {
    errors.push(t("processing.typeError"));
  }
  return errors;
}
