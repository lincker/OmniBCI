/** Zero-dependency accessible UI primitives for the OmniBCI workbench. */
import { useEffect, useId, useRef, type ReactNode } from "react";
import { WorkbenchIcon as Icon } from "../../WorkbenchIcon";

export function StatusRing({ tone }: { tone: "ok" | "partial" | "busy" | "err" | "warn" | "empty" | "idle" }) {
  return <span aria-hidden="true" className={`ui-ring ${tone === "idle" ? "" : `ui-ring-${tone}`}`.trim()} />;
}

export function Popover({
  open,
  onClose,
  trigger,
  label,
  children,
}: {
  open: boolean;
  onClose: () => void;
  trigger: ReactNode;
  label: string;
  children: ReactNode;
}) {
  const container = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open || typeof document === "undefined") return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") { event.stopPropagation(); onClose(); }
    };
    const onPointer = (event: MouseEvent) => {
      if (container.current && !container.current.contains(event.target as Node)) onClose();
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onPointer);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onPointer);
    };
  }, [open, onClose]);

  return (
    <div className="ui-popover-anchor" ref={container}>
      {trigger}
      {open && (
        <div className="ui-popover" role="dialog" aria-label={label}>
          {children}
        </div>
      )}
    </div>
  );
}

export function Drawer({
  open,
  title,
  subtitle,
  closeLabel = "Close",
  onClose,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  closeLabel?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const titleId = useId();
  useEffect(() => {
    if (!open || typeof document === "undefined") return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !(event.target as HTMLElement)?.closest?.("dialog")) {
        event.preventDefault();
        onClose();
      }
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  if (!open) return null;
  return (
    <div className="ui-drawer-scrim" onMouseDown={(event) => {
      if (event.target === event.currentTarget) onClose();
    }}>
      <aside className="ui-drawer" role="dialog" aria-modal="true" aria-labelledby={titleId}>
        <header className="ui-drawer-header">
          <div>
            {subtitle && <span className="eyebrow">{subtitle}</span>}
            <h2 id={titleId}>{title}</h2>
          </div>
          <button type="button" className="icon-button" aria-label={closeLabel} onClick={onClose}>
            ✕
          </button>
        </header>
        <div className="ui-drawer-body">{children}</div>
      </aside>
    </div>
  );
}

export function Disclosure({
  title,
  count,
  defaultOpen = false,
  onToggle,
  children,
  className = "",
}: {
  title: string;
  count?: number;
  defaultOpen?: boolean;
  onToggle?: (open: boolean) => void;
  children: ReactNode;
  className?: string;
}) {
  return (
    <details
      className={`ui-disclosure ${className}`.trim()}
      open={defaultOpen || undefined}
      onToggle={onToggle ? (event) => onToggle(event.currentTarget.open) : undefined}
    >
      <summary>
        <Icon name="chevron" />
        <span>{title}</span>
        {count !== undefined && <span className="count">{count}</span>}
      </summary>
      <div className="ui-disclosure-body">{children}</div>
    </details>
  );
}
