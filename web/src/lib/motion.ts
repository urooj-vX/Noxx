"use client";

import { useSyncExternalStore } from "react";

/**
 * prefers-reduced-motion, hydration-safe. The server snapshot is "motion allowed" so the first
 * client render matches the server HTML; the real preference applies immediately after hydration.
 * (motion's useReducedMotion reads matchMedia during hydration, which made the server and client
 * render different elements for people who prefer reduced motion.)
 */
const QUERY = "(prefers-reduced-motion: reduce)";
function subscribe(cb: () => void) {
  const m = window.matchMedia(QUERY);
  m.addEventListener("change", cb);
  return () => m.removeEventListener("change", cb);
}
export function useReducedMotionSafe(): boolean {
  return useSyncExternalStore(subscribe, () => window.matchMedia(QUERY).matches, () => false);
}
