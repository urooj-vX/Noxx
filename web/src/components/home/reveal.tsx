"use client";

import { useLayoutEffect, useRef, type ReactNode } from "react";

/**
 * Fade-and-rise on first appearance. Content is never hidden without JavaScript: elements already on
 * screen play a CSS entrance; elements below the fold are held back only after hydration, then
 * revealed once when they scroll into view. Reduced motion: no movement at all (see globals.css).
 */
export function Reveal({ children, delay = 0, className = "" }: { children: ReactNode; delay?: number; className?: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const r = el.getBoundingClientRect();
    if (r.top < window.innerHeight) return; // on screen at load: the CSS entrance handles it
    el.dataset.reveal = "pending";
    const io = new IntersectionObserver(
      ([e]) => {
        if (e?.isIntersecting) {
          el.dataset.reveal = "shown";
          io.disconnect();
        }
      },
      { rootMargin: "0px 0px -12% 0px" },
    );
    io.observe(el);
    return () => io.disconnect();
  }, []);
  return (
    <div ref={ref} className={`reveal ${className}`} style={{ ["--d" as string]: `${delay}s` }}>
      {children}
    </div>
  );
}
