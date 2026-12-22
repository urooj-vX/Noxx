/** The Noxx mark: a checkpoint seal cut by the night-shift diagonal. */
export function Monogram({ size = 24, className = "" }: { size?: number; className?: string }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" aria-label="Noxx" role="img" className={className}>
      <rect x="1" y="1" width="22" height="22" rx="5" fill="var(--accent)" />
      <path d="M7 17V7l10 10V7" stroke="var(--accent-ink)" strokeWidth="2.4" fill="none" strokeLinecap="square" strokeLinejoin="miter" />
    </svg>
  );
}

export function Wordmark({ className = "" }: { className?: string }) {
  return <span className={`font-mono text-[13px] font-semibold tracking-[0.32em] ${className}`}>NOXX</span>;
}
