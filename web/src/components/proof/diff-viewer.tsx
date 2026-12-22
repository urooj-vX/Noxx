"use client";

import { ChevronsUpDown, FileCode2, ShieldAlert, ShieldCheck } from "lucide-react";
import { Fragment, useMemo, useState } from "react";
import type { CandidateFiles } from "@/lib/evidence/git-blobs";
import { diffLines, unifiedText, visibleMask, type DiffLine } from "@/lib/diff";
import { CopyButton } from "@/components/ui/copy";

const KW = new Set("def class return if elif else for while in not and or is None True False import from as with try except finally raise lambda yield pass break continue global nonlocal async await const let var function export default new this typeof interface type".split(" "));

/** Tiny tokenizer for Python/JS-like text. Produces spans only; never HTML. */
function Code({ text }: { text: string }) {
  const parts: { t: string; c?: string }[] = [];
  const re = /(#.*$|\/\/.*$)|("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')|(\b\d+(?:\.\d+)?\b)|([A-Za-z_][A-Za-z0-9_]*)|(\s+|.)/g;
  let m: RegExpExecArray | null;
  let prevDef = false;
  while ((m = re.exec(text))) {
    if (m[1]) parts.push({ t: m[1], c: "text-fg-3 italic" });
    else if (m[2]) parts.push({ t: m[2], c: "text-[#e6c07b] [[data-theme=light]_&]:text-[#8a5a00]" });
    else if (m[3]) parts.push({ t: m[3], c: "text-[#d19a66] [[data-theme=light]_&]:text-[#9a4a00]" });
    else if (m[4]) {
      const kw = KW.has(m[4]);
      parts.push({ t: m[4], c: kw ? "text-[#c792ea] [[data-theme=light]_&]:text-[#7a2fb0]" : prevDef ? "text-[#82aaff] [[data-theme=light]_&]:text-[#1f55b0]" : undefined });
      prevDef = m[4] === "def" || m[4] === "class" || m[4] === "function";
      continue;
    } else parts.push({ t: m[5] ?? "" });
    if (m[5] && !/\s/.test(m[5])) prevDef = false;
  }
  return (
    <>
      {parts.map((p, i) => (p.c ? <span key={i} className={p.c}>{p.t}</span> : <Fragment key={i}>{p.t}</Fragment>))}
    </>
  );
}

const ROW: Record<DiffLine["kind"], string> = { same: "", add: "bg-ok-dim", del: "bg-bad-dim" };
const SIGN: Record<DiffLine["kind"], string> = { same: " ", add: "+", del: "−" };

export function DiffViewer({ files }: { files: CandidateFiles | null }) {
  const [mode, setMode] = useState<"unified" | "split">("unified");
  const [active, setActive] = useState(0);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const file = files?.files[active];
  const lines = useMemo(() => (file?.before.text != null && file.after.text != null ? diffLines(file.before.text, file.after.text) : null), [file]);
  const mask = useMemo(() => (lines ? visibleMask(lines, 3) : []), [lines]);

  if (!files || files.files.length === 0)
    return (
      <div className="px-4 py-10 text-center text-[13px] text-fg-3">
        {files?.error ? `Candidate files could not be read: ${files.error}.` : "No candidate exists, so there is no diff. Nothing is shown in its place."}
      </div>
    );

  const verified = (f: (typeof files.files)[number]) => f.before.verified && f.after.verified;
  // Collapse runs of hidden lines into expandable gaps.
  const blocks: ({ kind: "lines"; from: number; to: number } | { kind: "gap"; from: number; to: number })[] = [];
  if (lines) {
    let i = 0;
    while (i < lines.length) {
      const vis = mask[i] || expanded.has(i);
      let j = i;
      while (j < lines.length && (mask[j] || expanded.has(j)) === vis) j++;
      blocks.push({ kind: vis ? "lines" : "gap", from: i, to: j });
      i = j;
    }
  }
  const expand = (from: number, to: number) => setExpanded((s) => new Set([...s, ...Array.from({ length: to - from }, (_, k) => from + k)]));
  const num = "w-11 shrink-0 select-none px-2 text-right text-fg-3/70";

  return (
    <div className="flex min-h-0 flex-col">
      <div className="flex flex-wrap items-center gap-2 border-b border-line px-3 py-2">
        <div role="tablist" aria-label="Changed files" className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
          {files.files.map((f, i) => (
            <button key={f.path} role="tab" aria-selected={i === active} onClick={() => setActive(i)} className={`flex h-7 items-center gap-1.5 rounded-md px-2 font-mono text-[12px] ${i === active ? "bg-s3 text-fg" : "text-fg-3 hover:text-fg"}`}>
              <FileCode2 size={13} />
              {f.path}
              {verified(f) ? <ShieldCheck size={12} className="text-ok" aria-label="hashes verified" /> : <ShieldAlert size={12} className="text-bad" aria-label="hash not verified" />}
            </button>
          ))}
        </div>
        <div role="radiogroup" aria-label="Diff layout" className="flex h-7 items-center rounded-md border border-line p-0.5">
          {(["unified", "split"] as const).map((m) => (
            <button key={m} role="radio" aria-checked={mode === m} onClick={() => setMode(m)} className={`h-full rounded-[4px] px-2 text-[12px] capitalize ${mode === m ? "bg-s3 text-fg" : "text-fg-3"}`}>{m}</button>
          ))}
        </div>
        {lines && file && <CopyButton value={unifiedText(file.path, lines)} label="Copy unified diff" />}
      </div>
      {file && (
        <div className={`flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-line px-3 py-1.5 text-[11.5px] ${verified(file) ? "text-fg-3" : "text-bad"}`}>
          <span className="flex items-center gap-1.5">
            {verified(file) ? <ShieldCheck size={12} className="text-ok" /> : <ShieldAlert size={12} />}
            {verified(file) ? "Both versions hash to the SHA-256 sealed in the repair record" : "Content does not match the sealed hash; do not trust this diff"}
          </span>
          <span className="font-mono">before {file.before.sha256?.slice(0, 12) ?? "missing"} · after {file.after.sha256?.slice(0, 12) ?? "missing"}</span>
        </div>
      )}
      <div className="max-h-[520px] overflow-auto bg-canvas font-mono text-[12.5px] leading-[1.65]">
        {!lines ? (
          <p className="px-4 py-6 text-[13px] text-fg-3">{file?.binary ? "Binary file; not rendered." : "File too large to diff in the browser."}</p>
        ) : mode === "unified" ? (
          <table className="w-full border-collapse">
            <tbody>
              {blocks.map((b) =>
                b.kind === "gap" ? (
                  <tr key={`g${b.from}`}>
                    <td colSpan={4} className="border-y border-line/60 bg-s1 p-0">
                      <button onClick={() => expand(b.from, b.to)} className="flex w-full items-center gap-2 px-3 py-1 text-left font-sans text-[12px] text-fg-3 hover:text-fg">
                        <ChevronsUpDown size={12} /> Show {b.to - b.from} unchanged line{b.to - b.from === 1 ? "" : "s"}
                      </button>
                    </td>
                  </tr>
                ) : (
                  lines.slice(b.from, b.to).map((l, k) => (
                    <tr key={b.from + k} className={ROW[l.kind]}>
                      <td className={num}>{l.a ?? ""}</td>
                      <td className={num}>{l.b ?? ""}</td>
                      <td className={`w-5 select-none text-center ${l.kind === "add" ? "text-ok" : l.kind === "del" ? "text-bad" : "text-fg-3"}`}>{SIGN[l.kind]}</td>
                      <td className="whitespace-pre pr-4 text-fg"><Code text={l.text} /></td>
                    </tr>
                  ))
                ),
              )}
            </tbody>
          </table>
        ) : (
          <SplitView lines={lines} blocks={blocks} expand={expand} num={num} />
        )}
      </div>
    </div>
  );
}

function SplitView({ lines, blocks, expand, num }: { lines: DiffLine[]; blocks: { kind: "lines" | "gap"; from: number; to: number }[]; expand: (a: number, b: number) => void; num: string }) {
  return (
    <table className="w-full table-fixed border-collapse">
      <tbody>
        {blocks.map((b) => {
          if (b.kind === "gap")
            return (
              <tr key={`g${b.from}`}>
                <td colSpan={4} className="border-y border-line/60 bg-s1 p-0">
                  <button onClick={() => expand(b.from, b.to)} className="flex w-full items-center gap-2 px-3 py-1 text-left font-sans text-[12px] text-fg-3 hover:text-fg">
                    <ChevronsUpDown size={12} /> Show {b.to - b.from} unchanged lines
                  </button>
                </td>
              </tr>
            );
          // Pair deletions with following additions row by row.
          const seg = lines.slice(b.from, b.to);
          const rows: [DiffLine | null, DiffLine | null][] = [];
          for (let i = 0; i < seg.length; ) {
            if (seg[i]!.kind === "same") {
              rows.push([seg[i]!, seg[i]!]);
              i++;
              continue;
            }
            const dels: DiffLine[] = [];
            const adds: DiffLine[] = [];
            while (i < seg.length && seg[i]!.kind === "del") dels.push(seg[i++]!);
            while (i < seg.length && seg[i]!.kind === "add") adds.push(seg[i++]!);
            for (let k = 0; k < Math.max(dels.length, adds.length); k++) rows.push([dels[k] ?? null, adds[k] ?? null]);
          }
          return rows.map(([l, r], k) => (
            <tr key={`${b.from}-${k}`}>
              <td className={`${num} ${l?.kind === "del" ? "bg-bad-dim" : ""}`}>{l?.a ?? ""}</td>
              <td className={`w-1/2 overflow-hidden whitespace-pre border-r border-line pr-3 ${l?.kind === "del" ? "bg-bad-dim" : !l ? "bg-s1" : ""}`}>{l && <Code text={l.text} />}</td>
              <td className={`${num} ${r?.kind === "add" ? "bg-ok-dim" : ""}`}>{r?.b ?? ""}</td>
              <td className={`w-1/2 overflow-hidden whitespace-pre pr-3 ${r?.kind === "add" ? "bg-ok-dim" : !r ? "bg-s1" : ""}`}>{r && <Code text={r.text} />}</td>
            </tr>
          ));
        })}
      </tbody>
    </table>
  );
}
