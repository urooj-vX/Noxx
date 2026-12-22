import type { Metadata } from "next";
import { headers } from "next/headers";
import { notFound } from "next/navigation";
import { SetupFlow } from "@/components/setup/setup-flow";
import { PlainTopBar } from "@/components/shell/topbar";
import { isLoopbackHost } from "@/lib/server/control";
import { isConnected, workspaceMode } from "@/lib/server/mode";
import { parseSource } from "@/lib/server/runs";
import { modeNote, setupFacts, setupSteps, WORKSPACE_URL } from "@/lib/server/setup";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Set up · Noxx" };

export default async function SetupPage({ params, searchParams }: { params: Promise<{ source: string }>; searchParams: Promise<{ from?: string }> }) {
  if (parseSource((await params).source) !== "live") notFound();
  const loopback = isLoopbackHost((await headers()).get("host"));
  const mode = await workspaceMode();
  const steps = setupSteps(await setupFacts(loopback));
  return (
    <>
      <PlainTopBar title="Set up" source="live" connected={isConnected(mode)} />
      <main className="flex-1 overflow-y-auto">
        <SetupFlow steps={steps} workspaceUrl={WORKSPACE_URL} connected={steps.find((s) => s.id === "start")!.done} note={modeNote(mode, (await searchParams).from)} />
      </main>
    </>
  );
}
