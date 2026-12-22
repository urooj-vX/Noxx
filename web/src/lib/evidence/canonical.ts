/**
 * Re-computes Noxx record seals exactly as the backend does:
 *   record_sha256 = sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
 * JSON.parse would lose number lexemes (Python writes 0.0, JavaScript would write 0), so records are parsed
 * with a small parser that keeps every number as the exact text that was stored.
 */
import { createHash } from "node:crypto";

class Num {
  readonly raw: string;
  constructor(raw: string) {
    this.raw = raw;
  }
}
type Value = null | boolean | string | Num | Value[] | { [k: string]: Value };

export class CanonicalParseError extends Error {}

export function parseLossless(text: string): Value {
  let i = 0;
  const ws = () => {
    while (i < text.length && " \t\n\r".includes(text[i]!)) i++;
  };
  const fail = (what: string): never => {
    throw new CanonicalParseError(`${what} at offset ${i}`);
  };
  const str = (): string => {
    if (text[i] !== '"') fail("expected string");
    i++;
    let out = "";
    for (;;) {
      if (i >= text.length) fail("unterminated string");
      const c = text[i++]!;
      if (c === '"') return out;
      if (c === "\\") {
        const e = text[i++];
        const map: Record<string, string> = { '"': '"', "\\": "\\", "/": "/", b: "\b", f: "\f", n: "\n", r: "\r", t: "\t" };
        if (e === "u") {
          const hex = text.slice(i, i + 4);
          if (!/^[0-9a-fA-F]{4}$/.test(hex)) fail("bad unicode escape");
          out += String.fromCharCode(parseInt(hex, 16));
          i += 4;
        } else if (e !== undefined && e in map) out += map[e];
        else fail("bad escape");
      } else out += c;
    }
  };
  const val = (depth: number): Value => {
    if (depth > 64) fail("nesting too deep");
    ws();
    const c = text[i];
    if (c === "{") {
      i++;
      const o: Record<string, Value> = {};
      ws();
      if (text[i] === "}") return i++, o;
      for (;;) {
        ws();
        const k = str();
        ws();
        if (text[i++] !== ":") fail("expected ':'");
        o[k] = val(depth + 1);
        ws();
        const d = text[i++];
        if (d === "}") return o;
        if (d !== ",") fail("expected ',' or '}'");
      }
    }
    if (c === "[") {
      i++;
      const a: Value[] = [];
      ws();
      if (text[i] === "]") return i++, a;
      for (;;) {
        a.push(val(depth + 1));
        ws();
        const d = text[i++];
        if (d === "]") return a;
        if (d !== ",") fail("expected ',' or ']'");
      }
    }
    if (c === '"') return str();
    if (text.startsWith("true", i)) return (i += 4), true;
    if (text.startsWith("false", i)) return (i += 5), false;
    if (text.startsWith("null", i)) return (i += 4), null;
    const m = /^-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/.exec(text.slice(i, i + 64));
    if (!m) fail("unexpected token");
    i += m![0].length;
    return new Num(m![0]);
  };
  const v = val(0);
  ws();
  if (i !== text.length) fail("trailing data");
  return v;
}

function encodeString(s: string): string {
  let out = '"';
  for (let k = 0; k < s.length; k++) {
    const ch = s[k]!;
    const code = s.charCodeAt(k);
    if (ch === '"') out += '\\"';
    else if (ch === "\\") out += "\\\\";
    else if (ch === "\n") out += "\\n";
    else if (ch === "\r") out += "\\r";
    else if (ch === "\t") out += "\\t";
    else if (ch === "\b") out += "\\b";
    else if (ch === "\f") out += "\\f";
    else if (code < 0x20 || code > 0x7e) out += "\\u" + code.toString(16).padStart(4, "0");
    else out += ch;
  }
  return out + '"';
}

export function canonical(v: Value): string {
  if (v === null) return "null";
  if (v === true) return "true";
  if (v === false) return "false";
  if (typeof v === "string") return encodeString(v);
  if (v instanceof Num) return v.raw;
  if (Array.isArray(v)) return "[" + v.map(canonical).join(",") + "]";
  // Ordinal (UTF-16 code unit) order, exactly as the default sort; locale-aware ordering would change the hashes.
  const keys = Object.keys(v).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  return "{" + keys.map((k) => encodeString(k) + ":" + canonical(v[k]!)).join(",") + "}";
}

export type SealCheck =
  | { state: "verified"; sha256: string }
  | { state: "mismatch"; stored: string; computed: string }
  | { state: "unsealed" }
  | { state: "unreadable"; error: string };

/** Verifies the record_sha256 seal of a stored record, from its exact stored text. */
export function checkSeal(text: string): SealCheck {
  let v: Value;
  try {
    v = parseLossless(text);
  } catch (e) {
    return { state: "unreadable", error: (e as Error).message };
  }
  if (!v || typeof v !== "object" || Array.isArray(v) || v instanceof Num) return { state: "unreadable", error: "not an object" };
  const stored = v["record_sha256"];
  if (typeof stored !== "string") return { state: "unsealed" };
  const body: Record<string, Value> = { ...v };
  delete body["record_sha256"];
  const computed = createHash("sha256").update(canonical(body), "utf8").digest("hex");
  return computed === stored ? { state: "verified", sha256: stored } : { state: "mismatch", stored, computed };
}
