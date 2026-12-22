import type { Dest } from "@/lib/nav";

export type ScreenId = "mission" | "queue" | "replay" | "proof" | "brief";

/** Each run screen in three short answers: what am I looking at, why does it matter, what should I do next. */
export const SCREEN_GUIDE: Record<ScreenId, { what: string; why: string; next: { label: string; dest: Dest } }> = {
  mission: {
    what: "The run at a glance: each issue's four steps and their evidence.",
    why: "It shows whether anything was fixed, and whether anything needs you.",
    next: { label: "Read the Morning Brief", dest: "brief" },
  },
  queue: {
    what: "Every issue Noxx considered, and whether it was worked on.",
    why: "Noxx works only on open issues with a test that reproduces them; the rest are listed with the reason.",
    next: { label: "See the proof for a repair", dest: "proof" },
  },
  replay: {
    what: "Everything that happened in this run, in order, as it was recorded.",
    why: "Interruptions, restarts and recoveries stay visible instead of being smoothed over.",
    next: { label: "Check the proof", dest: "proof" },
  },
  proof: {
    what: "The evidence for one repair: the failing test, the change, and the re-run.",
    why: "A change counts as a fix only when every link in this chain holds.",
    next: { label: "Read the Morning Brief", dest: "brief" },
  },
  brief: {
    what: "The summary to read in the morning.",
    why: "It separates what was fixed and proven from what was only reproduced, and from what needs you.",
    next: { label: "Review the evidence in the Proof Engine", dest: "proof" },
  },
};
