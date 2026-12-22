"use client";

import { useId, useRef, useState, type ReactNode } from "react";

/**
 * Inline help. A small "?" button whose explanation shows on hover, focus or click.
 * The text is always in the DOM and linked with aria-describedby, so screen readers get it without opening.
 */
export function Hint({ children, label = "What does this mean?", side = "top", className = "" }: { children: ReactNode; label?: string; side?: "top" | "bottom"; className?: string }) {
  const id = useId();
  // auto: shows on hover/focus · pinned: opened by click · dismissed: closed with Escape until focus or pointer leaves
  const [mode, setMode] = useState<"auto" | "pinned" | "dismissed">("auto");
  const pinned = mode === "pinned";
  // Keep the bubble on screen: centre it on the button unless that would cross a viewport edge.
  const [left, setLeft] = useState<number | null>(null);
  const btn = useRef<HTMLButtonElement>(null);
  const place = () => {
    const r = btn.current?.getBoundingClientRect();
    if (!r) return;
    const w = Math.min(300, window.innerWidth * 0.8);
    const want = r.left + r.width / 2 - w / 2;
    const clamped = Math.max(8, Math.min(window.innerWidth - 8 - w, want));
    setLeft(clamped - r.left); // offset relative to the wrapper, which starts at the button's left edge
  };
  return (
    <span className={`group/hint relative inline-flex align-middle ${className}`} onMouseEnter={place} onMouseLeave={() => mode === "dismissed" && setMode("auto")}>
      <button
        ref={btn}
        type="button"
        onFocus={place}
        aria-label={label}
        aria-describedby={id}
        aria-expanded={pinned}
        onClick={() => setMode((m) => (m === "pinned" ? "dismissed" : "pinned"))}
        onBlur={() => setMode("auto")}
        onKeyDown={(e) => {
          if (e.key === "Escape") {
            e.stopPropagation();
            setMode("dismissed");
          }
        }}
        className="inline-flex size-[15px] items-center justify-center rounded-full border border-line-strong text-[9.5px] font-semibold leading-none text-fg-3 transition-colors hover:border-fg-3 hover:text-fg"
      >
        ?
      </button>
      <span
        id={id}
        role="tooltip"
        style={left == null ? undefined : { left }}
        className={`pointer-events-none absolute z-50 w-[min(300px,80vw)] ${left == null ? "left-1/2 -translate-x-1/2" : ""} rounded-md border border-line-strong bg-s2 px-3 py-2 text-left font-sans text-[12.5px] font-normal normal-case leading-relaxed tracking-normal text-fg-2 shadow-[0_12px_32px_-12px_rgba(0,0,0,0.6)] transition-opacity duration-150 ${side === "top" ? "bottom-[calc(100%+8px)]" : "top-[calc(100%+8px)]"} ${pinned ? "opacity-100" : mode === "dismissed" ? "opacity-0" : "opacity-0 group-hover/hint:opacity-100 group-focus-within/hint:opacity-100"}`}
      >
        {children}
      </span>
    </span>
  );
}
