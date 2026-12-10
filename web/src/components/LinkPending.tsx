"use client";

import { useLinkStatus } from "next/link";

// The loading state for navigation. A route-level loading.tsx would stream the page with status 200 before it
// could answer 404 or an API error, so the pending state lives on the link that was followed instead.
export function LinkPending() {
  const { pending } = useLinkStatus();
  return pending ? (
    <span className="link-pending" role="status">
      {" "}
      Loading
    </span>
  ) : null;
}
