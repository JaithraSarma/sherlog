import type { Metadata } from "next";
import { notFound } from "next/navigation";
import { cache } from "react";

import { InvestigationDetailView, titleOf } from "@/components/InvestigationDetailView";
import { Notice } from "@/components/Notice";
import { getInvestigation } from "@/lib/api";
import { buildView } from "@/lib/view";

// One API call per request, shared by generateMetadata and the page.
const load = cache(getInvestigation);

interface Props {
  params: Promise<{ id: string }>;
}

export async function generateMetadata({ params }: Props): Promise<Metadata> {
  const result = await load((await params).id);
  if (!result.ok || result.data === null) return { title: "Investigation" };
  return { title: titleOf(result.data, buildView(result.data)) };
}

export default async function InvestigationPage({ params }: Props) {
  const result = await load((await params).id);
  if (!result.ok) {
    return (
      <div className="reading">
        <Notice title={result.problem.title} problem>
          <p>{result.problem.detail}</p>
        </Notice>
      </div>
    );
  }
  if (result.data === null) notFound();
  return <InvestigationDetailView detail={result.data} />;
}
