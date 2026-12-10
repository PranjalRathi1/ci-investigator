import type { Metadata } from "next";
import { Suspense } from "react";

import { InvestigationView } from "@/components/investigation/investigation-view";
import { InvestigationSkeleton } from "@/components/investigation/page-states";
import { SiteHeader } from "@/components/site-header";

export const metadata: Metadata = {
  title: "Investigation · CI Failure Investigator",
};

export default function InvestigationPage({ params }: PageProps<"/investigations/[id]">) {
  return (
    <>
      <SiteHeader />
      <Suspense fallback={<InvestigationSkeleton />}>
        <Investigation params={params} />
      </Suspense>
    </>
  );
}

async function Investigation({ params }: Pick<PageProps<"/investigations/[id]">, "params">) {
  const { id } = await params;
  // key: a new id (e.g. after Retry) starts with fresh state and a fresh event stream.
  return <InvestigationView key={id} id={id} />;
}
