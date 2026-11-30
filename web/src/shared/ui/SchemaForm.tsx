/** Render the documented plugin schema subset; the server remains authoritative. */
import { useId, useState } from "react";
import { usePlatformHost } from "../../platform";
import { useI18n, translate, type Translate } from "../../i18n";
import {
  initialSchemaValue,
  isRecordObject as object,
  normalizedParameters,
  sameParameters,
  schemaErrors as validateSchema,
  schemaText,
  type ConfigurationSchema,
} from "../../domain/schema-validation";

export { initialSchemaValue, normalizedParameters, sameParameters, type ConfigurationSchema };

export function schemaErrors(
  schema: ConfigurationSchema,
  value: unknown,
  path?: string,
  t: Translate = (key, params) => translate("en", key, params),
): string[] {
  return validateSchema(schema, value, t, path);
}

interface FieldProps {
  schema: ConfigurationSchema;
  value: unknown;
  onChange: (value: unknown) => void;
  disabled?: boolean;
  label: string;
}

function SchemaField({ schema, value, onChange, disabled, label }: FieldProps) {
  const { t } = useI18n();
  const host = usePlatformHost();
  const id = useId();
  const [fileError, setFileError] = useState("");
  const title = schemaText(schema.title ?? label, t);
  if (schema.type === "object" && !schema.enum) {
    const values = object(value) ? value : {};
    return <fieldset className="schema-group" disabled={disabled}>
      <legend>{title}</legend>
      {schema.description && <p className="setting-description">{schemaText(schema.description, t)}</p>}
      {Object.entries(schema.properties ?? {}).map(([key, child]) => {
        const optional = !schema.required?.includes(key);
        const update = (next: unknown) => onChange({ ...values, [key]: next });
        return <div key={key} className="schema-property">
          {values[key] === undefined && optional
            ? <button type="button" onClick={() => update(initialSchemaValue(child))}>{t("schema.addField", { field: schemaText(child.title ?? key, t) })}</button>
            : <SchemaField schema={child} label={key} value={values[key]} onChange={update} disabled={disabled} />}
          {optional && values[key] !== undefined && <button type="button" className="text-button"
            onClick={() => { const next = { ...values }; delete next[key]; onChange(next); }}>{t("schema.removeField", { field: schemaText(child.title ?? key, t) })}</button>}
        </div>;
      })}
      {!Object.keys(schema.properties ?? {}).length && <p className="setting-description">{t("schema.noParameters")}</p>}
    </fieldset>;
  }
  if (schema.type === "array" && !schema.enum) {
    const values = Array.isArray(value) ? value : [];
    return <fieldset className="schema-group" disabled={disabled}>
      <legend>{title}</legend>
      {schema.description && <p className="setting-description">{schemaText(schema.description, t)}</p>}
      {values.map((item, index) => <div className="schema-array-item" key={index}>
        {schema.items && <SchemaField schema={schema.items} label={t("schema.item", { index: index + 1 })} value={item} disabled={disabled}
          onChange={(next) => onChange(values.map((previous, position) => position === index ? next : previous))} />}
        <div className="actions">
          <button type="button" disabled={disabled || index === 0} onClick={() => {
            const next = [...values]; [next[index - 1], next[index]] = [next[index], next[index - 1]]; onChange(next);
          }} aria-label={t("schema.moveItemUp", { title, index: index + 1 })}>{t("schema.moveUp")}</button>
          <button type="button" onClick={() => onChange(values.filter((_, position) => position !== index))}>{t("schema.removeItem")}</button>
        </div>
      </div>)}
      <button type="button" disabled={disabled || !schema.items || (schema.maxItems !== undefined && values.length >= schema.maxItems)}
        onClick={() => schema.items && onChange([...values, initialSchemaValue(schema.items)])}>{t("schema.addItem")}</button>
    </fieldset>;
  }
  return <div className="setting-row">
    <label htmlFor={id} className="setting-label">{title}</label>
    {schema.description && <span className="setting-description">{schemaText(schema.description, t)}</span>}
    {schema.enum ? <select id={id} disabled={disabled} value={schema.enum.findIndex((option) => sameParameters(option, value))}
      onChange={(event) => onChange(structuredClone(schema.enum![Number(event.target.value)]))}>
      <option value={-1} disabled>{t("schema.selectValue")}</option>
      {schema.enum.map((option, index) => <option value={index} key={index}>{typeof option === "string" ? option : JSON.stringify(option)}</option>)}
    </select> : schema.type === "boolean" ? <input id={id} type="checkbox" checked={value === true} disabled={disabled}
      onChange={(event) => onChange(event.target.checked)} />
      : schema.type === "string" ? <div className="file-path-field"><input id={id} type={schema["x-scope"] === "secret" ? "password" : "text"}
        value={typeof value === "string" ? value : ""} minLength={schema.minLength} maxLength={schema.maxLength} disabled={disabled}
        onChange={(event) => onChange(event.target.value)} />
        {schema["x-widget"] === "file-path" && host.canPickRecordingFile() &&
          <button type="button" disabled={disabled} onClick={() => {
            setFileError("");
            void host.pickRecordingFile().then((path) => {
              if (path !== null) onChange(path);
            }).catch((cause) => setFileError(String(cause)));
          }}>{t("schema.browse")}</button>}</div>
        : <input id={id} type="number" value={typeof value === "number" || typeof value === "string" ? value : ""}
          min={schema.minimum} max={schema.maximum} step={schema.type === "integer" ? 1 : "any"} disabled={disabled}
          onChange={(event) => onChange(event.target.value === "" ? "" : Number(event.target.value))} />}
    {schema["x-widget"] === "file-path" && <span className="setting-detail">{t("schema.serverPath")}</span>}
    {schema["x-scope"] === "machine" && <span className="setting-detail">{t("schema.machineSpecific")}</span>}
    {fileError && <span className="error" role="alert">{fileError}</span>}
  </div>;
}

export function SchemaForm({ schema, value, onChange, disabled }: {
  schema: ConfigurationSchema;
  value: Record<string, unknown>;
  onChange: (value: Record<string, unknown>) => void;
  disabled?: boolean;
}) {
  const { t } = useI18n();
  return <SchemaField schema={schema} label={t("schema.parameters")} value={value} disabled={disabled}
    onChange={(next) => { if (object(next)) onChange(next); }} />;
}
