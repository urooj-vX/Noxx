// @vitest-environment jsdom
import { fireEvent, render, screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { DiffViewer } from "@/components/proof/diff-viewer";
import { diffLines } from "@/lib/diff";
import type { CandidateFiles } from "@/lib/evidence/git-blobs";
import { demoFiles } from "./setup";

async function recorded(): Promise<CandidateFiles> {
  const f = await demoFiles("inventory-fixed-gate-ok", 7);
  if (!f) throw new Error("candidate files missing from the recorded gate-ok run");
  return f;
}

const rows = () => screen.getAllByRole("row");
const rowsOf = (kind: "+" | "−") => rows().filter((r) => r.querySelectorAll("td")[2]?.textContent === kind);

describe("DiffViewer on the recorded candidate", () => {
  it("renders the removed and added lines of the recorded repair, with verified hashes", async () => {
    const files = await recorded();
    const f = files.files[0]!;
    const lines = diffLines(f.before.text!, f.after.text!)!;
    const dels = lines.filter((l) => l.kind === "del");
    const adds = lines.filter((l) => l.kind === "add");
    expect(dels.length).toBeGreaterThan(0);
    render(<DiffViewer files={files} />);
    expect(screen.getByRole("tab", { name: /inventory\/stock\.py/ }).getAttribute("aria-selected")).toBe("true");
    expect(screen.getByText("Both versions hash to the SHA-256 sealed in the repair record")).toBeTruthy();
    expect(screen.getByText(`before ${f.before.sha256!.slice(0, 12)} · after ${f.after.sha256!.slice(0, 12)}`)).toBeTruthy();
    expect(rowsOf("−").map((r) => r.querySelectorAll("td")[3]!.textContent)).toEqual(dels.map((l) => l.text));
    expect(rowsOf("+").map((r) => r.querySelectorAll("td")[3]!.textContent)).toEqual(adds.map((l) => l.text));
    // The fix: `level < threshold` becomes `level <= threshold`.
    expect(rowsOf("−").some((r) => r.textContent!.includes("level < threshold"))).toBe(true);
    expect(rowsOf("+").some((r) => r.textContent!.includes("level <= threshold"))).toBe(true);
  });

  it("collapses distant unchanged lines and expands them on request", async () => {
    const files = await recorded();
    render(<DiffViewer files={files} />);
    const gaps = screen.queryAllByRole("button", { name: /^Show \d+ unchanged line/ });
    expect(gaps.length).toBeGreaterThan(0);
    const before = rows().length;
    const n = Number(/Show (\d+)/.exec(gaps[0]!.textContent!)![1]);
    fireEvent.click(gaps[0]!);
    expect(rows().length).toBe(before - 1 + n);
  });

  it("split layout pairs each removed line with its replacement", async () => {
    const files = await recorded();
    render(<DiffViewer files={files} />);
    fireEvent.click(screen.getByRole("radio", { name: "split" }));
    expect(screen.getByRole("radio", { name: "split" }).getAttribute("aria-checked")).toBe("true");
    const paired = rows().find((r) => r.textContent!.includes("level < threshold"))!;
    expect(paired.textContent).toContain("level <= threshold");
  });

  it("warns that the diff must not be trusted when a hash does not match", async () => {
    const files = await recorded();
    const f = files.files[0]!;
    const bad: CandidateFiles = { ...files, files: [{ ...f, after: { ...f.after, verified: false } }] };
    render(<DiffViewer files={bad} />);
    expect(screen.getByText("Content does not match the sealed hash; do not trust this diff")).toBeTruthy();
    expect(within(screen.getByRole("tab")).getByLabelText("hash not verified")).toBeTruthy();
  });

  it("switches between changed files and reports binary files without rendering them", async () => {
    const files = await recorded();
    const f = files.files[0]!;
    const two: CandidateFiles = { ...files, files: [f, { ...f, path: "assets/logo.png", binary: true, before: { ...f.before, text: null }, after: { ...f.after, text: null } }] };
    render(<DiffViewer files={two} />);
    fireEvent.click(screen.getByRole("tab", { name: /assets\/logo\.png/ }));
    expect(screen.getByText("Binary file; not rendered.")).toBeTruthy();
  });

  it("states that there is no diff when no candidate exists, and why files could not be read", () => {
    const { unmount } = render(<DiffViewer files={null} />);
    expect(screen.getByText("No candidate exists, so there is no diff. Nothing is shown in its place.")).toBeTruthy();
    unmount();
    render(<DiffViewer files={{ method: "", baseline: "a", candidate: "b", files: [], error: "repository path not recorded" }} />);
    expect(screen.getByText("Candidate files could not be read: repository path not recorded.")).toBeTruthy();
  });
});
