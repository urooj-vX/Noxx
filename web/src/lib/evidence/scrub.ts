/**
 * Removes machine-specific absolute paths from strings before they leave the server.
 * The backend already redacts its own state directory ($STATE) and home (~); paths outside both
 * (fixture repositories, temporary VM directories) can still appear, so every string is scrubbed here.
 */
export const LOCAL_PATH = "‹local path›";

const ABS_PATH = /(?:fixture:)?(?:\/private|\/Users|\/home|\/var\/folders|\/tmp|\/opt|\/Volumes|\/root)(?:\/[^\s"'`,;)\]}]*)?/g;

export function scrubString(s: string): string {
  return s.replace(ABS_PATH, LOCAL_PATH);
}

export function scrubDeep<T>(value: T): T {
  if (typeof value === "string") return scrubString(value) as T;
  if (Array.isArray(value)) return value.map((v) => scrubDeep(v)) as T;
  if (value && typeof value === "object") {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(value as Record<string, unknown>)) out[scrubString(k)] = scrubDeep(v);
    return out as T;
  }
  return value;
}

export function containsLocalPath(s: string): boolean {
  ABS_PATH.lastIndex = 0;
  const hit = ABS_PATH.test(s);
  ABS_PATH.lastIndex = 0;
  return hit;
}
