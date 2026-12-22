/**
 * Shared browser shims for component tests (each file opts into jsdom with `// @vitest-environment jsdom`).
 * jsdom has no matchMedia, IntersectionObserver or ResizeObserver; motion and the brief viewer use them.
 * Importing this module also registers Testing Library's cleanup, since vitest globals are not enabled.
 */
import { cleanup } from "@testing-library/react";
import { MotionGlobalConfig } from "motion/react";
import { afterEach, vi } from "vitest";
import { loadCandidateFiles, loadRun } from "@/lib/server/runs";
import type { RunView } from "@/lib/domain/model";

export function installBrowserShims({ reducedMotion = true }: { reducedMotion?: boolean } = {}): void {
  Object.defineProperty(window, "matchMedia", {
    configurable: true,
    writable: true,
    value: (query: string) => ({
      matches: reducedMotion && query.includes("prefers-reduced-motion"),
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }),
  });
  class NoopObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
    takeRecords() {
      return [];
    }
  }
  vi.stubGlobal("IntersectionObserver", NoopObserver);
  vi.stubGlobal("ResizeObserver", NoopObserver);
  Element.prototype.scrollIntoView ??= () => {};
}

installBrowserShims();
// Animations complete instantly, so exit transitions (AnimatePresence) never hold stale content in the DOM.
MotionGlobalConfig.skipAnimations = true;
afterEach(() => cleanup());

/** A recorded run bundled under web/evidence, loaded through the same adapter the pages use. */
export async function demoRun(id: string): Promise<RunView> {
  const run = await loadRun("demo", id);
  if (!run) throw new Error(`recorded run ${id} is missing from web/evidence`);
  return run;
}

export async function demoFiles(id: string, issue: number) {
  return loadCandidateFiles("demo", id, issue);
}
