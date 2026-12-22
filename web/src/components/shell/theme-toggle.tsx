"use client";
import { applyTheme, useTheme } from "@/lib/theme";

export function ThemeToggle() {
  const theme = useTheme();
  return (
    <div role="radiogroup" aria-label="Theme" className="flex h-8 w-fit items-center rounded-md border border-line p-0.5">
      {(["dark", "light"] as const).map((t) => (
        <button key={t} role="radio" aria-checked={theme === t} onClick={() => applyTheme(t)} className={`h-full rounded-[4px] px-3 text-[12.5px] capitalize ${theme === t ? "bg-s3 text-fg" : "text-fg-3"}`}>{t}</button>
      ))}
    </div>
  );
}
