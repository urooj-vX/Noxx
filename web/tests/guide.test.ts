import { describe, expect, it } from "vitest";
import { SCREEN_GUIDE } from "@/lib/guide";

describe("screen guide copy", () => {
  it("answers what, why and next for every run screen, briefly and without internal names", () => {
    for (const [id, g] of Object.entries(SCREEN_GUIDE)) {
      expect(g.what.length, id).toBeGreaterThan(10);
      expect(g.why.length, id).toBeGreaterThan(10);
      expect((g.what + " " + g.why).split(/\s+/).length, id).toBeLessThanOrEqual(32);
      expect(g.what + g.why, id).not.toMatch(/Omega|broker|driver|state dir|admission|NOXX_/i);
      expect(g.next.dest).not.toBe(id);
    }
  });
});
