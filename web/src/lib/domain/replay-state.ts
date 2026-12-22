/**
 * What the driver was doing at a replayed moment. Derived only from the driver's lifecycle,
 * recorded idle intervals and the repair attempt in flight, so a finished or stopped driver
 * is never described as working.
 */
export type DriverState = "not started" | "running" | "down (no events)" | "finished" | "interrupted";

export function activityAt(driver: DriverState, inIdle: boolean, repairing: number | null): { label: string; active: boolean } {
  switch (driver) {
    case "finished":
      return { label: "None · the run had finished", active: false };
    case "interrupted":
      return { label: "None · the driver had stopped", active: false };
    case "down (no events)":
      return { label: "None · the driver was down", active: false };
    case "not started":
      return { label: "Not started", active: false };
    case "running":
      if (repairing != null) return { label: `Repairing #${repairing}`, active: true };
      if (inIdle) return { label: "Waiting for an eligible issue", active: false };
      return { label: "Active between recorded steps", active: true };
  }
}
