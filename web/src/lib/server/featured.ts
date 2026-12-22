import { href } from "@/lib/nav";
import { listRuns } from "@/lib/server/runs";

/** The recorded run shown to a first-time visitor: chosen because it exercises every stage. */
export const FEATURED_RUN = "inventory-fixed-gate-ok";

/** The recorded run to open for "watch a recorded run": the featured one, any other, or the list. */
export async function featuredDemoHref(): Promise<string> {
  const ids = (await listRuns("demo")).map((r) => r.id);
  const id = ids.includes(FEATURED_RUN) ? FEATURED_RUN : ids[0];
  return id ? href("demo", "mission", id) : "/demo";
}
