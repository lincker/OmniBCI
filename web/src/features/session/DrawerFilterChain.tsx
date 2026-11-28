/** Filter chain ordering and draft authoring controls inside ConfigDrawer. */
import { selectionKey, type PluginDefinition } from "../../api/plugin-config";
import type { CurrentConfigurationController, CurrentPluginConfiguration } from "../../hooks/useCurrentConfiguration";
import { useI18n } from "../../i18n";

export function DrawerFilterChain({
  editorSlot,
  editor,
  definitions,
  busy,
  saveDisabled,
  current,
  onSelectFilter,
}: {
  editorSlot: string;
  editor: CurrentPluginConfiguration;
  definitions: PluginDefinition[];
  busy: boolean;
  saveDisabled: boolean;
  current: CurrentConfigurationController;
  onSelectFilter: (slot: string | null) => void;
}) {
  const { t } = useI18n();
  const order = current.filterOrder;

  const move = (index: number, delta: -1 | 1) => {
    const target = index + delta;
    if (target < 0 || target >= order.length) return;
    const next = [...order];
    [next[index], next[target]] = [next[target], next[index]];
    current.setFilterOrder(next);
  };

  const remove = (slot: string) => {
    current.setFilterOrder(order.filter((item) => item !== slot));
    if (editorSlot === slot) onSelectFilter(null);
  };

  const addFilter = () => {
    if (saveDisabled || !editor.selection) return;
    const nextSlot = `processing.filter.${crypto.randomUUID()}`;
    current.set(nextSlot, editor);
    current.setFilterOrder([...order, nextSlot]);
    onSelectFilter(nextSlot);
  };

  return (
    <section className="drawer-section" role="region" aria-label={t("profiles.filterChain")}>
      <h3>{t("profiles.filterChain")}</h3>
      <p className="setting-description">{t("profiles.filterOrder")}</p>
      {editorSlot === "processing.filters" && (
        <p className="setting-description" role="status">{t("profiles.filterDraft")}</p>
      )}
      <ol className="filter-chain">
        {order.map((fSlot, idx) => {
          const item = current.entries[fSlot];
          const label = definitions.find((d) => selectionKey(d.selection) === item?.plugin)?.label ?? item?.selection?.package_id ?? fSlot;
          return (
            <li key={fSlot}>
              <button type="button" aria-pressed={editorSlot === fSlot} disabled={busy} onClick={() => onSelectFilter(fSlot)}>
                {t("profiles.editFilter", { index: idx + 1 })} · {label}
              </button>
              <div className="actions">
                <button type="button" disabled={busy || idx === 0} onClick={() => move(idx, -1)}>
                  {t("profiles.moveUp")}
                </button>
                <button type="button" disabled={busy || idx === order.length - 1} onClick={() => move(idx, 1)}>
                  {t("profiles.moveDown")}
                </button>
                <button type="button" disabled={busy} onClick={() => remove(fSlot)}>
                  {t("profiles.remove")}
                </button>
              </div>
            </li>
          );
        })}
      </ol>
      <div className="actions">
        {editorSlot === "processing.filters" && (
          <button type="button" className="primary" disabled={saveDisabled || !editor.selection} onClick={addFilter}>
            {t("profiles.addFilter")}
          </button>
        )}
        <button type="button" disabled={busy} onClick={() => onSelectFilter(null)}>
          {t("profiles.newFilter")}
        </button>
      </div>
    </section>
  );
}
