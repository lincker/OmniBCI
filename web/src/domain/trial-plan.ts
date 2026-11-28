/** Pure trial control parsing and batch parameter generation (zero React dependencies). */
export type TrialControl = {
  label?: string;
  type?: "int" | "float";
  field: "n_trials" | "trial_params";
  payload_key?: string;
  default?: number;
  min?: number;
  max?: number;
  default_sequence?: string;
};

export type TrialValidationError =
  | "count"
  | "sequence"
  | { name: string; label: string };

export type TrialBatchResult =
  | { ok: true; n_trials: number; trial_params: Record<string, unknown>[] }
  | { ok: false; error: TrialValidationError };

export const MAX_TRIALS = 10000;

/** Parse IDs and inclusive ranges separated by commas or whitespace. */
export function parseTrialSequence(text: string, control: TrialControl): number[] {
  const sequence: number[] = [];
  let cursor = 0;
  for (const match of text.matchAll(/\d+(?:\s*-\s*\d+)?/g)) {
    const separator = text.slice(cursor, match.index);
    if (cursor === 0 ? separator.trim() !== "" : !/^(?:\s*,\s*|\s+)$/.test(separator)) {
      throw new Error("Invalid trial sequence syntax.");
    }
    const [first, last = first] = match[0].split(/\s*-\s*/).map(Number);
    if (
      !Number.isSafeInteger(first) ||
      !Number.isSafeInteger(last) ||
      last < first ||
      (control.min !== undefined && first < control.min) ||
      (control.max !== undefined && last > control.max)
    ) {
      throw new Error("Invalid trial sequence target.");
    }
    if (last - first + 1 > MAX_TRIALS - sequence.length) {
      throw new Error(`Trial sequence exceeds ${MAX_TRIALS} trials.`);
    }
    for (let target = first; target <= last; target += 1) sequence.push(target);
    cursor = match.index + match[0].length;
  }
  if (sequence.length === 0 || text.slice(cursor).trim() !== "") {
    throw new Error("Invalid trial sequence syntax.");
  }
  return sequence;
}

export function readTrialControls(value: unknown): Record<string, TrialControl> {
  if (value === undefined) return {};
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid trial controls.");
  const fields = new Set<string>();
  for (const [name, descriptor] of Object.entries(value)) {
    if (!descriptor || typeof descriptor !== "object" || Array.isArray(descriptor)) {
      throw new Error(`Invalid trial control: ${name}.`);
    }
    const control = descriptor as Record<string, unknown>;
    if (
      (control.field !== "n_trials" && control.field !== "trial_params") ||
      fields.has(control.field) ||
      (control.label !== undefined && typeof control.label !== "string") ||
      (control.type !== undefined && control.type !== "int" && control.type !== "float")
    ) {
      throw new Error(`Unsupported trial control: ${name}.`);
    }
    if (
      control.field === "trial_params"
        ? typeof control.payload_key !== "string" || !control.payload_key.trim()
        : control.payload_key !== undefined
    ) {
      throw new Error(`Invalid payload key for trial control: ${name}.`);
    }
    fields.add(control.field);
    for (const key of ["default", "min", "max"]) {
      if (control[key] !== undefined && (typeof control[key] !== "number" || !Number.isFinite(control[key]))) {
        throw new Error(`Invalid ${key} for trial control: ${name}.`);
      }
    }
    const { min, max, default: initial } = control as TrialControl;
    if (
      (min !== undefined && max !== undefined && min > max) ||
      (initial !== undefined &&
        (!Number.isSafeInteger(initial) ||
          (min !== undefined && initial < min) ||
          (max !== undefined && initial > max)))
    ) {
      throw new Error(`Invalid range or default for trial control: ${name}.`);
    }
    if (control.default_sequence !== undefined) {
      if (typeof control.default_sequence !== "string" || control.field !== "trial_params" || control.type !== "int") {
        throw new Error(`Invalid default sequence for trial control: ${name}.`);
      }
      parseTrialSequence(control.default_sequence, control as TrialControl);
    }
  }
  return structuredClone(value) as Record<string, TrialControl>;
}

export function deriveSequenceSummary(
  controls: Record<string, TrialControl>,
  values: Record<string, string>,
): { sequenceControl?: [string, TrialControl]; targetSequence?: number[]; repetitions: number; totalTrials?: number } {
  const sequenceControl = Object.entries(controls).find(([, control]) => control.default_sequence !== undefined);
  const countControl = Object.entries(controls).find(([, control]) => control.field === "n_trials");
  const repetitions = Number(values[countControl?.[0] ?? "n_trials"] ?? countControl?.[1].default ?? 1);
  let targetSequence: number[] | undefined;
  if (sequenceControl) {
    const [name, control] = sequenceControl;
    try {
      targetSequence = parseTrialSequence(values[name] ?? control.default_sequence!, control);
    } catch {
      // Reported on submission.
    }
  }
  const totalTrials =
    targetSequence && Number.isSafeInteger(repetitions) && repetitions > 0
      ? targetSequence.length * repetitions
      : undefined;
  return { sequenceControl, targetSequence, repetitions, totalTrials };
}

export function buildTrialBatch(
  controls: Record<string, TrialControl>,
  values: Record<string, string>,
): TrialBatchResult {
  const hasTrialCount = Object.values(controls).some((control) => control.field === "n_trials");
  const { sequenceControl, targetSequence } = deriveSequenceSummary(controls, values);
  if (sequenceControl && !targetSequence) return { ok: false, error: "sequence" };

  let nTrials = hasTrialCount ? 1 : Number(values.n_trials ?? 1);
  let perTrial: number | undefined;
  const payloadKey = Object.values(controls).find((control) => control.field === "trial_params")?.payload_key;

  for (const [name, control] of Object.entries(controls)) {
    if (control.default_sequence !== undefined) continue;
    const raw = values[name];
    const value = raw?.trim() ? Number(raw) : undefined;
    if (
      value === undefined ||
      !Number.isFinite(value) ||
      (control.field === "trial_params" && !Number.isSafeInteger(value)) ||
      (control.min != null && value < Number(control.min)) ||
      (control.max != null && value > Number(control.max))
    ) {
      return { ok: false, error: { name, label: String(control.label ?? name) } };
    }
    if (control.field === "n_trials") nTrials = value;
    if (control.field === "trial_params") perTrial = value;
  }

  const total = nTrials * (targetSequence?.length ?? 1);
  if (!Number.isSafeInteger(nTrials) || nTrials < 1 || !Number.isSafeInteger(total) || total > MAX_TRIALS) {
    return { ok: false, error: "count" };
  }

  const params = Array.from({ length: total }, (_, index) => {
    const value = targetSequence ? targetSequence[index % targetSequence.length] : perTrial;
    return payloadKey === undefined || value === undefined ? {} : { [payloadKey]: value };
  });

  return { ok: true, n_trials: total, trial_params: params };
}
