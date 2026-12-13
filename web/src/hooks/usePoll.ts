import { useCallback, useEffect, useRef, useState, type Dispatch, type SetStateAction } from "react";

export interface ProjectedStatus<T> {
  data: T | null;
  error: Error | null;
  revision: number;
  refresh: () => Promise<T | null>;
}

export interface ProjectedStatusController<T> {
  data: T | null;
  error: Error | null;
  refresh: () => Promise<T | null>;
  seed: Dispatch<SetStateAction<T | null>>;
}

/**
 * Event-driven status slice consuming a projected runtime snapshot with zero
 * background polling timers.
 */
export function useProjectedStatus<T>(
  projected: ProjectedStatus<T>,
): ProjectedStatusController<T> {
  const [overlay, setOverlay] = useState<{ revision: number; data: T | null } | null>(null);
  const projectedRef = useRef(projected);
  projectedRef.current = projected;

  const refresh = useCallback(async (): Promise<T | null> => projectedRef.current.refresh(), []);

  const seed = useCallback<Dispatch<SetStateAction<T | null>>>((next) => {
    const currentProjected = projectedRef.current;
    setOverlay((previous) => {
      const base = previous && previous.revision === currentProjected.revision
        ? previous.data
        : currentProjected.data;
      const resolved = typeof next === "function" ? (next as (prev: T | null) => T | null)(base) : next;
      return { revision: currentProjected.revision, data: resolved };
    });
  }, []);

  const data = overlay && overlay.revision === projected.revision ? overlay.data : projected.data;
  return { data, error: projected.error, refresh, seed };
}

/**
 * Poll an async getter on a fixed interval (default 2 s — engine/acquisition
 * status is low-frequency by design; results come over the WebSocket).
 * Pauses while the tab is hidden.
 *
 * `refresh()` triggers one immediate fetch — call it right after a control
 * action so the UI reflects the new state without waiting for the next tick.
 */
export function usePoll<T>(fn: () => Promise<T>, intervalMs = 2000) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<Error | null>(null);
  const request = useRef(0);
  const fnRef = useRef(fn);
  fnRef.current = fn;

  const fetchOnce = useCallback(async (): Promise<T | null> => {
    const id = ++request.current;
    try {
      const value = await fnRef.current();
      if (id === request.current) { setData(value); setError(null); }
      return value;
    } catch (e) {
      if (id === request.current) setError(e as Error);
      return null;
    }
  }, []);

  useEffect(() => {
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;

    const tick = async () => {
      if (!document.hidden) {
        const id = ++request.current;
        try {
          const value = await fnRef.current();
          if (alive && id === request.current) {
            setData(value);
            setError(null);
          }
        } catch (e) {
          if (alive && id === request.current) setError(e as Error);
        }
      }
      if (alive) timer = setTimeout(tick, intervalMs);
    };

    tick();
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [intervalMs]);

  return { data, error, refresh: fetchOnce, seed: setData };
}
