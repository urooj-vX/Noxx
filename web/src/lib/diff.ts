/** Line diff (LCS) with context hunks. Pure and dependency-free; sized for candidate patches, not whole repos. */
export type DiffLine = { kind: "same" | "add" | "del"; a: number | null; b: number | null; text: string };
export type Hunk = { lines: DiffLine[]; hiddenBefore: number; startIndex: number };

const MAX_CELLS = 4_000_000;

export function diffLines(before: string, after: string): DiffLine[] | null {
  const a = before.split("\n");
  const b = after.split("\n");
  if (a[a.length - 1] === "") a.pop();
  if (b[b.length - 1] === "") b.pop();
  let pre = 0;
  while (pre < a.length && pre < b.length && a[pre] === b[pre]) pre++;
  let suf = 0;
  while (suf < a.length - pre && suf < b.length - pre && a[a.length - 1 - suf] === b[b.length - 1 - suf]) suf++;
  const A = a.slice(pre, a.length - suf);
  const B = b.slice(pre, b.length - suf);
  if ((A.length + 1) * (B.length + 1) > MAX_CELLS) return null;
  const w = B.length + 1;
  const dp = new Uint32Array((A.length + 1) * w);
  for (let i = A.length - 1; i >= 0; i--)
    for (let j = B.length - 1; j >= 0; j--) dp[i * w + j] = A[i] === B[j] ? dp[(i + 1) * w + j + 1]! + 1 : Math.max(dp[(i + 1) * w + j]!, dp[i * w + j + 1]!);
  const out: DiffLine[] = [];
  for (let k = 0; k < pre; k++) out.push({ kind: "same", a: k + 1, b: k + 1, text: a[k]! });
  let i = 0;
  let j = 0;
  while (i < A.length || j < B.length) {
    if (i < A.length && j < B.length && A[i] === B[j]) {
      out.push({ kind: "same", a: pre + i + 1, b: pre + j + 1, text: A[i]! });
      i++;
      j++;
    } else if (j < B.length && (i >= A.length || dp[i * w + j + 1]! > dp[(i + 1) * w + j]!)) {
      out.push({ kind: "add", a: null, b: pre + j + 1, text: B[j]! });
      j++;
    } else {
      out.push({ kind: "del", a: pre + i + 1, b: null, text: A[i]! });
      i++;
    }
  }
  for (let k = 0; k < suf; k++) out.push({ kind: "same", a: a.length - suf + k + 1, b: b.length - suf + k + 1, text: a[a.length - suf + k]! });
  return out;
}

/** Groups changed lines with `context` lines around them; returns the indexes of visible lines. */
export function visibleMask(lines: DiffLine[], context: number): boolean[] {
  const show = lines.map(() => false);
  lines.forEach((l, i) => {
    if (l.kind !== "same") for (let k = Math.max(0, i - context); k <= Math.min(lines.length - 1, i + context); k++) show[k] = true;
  });
  return show;
}

export function unifiedText(path: string, lines: DiffLine[]): string {
  return [`--- a/${path}`, `+++ b/${path}`, ...lines.map((l) => (l.kind === "add" ? "+" : l.kind === "del" ? "-" : " ") + l.text)].join("\n");
}
