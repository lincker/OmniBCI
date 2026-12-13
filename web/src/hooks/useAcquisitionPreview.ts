import { useCallback, useEffect, useRef, useState } from "react";
import { api, type AcquisitionPreview as Preview, type AcquisitionPreviewChunk as Chunk } from "../api/client";

export const CARD_POLL_MS = 1500;
const FINAL_RETRIES = 3;

export class PreviewStatusUnavailableError extends Error {
  constructor() {
    super("Preview status is unavailable for this generation.");
    this.name = "PreviewStatusUnavailableError";
  }
}

export type PreviewReaders = {
  onPreview?: (preview: Preview) => Chunk | null | Promise<Chunk | null>;
  readChunk?: typeof api.acqPreviewChunk;
};

type ChunkKey = Pick<Chunk, "generation" | "capture_id" | "sequence_id">;

function matches(chunk: ChunkKey | null | undefined, generation: string, capture: string | null, sequence: number) {
  return chunk?.generation === generation && chunk.capture_id === capture && chunk.sequence_id === sequence;
}

/** The expanded card and the open inspector take turns running this poll. */
export function usePreviewPoll(generation: string | null | undefined, streaming: boolean, intervalMs: number,
  onPreview?: PreviewReaders["onPreview"]) {
  const [data, setData] = useState<Preview | null>(null);
  const [error, setError] = useState<Error | null>(null);
  useEffect(() => {
    if (!generation) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout>;
    let retries = FINAL_RETRIES;
    let previous: Preview | null = null;
    const poll = async () => {
      if (typeof document !== "undefined" && document.hidden) {
        timer = setTimeout(poll, intervalMs);
        return;
      }
      try {
        const preview = await api.acqPreview(generation);
        if (!alive) return;
        if (preview?.generation !== generation) throw new PreviewStatusUnavailableError();
        setData(preview);
        setError(null);
        const waveform = onPreview?.(preview);
        if (!streaming) {
          const sequence = preview.chunks.at(-1)?.sequence_id;
          if (preview.status === "idle" || (preview.status === "finished" && preview.enqueued === 0)) return;
          if (preview.status === "finished" && sequence !== undefined && sequence === preview.last_enqueued_sequence) {
            // Metadata is already visible. Only the final retry decision needs the waveform result.
            if (!onPreview || matches(await waveform, generation, preview.capture_id, sequence)) return;
          }
          if (!previous || preview.capture_id !== previous.capture_id || preview.status !== previous.status
            || preview.last_enqueued_sequence !== previous.last_enqueued_sequence
            || sequence !== previous.chunks.at(-1)?.sequence_id) retries = FINAL_RETRIES;
          previous = preview;
        }
      } catch (cause) {
        if (!alive) return;
        setError(cause as Error);
      }
      if (!alive || (!streaming && retries === 0)) return;
      if (!streaming) retries -= 1;
      timer = setTimeout(poll, streaming ? intervalMs : CARD_POLL_MS);
    };
    void poll();
    return () => { alive = false; clearTimeout(timer); };
  }, [generation, streaming, intervalMs, onPreview]);
  return { data, error };
}

/** Keep one completed waveform and share concurrent reads of each exact chunk with the matrix. */
export function usePreviewWaveform(generation: string | null | undefined) {
  const [chunk, setChunk] = useState<Chunk | null>(null);
  const loaded = useRef<Chunk | null>(null);
  const wanted = useRef<ChunkKey | null>(null);
  const loading = useRef<Promise<Chunk | null> | null>(null);
  const inFlight = useRef(new Map<string, Promise<Chunk | null>>());
  useEffect(() => {
    setChunk(null);
    return () => { wanted.current = null; loaded.current = null; };
  }, [generation]);

  const readChunk = useCallback((generation: string, captureId: string, sequence: number) => {
    if (matches(loaded.current, generation, captureId, sequence)) return Promise.resolve(loaded.current);
    const key = JSON.stringify([generation, captureId, sequence]);
    let request = inFlight.current.get(key);
    if (!request) {
      request = api.acqPreviewChunk(generation, captureId, sequence).finally(() => inFlight.current.delete(key));
      inFlight.current.set(key, request);
    }
    return request;
  }, []);

  const loadLatest = useCallback(async () => {
    while (wanted.current) {
      const target = wanted.current;
      const { generation, capture_id, sequence_id } = target;
      const value = await readChunk(generation, capture_id, sequence_id).catch(() => null);
      const current = wanted.current;
      if (current?.generation === generation && current.capture_id === capture_id
        && matches(value, generation, capture_id, sequence_id)) {
        loaded.current = value;
        setChunk(value);
      }
      if (current === target) return value;
      // Status may advance several times during a slow read. Fetch only the newest target.
    }
    return null;
  }, [readChunk]);

  const onPreview = useCallback((preview: Preview) => {
    const { generation, capture_id: captureId } = preview;
    if (loaded.current && (loaded.current.generation !== generation || loaded.current.capture_id !== captureId)) {
      loaded.current = null;
      setChunk(null);
    }
    const sequence = preview.chunks.at(-1)?.sequence_id;
    if (!captureId || sequence === undefined) {
      wanted.current = null;
      return null;
    }
    if (!matches(wanted.current, generation, captureId, sequence)) {
      wanted.current = { generation, capture_id: captureId, sequence_id: sequence };
    }
    if (matches(loaded.current, generation, captureId, sequence)) return loaded.current;
    loading.current ??= loadLatest().finally(() => { loading.current = null; });
    return loading.current;
  }, [loadLatest]);
  return { chunk, onPreview, readChunk };
}
