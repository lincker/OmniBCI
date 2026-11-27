/** Bounded discrete chunk preview with lightweight single-chunk Canvas sparklines. */
import { useEffect, useRef, useState } from "react";
import { api, type AcquisitionPreviewChunk } from "../../api/client";
import { AcquisitionPreview } from "../../AcquisitionPreview";
import { useConsole } from "../../app/ConsoleProvider";
import { useI18n } from "../../i18n";
import { Disclosure } from "../../shared/ui";

function ChunkSparkline({ chunk }: { chunk: AcquisitionPreviewChunk }) {
  const { t } = useI18n();
  const canvasRef = useRef<HTMLCanvasElement>(null);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || chunk.sample_count < 2 || chunk.values.length === 0) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const dpr = typeof window !== "undefined" ? window.devicePixelRatio || 1 : 1;
    const width = canvas.clientWidth || 560;
    const height = canvas.clientHeight || 132;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.scale(dpr, dpr);
    ctx.clearRect(0, 0, width, height);

    const rows = chunk.values.slice(0, 8);
    const bandHeight = height / rows.length;
    const stroke = getComputedStyle(canvas).getPropertyValue("--accent").trim() || "#0078d4";
    ctx.strokeStyle = stroke;
    ctx.lineWidth = 1.25;

    rows.forEach((samples, rowIndex) => {
      const numeric = samples.map((v) => (typeof v === "number" && Number.isFinite(v) ? v : 0));
      let min = Infinity;
      let max = -Infinity;
      for (const sample of numeric) {
        if (sample < min) min = sample;
        if (sample > max) max = sample;
      }
      const span = max - min || 1;
      const top = rowIndex * bandHeight + 6;
      const usable = Math.max(8, bandHeight - 12);
      ctx.beginPath();
      numeric.forEach((sample, i) => {
        const x = 44 + ((width - 52) * i) / (numeric.length - 1);
        const y = top + usable * (1 - (sample - min) / span);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      });
      ctx.stroke();

      ctx.fillStyle = "#888";
      ctx.font = "10px system-ui, sans-serif";
      ctx.fillText(`R${chunk.row_indices[rowIndex]}`, 4, top + usable * 0.65);
    });
  }, [chunk]);

  if (chunk.sample_count < 2 || chunk.values.length === 0) return null;
  return (
    <div className="chunk-sparkline">
      <p className="meta">
        {t("preview.sparklineTitle", { samples: chunk.sample_count })} · #{chunk.sequence_id}
      </p>
      <canvas ref={canvasRef} aria-label={t("preview.title")} />
    </div>
  );
}

export function SignalPreviewCard() {
  const { t } = useI18n();
  const { engine, runtime, acquisition, runtimeControls } = useConsole();
  const running = !!engine.data?.running;
  const generation = running ? runtime.status?.generation : null;
  const revision = runtime.status?.applied?.acquisition;
  const streaming = !!acquisition.data?.streaming;
  const [expanded, setExpanded] = useState(false);
  const [latestChunk, setLatestChunk] = useState<AcquisitionPreviewChunk | null>(null);

  useEffect(() => {
    if (!expanded || !generation || !streaming) {
      if (!running) setLatestChunk(null);
      return;
    }
    let alive = true;
    const poll = async () => {
      try {
        const preview = await api.acqPreview(generation);
        const tail = preview?.chunks.at(-1);
        if (!alive || !preview?.capture_id || !tail) return;
        const detail = await api.acqPreviewChunk(generation, preview.capture_id, tail.sequence_id);
        if (alive && detail) setLatestChunk(detail);
      } catch {
        // Discrete table below surfaces explicit errors when opened.
      }
    };
    void poll();
    const timer = setInterval(() => { void poll(); }, 1500);
    return () => { alive = false; clearInterval(timer); };
  }, [expanded, generation, streaming, running]);

  return (
    <Disclosure title={t("preview.title")} onToggle={setExpanded}>
      {expanded && (
        <>
          {latestChunk && latestChunk.generation === generation && <ChunkSparkline chunk={latestChunk} />}
          <AcquisitionPreview
            generation={generation}
            revision={revision}
            connectionId={acquisition.data?.connection_id ?? null}
            streaming={streaming}
            disabled={!!runtimeControls.operationReason("acquisition")}
          />
        </>
      )}
    </Disclosure>
  );
}
