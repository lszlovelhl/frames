// 拆解报告导出菜单：把报告变成能直接发给别人的文件。
// 依据定位——帧间的输出是「拆片报告」，报告必须能离开这个应用。
import { useEffect, useRef, useState } from "react";

const FORMATS: Array<{ fmt: string; label: string; hint: string }> = [
  { fmt: "md", label: "Markdown", hint: "整份报告，发微信/飞书" },
  { fmt: "csv", label: "CSV", hint: "逐句表，进 Excel" },
  { fmt: "json", label: "JSON", hint: "原始结构，给下游接" },
];

export default function ExportMenu({ analysisId }: { analysisId: string }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    return () => document.removeEventListener("mousedown", onDown);
  }, [open]);

  return (
    <div className="relative" ref={ref}>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="rounded-lg border border-[var(--separator-soft)] px-2.5 py-1 text-[11px] text-[var(--text-2)] hover:bg-[var(--bg-hover)]"
        aria-haspopup="menu"
        aria-expanded={open}
      >
        导出 ▾
      </button>
      {open && (
        <div
          className="absolute right-0 z-30 mt-1 w-56 rounded-xl border border-[var(--separator-soft)] bg-[var(--bg-card)] p-1 shadow-xl"
          role="menu"
        >
          {FORMATS.map((f) => (
            <a
              key={f.fmt}
              role="menuitem"
              href={`/api/analyses/${analysisId}/export?format=${f.fmt}`}
              download
              onClick={() => setOpen(false)}
              className="block rounded-lg px-2.5 py-1.5 hover:bg-[var(--bg-hover)]"
            >
              <div className="text-xs text-[var(--text-1)]">{f.label}.{f.fmt}</div>
              <div className="text-[10px] text-[var(--text-3)]">{f.hint}</div>
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
