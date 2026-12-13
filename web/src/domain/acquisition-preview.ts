/** Pure acquisition preview selection parsing and exact value-key matching (zero React dependencies). */
import type { AcquisitionPreviewChunk, PreviewLimits, PreviewSelection } from "../api/client";
import type { Translate } from "../i18n";

export type PreviewForm = {
  rows: string;
  sampleStart: string;
  sampleCount: string;
  chunkCount: string;
  includeTrigger: boolean;
};

export type PreviewMatch = {
  chunk: AcquisitionPreviewChunk;
  row: number;
  column: number;
};

export type PreviewFieldKey =
  | "preview.field.row"
  | "preview.field.sampleStart"
  | "preview.field.sampleCount"
  | "preview.field.chunkCount"
  | "preview.field.chunkSequence";

export type PreviewValidationErrorDescriptor =
  | { key: "preview.error.integerMin"; field: PreviewFieldKey; minimum: number }
  | { key: "preview.error.maxRows"; max: number }
  | { key: "preview.error.rowOrTrigger" }
  | { key: "preview.error.exceedsLimits" };

const DEFAULT_FIELD_LABELS: Record<PreviewFieldKey, string> = {
  "preview.field.row": "Row",
  "preview.field.sampleStart": "Sample start",
  "preview.field.sampleCount": "Sample count",
  "preview.field.chunkCount": "Chunk count",
  "preview.field.chunkSequence": "Chunk sequence",
};

export function formatPreviewValidationError(
  descriptor: PreviewValidationErrorDescriptor,
  t?: Translate,
): string {
  switch (descriptor.key) {
    case "preview.error.integerMin": {
      const name = t ? t(descriptor.field) : DEFAULT_FIELD_LABELS[descriptor.field];
      return t
        ? t("preview.error.integerMin", { name, minimum: descriptor.minimum })
        : `${name} must be an integer of at least ${descriptor.minimum}.`;
    }
    case "preview.error.maxRows":
      return t
        ? t("preview.error.maxRows", { max: descriptor.max })
        : `Choose up to ${descriptor.max} distinct signal rows.`;
    case "preview.error.rowOrTrigger":
      return t ? t("preview.error.rowOrTrigger") : "Select a signal row or the trigger row.";
    case "preview.error.exceedsLimits":
      return t
        ? t("preview.error.exceedsLimits")
        : "The selection exceeds the preview limits. Reduce rows, samples or chunks.";
  }
}

export class PreviewValidationError extends Error {
  readonly descriptor: PreviewValidationErrorDescriptor;

  constructor(descriptor: PreviewValidationErrorDescriptor, t?: Translate) {
    super(formatPreviewValidationError(descriptor, t));
    this.name = "PreviewValidationError";
    this.descriptor = descriptor;
  }
}

export function parsePreviewInteger(
  value: string,
  field: PreviewFieldKey,
  minimum = 0,
  t?: Translate,
): number {
  const trimmed = value.trim();
  const parsed = Number(trimmed);
  if (!/^\d+$/.test(trimmed) || !Number.isSafeInteger(parsed) || parsed < minimum) {
    throw new PreviewValidationError({ key: "preview.error.integerMin", field, minimum }, t);
  }
  return parsed;
}

export function parsePreviewSelection(
  form: PreviewForm,
  limits: PreviewLimits,
  t?: Translate,
): PreviewSelection {
  const rows = form.rows.trim()
    ? form.rows.split(",").map((value) => parsePreviewInteger(value, "preview.field.row", 0, t))
    : [];
  const sampleStart = parsePreviewInteger(form.sampleStart, "preview.field.sampleStart", 0, t);
  const sampleCount = parsePreviewInteger(form.sampleCount, "preview.field.sampleCount", 1, t);
  const chunkCount = parsePreviewInteger(form.chunkCount, "preview.field.chunkCount", 1, t);
  if (new Set(rows).size !== rows.length || rows.length > limits.max_rows) {
    throw new PreviewValidationError({ key: "preview.error.maxRows", max: limits.max_rows }, t);
  }
  if (!rows.length && !form.includeTrigger) {
    throw new PreviewValidationError({ key: "preview.error.rowOrTrigger" }, t);
  }
  if (
    sampleCount > limits.max_samples
    || chunkCount > limits.max_chunks
    || (rows.length + Number(form.includeTrigger)) * sampleCount > limits.max_values
  ) {
    throw new PreviewValidationError({ key: "preview.error.exceedsLimits" }, t);
  }
  return {
    rows,
    sample_start: sampleStart,
    sample_count: sampleCount,
    chunk_count: chunkCount,
    include_trigger: form.includeTrigger,
  };
}

export function previewValueKey(value: string): string | null {
  const text = value.trim().toLowerCase();
  if (!text || text.length > 128) return null;
  if (/^(true|false|nan|[+-]?infinity)$/.test(text)) return text.replace(/^\+/, "");
  const match = /^([+-]?)(\d+\.?\d*|\.\d+)(?:e([+-]?\d+))?$/.exec(text);
  if (!match) return null;
  const [whole, fraction = ""] = match[2].split(".");
  const digits = (whole + fraction).replace(/^0+/, "");
  if (!digits) return "0";
  const significant = digits.replace(/0+$/, "");
  // Normalize decimal text without rounding exact integers or nearby float values.
  const exponent = BigInt(match[3] ?? "0") - BigInt(fraction.length) + BigInt(digits.length - significant.length);
  return `${match[1] === "-" ? "-" : ""}${significant}e${exponent}`;
}

export function inspectPreviewChunkMatches(
  chunk: AcquisitionPreviewChunk,
  key: string,
  channel: string,
): PreviewMatch[] {
  const found: PreviewMatch[] = [];
  chunk.row_indices.forEach((row, index) => {
    if (channel !== "all" && String(row) !== channel) return;
    chunk.values[index].forEach((sample, column) => {
      if (previewValueKey(String(sample)) === key) found.push({ chunk, row, column });
    });
  });
  return found;
}

export function previewChunkMatchesCapture(
  candidate: AcquisitionPreviewChunk | null | undefined,
  anchor: AcquisitionPreviewChunk,
  expectedSequenceId: number,
): candidate is AcquisitionPreviewChunk {
  return Boolean(
    candidate
    && candidate.generation === anchor.generation
    && candidate.capture_id === anchor.capture_id
    && candidate.sequence_id === expectedSequenceId
    && candidate.connection_id === anchor.connection_id
    && candidate.source_id === anchor.source_id
    && candidate.acquisition_revision === anchor.acquisition_revision
    && candidate.engine_revision === anchor.engine_revision,
  );
}
