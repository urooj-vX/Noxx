// @vitest-environment jsdom
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import "./setup";
import ErrorPage from "@/app/error";

describe("error page", () => {
  it("offers a retry and a way out, and shows the digest but never the error message", () => {
    const reset = vi.fn();
    const error = Object.assign(new Error("ENOENT: /Users/someone/.noxx-dev/runs/x/events.jsonl"), { digest: "123abc" });
    const { container } = render(<ErrorPage error={error} reset={reset} />);
    expect(screen.getByRole("alert")).toBeTruthy();
    expect(container.textContent).toContain("Reference 123abc");
    expect(container.textContent).not.toMatch(/ENOENT|\/Users\//);
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(reset).toHaveBeenCalledOnce();
    expect(screen.getByRole("link", { name: "Recorded runs" }).getAttribute("href")).toBe("/demo");
  });
});
