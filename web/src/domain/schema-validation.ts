/** Pure plugin parameter schema validation and normalization (zero React or CSS dependencies). */
import type { Translate, TranslationKey } from "../i18n";

export interface ConfigurationSchema {
  type: "object" | "array" | "string" | "integer" | "number" | "boolean";
  title?: string;
  description?: string;
  default?: unknown;
  enum?: unknown[];
  properties?: Record<string, ConfigurationSchema>;
  required?: string[];
  items?: ConfigurationSchema;
  minimum?: number;
  maximum?: number;
  minLength?: number;
  maxLength?: number;
  minItems?: number;
  maxItems?: number;
  "x-scope"?: "portable" | "machine" | "secret";
  "x-apply"?: "restart" | "module" | "trial";
  format?: "path";
}

const schemaTextKeys: Record<string, TranslationKey> = {
  "Recording path": "schema.recordingPath",
  "Chunk size (samples)": "schema.chunkSize",
  "Sample rate (Hz)": "schema.sampleRate",
  "Output rows including event row": "schema.outputRows",
  "Decode window (seconds)": "schema.decodeWindow",
  "Trigger offset (seconds)": "schema.triggerOffset",
  "Parallel port address": "schema.parallelAddress",
  "Device host": "schema.deviceHost",
  "TCP port": "schema.tcpPort",
  "Total channels sent by the device, including the final event channel. Must match the Scan45 stream.":
    "schema.scanChannelsDescription",
};

export const schemaText = (value: string, t: Translate): string => {
  const key = Object.prototype.hasOwnProperty.call(schemaTextKeys, value) ? schemaTextKeys[value] : undefined;
  return key ? t(key) : value;
};

export const isRecordObject = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);

const canonical = (value: unknown) =>
  JSON.stringify(value, (_key, item) =>
    isRecordObject(item)
      ? Object.fromEntries(Object.entries(item).sort(([left], [right]) => left.localeCompare(right)))
      : item,
  );

export const sameParameters = (left: unknown, right: unknown): boolean => canonical(left) === canonical(right);

/** Apply explicit schema defaults without changing the editor's values. */
export function normalizedParameters(
  parameters: Record<string, unknown>,
  schema?: ConfigurationSchema | null,
): Record<string, unknown> {
  const normalize = (value: unknown, definition?: ConfigurationSchema): unknown => {
    if (definition?.type === "object" && isRecordObject(value)) {
      const result = { ...value };
      for (const [key, child] of Object.entries(definition.properties ?? {})) {
        if (Object.prototype.hasOwnProperty.call(result, key)) result[key] = normalize(result[key], child);
        else if (child.default !== undefined) result[key] = normalize(structuredClone(child.default), child);
      }
      return result;
    }
    return definition?.type === "array" && Array.isArray(value)
      ? value.map((item) => normalize(item, definition.items))
      : value;
  };
  return normalize(structuredClone(parameters), schema ?? undefined) as Record<string, unknown>;
}

export function initialSchemaValue(schema: ConfigurationSchema): unknown {
  if (schema.enum?.length) return structuredClone(schema.default !== undefined ? schema.default : schema.enum[0]);
  if (schema.type === "object") {
    const values = isRecordObject(schema.default) ? structuredClone(schema.default) : {};
    for (const [key, child] of Object.entries(schema.properties ?? {})) {
      if (key in values) values[key] = initialSchemaValue({ ...child, default: values[key] });
      else if (child.default !== undefined || schema.required?.includes(key)) values[key] = initialSchemaValue(child);
    }
    return values;
  }
  if (schema.type === "array" && Array.isArray(schema.default) && schema.items) {
    return schema.default.map((value) => initialSchemaValue({ ...schema.items!, default: value }));
  }
  if (schema.default !== undefined) return structuredClone(schema.default);
  if (schema.type === "array") return [];
  if (schema.type === "boolean") return false;
  if (schema.type === "integer" || schema.type === "number") return schema.minimum ?? 0;
  return "";
}

export function schemaErrors(
  schema: ConfigurationSchema,
  value: unknown,
  t: Translate,
  path?: string,
): string[] {
  const label = path ?? t("schema.parameters");
  const errors: string[] = [];
  const fail = (message: string) => errors.push(`${label}: ${message}`);
  if (schema.type === "object") {
    if (!isRecordObject(value)) return [`${label}: ${t("schema.enterObject")}`];
    for (const key of schema.required ?? []) if (!(key in value)) fail(t("schema.required", { field: key }));
    for (const [key, item] of Object.entries(value)) {
      const child = schema.properties?.[key];
      if (child) errors.push(...schemaErrors(child, item, t, `${label} · ${schemaText(child.title ?? key, t)}`));
      else fail(t("schema.unsupported", { field: key }));
    }
  } else if (schema.type === "array") {
    if (!Array.isArray(value)) return [`${label}: ${t("schema.enterList")}`];
    if (schema.minItems !== undefined && value.length < schema.minItems) fail(t("schema.minItems", { count: schema.minItems }));
    if (schema.maxItems !== undefined && value.length > schema.maxItems) fail(t("schema.maxItems", { count: schema.maxItems }));
    if (schema.items) value.forEach((item, index) => errors.push(...schemaErrors(schema.items!, item, t, `${label} [${index + 1}]`)));
  } else if (schema.type === "boolean") {
    if (typeof value !== "boolean") fail(t("schema.chooseBoolean"));
  } else if (schema.type === "string") {
    if (typeof value !== "string") return [`${label}: ${t("schema.enterText")}`];
    if (schema.minLength !== undefined && value.length < schema.minLength) fail(t("schema.minLength", { count: schema.minLength }));
    if (schema.maxLength !== undefined && value.length > schema.maxLength) fail(t("schema.maxLength", { count: schema.maxLength }));
    if (schema.format === "path" && value !== "" && !value.trim()) fail(t("schema.whitespacePath"));
  } else {
    if (typeof value !== "number" || !Number.isFinite(value)) return [`${label}: ${t("schema.finiteNumber")}`];
    if (schema.type === "integer" && !Number.isInteger(value)) fail(t("schema.wholeNumber"));
    if (schema.minimum !== undefined && value < schema.minimum) fail(t("schema.minimum", { value: schema.minimum }));
    if (schema.maximum !== undefined && value > schema.maximum) fail(t("schema.maximum", { value: schema.maximum }));
  }
  if (schema.enum && !schema.enum.some((option) => sameParameters(option, value))) fail(t("schema.chooseListed"));
  return errors;
}
