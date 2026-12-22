"use client";
import { useSyncExternalStore } from "react";

export type SidebarState = "expanded" | "collapsed";

export function setSidebar(s: SidebarState): void {
  document.documentElement.dataset.sidebar = s;
  try {
    localStorage.setItem("noxx-sidebar", s);
  } catch {
    /* storage unavailable */
  }
}

function subscribe(cb: () => void): () => void {
  const mo = new MutationObserver(cb);
  mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-sidebar"] });
  return () => mo.disconnect();
}

export function useSidebar(): SidebarState {
  return useSyncExternalStore(subscribe, () => (document.documentElement.dataset.sidebar === "collapsed" ? "collapsed" : "expanded"), () => "expanded");
}
