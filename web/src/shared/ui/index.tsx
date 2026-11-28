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
  returnFocusSelector,
  onClose,
  children,
}: {
  open: boolean;
  title: string;
  subtitle?: string;
  closeLabel?: string;
  returnFocusSelector?: string;
  onClose: () => void;
  children: ReactNode;
}) {
  const titleId = useId();
  const dialogRef = useRef<HTMLDialogElement>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const previousFocusRef = useRef<HTMLElement | null>(null);
  const returnSelectorRef = useRef(returnFocusSelector);
  returnSelectorRef.current = returnFocusSelector;
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;

  useEffect(() => {
    if (!open) return;
    const dialog = dialogRef.current;
    if (!dialog) return;
    const active = typeof document === "undefined" ? null : (document.activeElement as HTMLElement | null);
    previousFocusRef.current = active && active !== document.body && !dialog.contains(active) ? active : null;
    if (!dialog.open) dialog.show?.();
    closeRef.current?.focus();

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (typeof document !== "undefined" && document.querySelector?.("dialog:modal")) return;
      event.preventDefault();
      onCloseRef.current();
    };
    if (typeof document !== "undefined" && document.addEventListener) {
      document.addEventListener("keydown", onKeyDown);
    }

    return () => {
      if (typeof document !== "undefined" && document.removeEventListener) {
        document.removeEventListener("keydown", onKeyDown);
      }
      const focusInsideOrBody =
        typeof document === "undefined" ||
        !document.activeElement ||
        document.activeElement === document.body ||
        dialog.contains(document.activeElement);
      if (dialog.open) dialog.close?.();
      if (!focusInsideOrBody) return;
      const target = previousFocusRef.current?.isConnected
        ? previousFocusRef.current
        : returnSelectorRef.current && typeof document !== "undefined"
          ? document.querySelector<HTMLElement>(returnSelectorRef.current)
          : null;
      target?.focus();
    };
  }, [open]);

  if (!open) return null;
  return (
    <dialog
      ref={dialogRef}
      className="ui-drawer"
      aria-labelledby={titleId}
      onCancel={(event) => {
        if (event.target !== event.currentTarget) return;
        event.preventDefault();
        onClose();
      }}
    >
      <div className="ui-drawer-panel">
        <header className="ui-drawer-header">
          <div>
            {subtitle && <span className="eyebrow">{subtitle}</span>}
            <h2 id={titleId}>{title}</h2>
          </div>
          <button ref={closeRef} type="button" className="icon-button" aria-label={closeLabel} onClick={onClose}>
            ✕
          </button>
        </header>
        <div className="ui-drawer-body">{children}</div>
      </div>
    </dialog>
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
