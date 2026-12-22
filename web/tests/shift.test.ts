import { describe, expect, it } from "vitest";
import { GH_REPO, LABEL, LIMITS, parseRepo } from "@/lib/server/shift";

describe("parseRepo", () => {
  it("accepts owner/name and github.com URLs", () => {
    expect(parseRepo("rbarrois/python-semanticversion")).toBe("rbarrois/python-semanticversion");
    expect(parseRepo("https://github.com/rbarrois/python-semanticversion")).toBe("rbarrois/python-semanticversion");
    expect(parseRepo("https://github.com/rbarrois/python-semanticversion.git")).toBe("rbarrois/python-semanticversion");
    expect(parseRepo("  github.com/a/b/  ")).toBe("a/b");
    expect(parseRepo("https://www.github.com/a-b/c.d_e")).toBe("a-b/c.d_e");
  });
  it("rejects other hosts, traversal, extra path segments and option-like input", () => {
    for (const bad of ["https://gitlab.com/a/b", "a/../b", "../../etc", "a/.hidden", "-x/y", "a/b/c", "https://github.com/a/b/issues", "a b/c", "a/b?x=1", "", "a/"]) expect(parseRepo(bad)).toBe(null);
  });
});

describe("patterns and limits", () => {
  it("GH_REPO and LABEL refuse shell metacharacters", () => {
    expect(GH_REPO.test("a/b;rm")).toBe(false);
    expect(LABEL.test("good first issue")).toBe(true);
    expect(LABEL.test("x; rm -rf /")).toBe(false);
    expect(LABEL.test("$(id)")).toBe(false);
  });
  it("limits stay inside the backend's free, bounded envelope", () => {
    expect(LIMITS.maxRequests[1]).toBeLessThanOrEqual(20);
    expect(LIMITS.hours[1]).toBeLessThanOrEqual(12);
    expect(LIMITS.attempts[1]).toBeLessThanOrEqual(3);
  });
});
