import Link from "next/link";
import type { ReactNode } from "react";

import { TimelineSkeleton } from "@/components/investigation/timeline";
import { buttonPrimary, textLink } from "@/components/primitives";
import { API_URL } from "@/lib/api";

/** Loading: the page's real layout with empty readouts, so nothing jumps when data lands. */
export function InvestigationSkeleton() {
  return (
    <div aria-busy="true" aria-label="Loading the investigation" className="flex flex-1 flex-col">
      <div className="border-b border-rule bg-panel">
        <div className="mx-auto flex max-w-[80rem] flex-col gap-3 px-4 py-4 sm:px-6">
          <span className="h-6 w-2/3 max-w-[32rem] rounded-sm bg-rule" />
          <span className="h-3.5 w-1/2 max-w-[24rem] rounded-sm bg-rule" />
        </div>
      </div>
      <div className="mx-auto grid w-full max-w-[80rem] gap-6 px-4 py-6 sm:px-6 lg:grid-cols-[minmax(0,1fr)_24rem] lg:gap-8">
        <div className="rounded-sm border border-rule">
          <TimelineSkeleton rows={4} />
        </div>
        <div className="h-40 rounded-sm border border-rule bg-panel" />
      </div>
    </div>
  );
}

function StateMessage({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="mx-auto w-full max-w-[44rem] px-4 py-16 sm:px-6">
      <h1 className="text-xl font-semibold tracking-[-0.015em]">{title}</h1>
      {children}
    </main>
  );
}

export function NotFoundState({ id }: { id: string }) {
  return (
    <StateMessage title="Investigation not found">
      <p className="mt-3 text-md text-ink-2">
        There is no investigation with the id{" "}
        <code className="rounded-sm bg-sunken px-1.5 py-0.5 text-mono-sm text-ink [overflow-wrap:anywhere]">{id}</code>.
        The link may be incomplete, or it was created on a different server.
      </p>
      <Link href="/" className={`${buttonPrimary} mt-6`}>
        Start a new investigation
      </Link>
    </StateMessage>
  );
}

export function UnreachableState({ onRetry }: { onRetry: () => void }) {
  return (
    <StateMessage title="Can't reach the server">
      <p className="mt-3 text-md text-ink-2">
        The investigation server at{" "}
        <code className="rounded-sm bg-sunken px-1.5 py-0.5 text-mono-sm text-ink">{API_URL}</code> didn&apos;t answer.
        Free hosting sleeps when idle and can take up to a minute to wake; if you run it locally, check that the backend
        is started.
      </p>
      <div className="mt-6 flex flex-wrap items-center gap-3">
        <button type="button" onClick={onRetry} className={`${buttonPrimary}`}>
          Try again
        </button>
        <Link href="/" className={`${textLink} px-2 py-3`}>
          Back to start
        </Link>
      </div>
    </StateMessage>
  );
}
