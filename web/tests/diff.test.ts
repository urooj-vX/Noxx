import { describe, expect, it } from "vitest";
import { diffLines, visibleMask } from "@/lib/diff";

describe("line diff", () => {
  it("marks a one-line change as one deletion and one addition with correct numbers", () => {
    const d = diffLines("a\nb\nc\n", "a\nB\nc\n")!;
    expect(d.map((l) => l.kind)).toEqual(["same", "del", "add", "same"]);
    expect(d[1]).toMatchObject({ a: 2, b: null, text: "b" });
    expect(d[2]).toMatchObject({ a: null, b: 2, text: "B" });
  });
  it("handles pure insertions, deletions and identical files", () => {
    expect(diffLines("x\n", "x\ny\n")!.filter((l) => l.kind === "add").map((l) => l.text)).toEqual(["y"]);
    expect(diffLines("x\ny\n", "y\n")!.filter((l) => l.kind === "del").map((l) => l.text)).toEqual(["x"]);
    expect(diffLines("same\n", "same\n")!.every((l) => l.kind === "same")).toBe(true);
  });
  it("shows only context around changes", () => {
    const before = Array.from({ length: 20 }, (_, i) => `l${i}`).join("\n");
    const after = before.replace("l10", "L10");
    const mask = visibleMask(diffLines(before, after)!, 2);
    expect(mask.filter(Boolean).length).toBe(6);
  });
});
