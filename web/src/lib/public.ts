/**
 * A public deployment (NOXX_PUBLIC=1) is the website and the recorded demo only: no live runtime, no execution
 * control. The local workspace never sets it. See docs/DEPLOYMENT.md.
 */
export const isPublicDeployment = (env: Record<string, string | undefined> = process.env) => env.NOXX_PUBLIC === "1";

/** Where a visitor of the public site learns to run Noxx locally. */
export const GETTING_STARTED_URL = "https://github.com/urooj-vX/Noxx/blob/main/docs/GETTING_STARTED.md";
