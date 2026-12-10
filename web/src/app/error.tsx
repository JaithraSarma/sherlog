"use client";

import { Notice } from "@/components/Notice";

// Expected failures (API unreachable, refused token, unreadable answer) are rendered by the pages themselves
// with specific copy; this catches only bugs in the viewer. Next hides the message in production, so the
// digest is what links the page to the server log.
export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <Notice title="This page failed to render" problem>
      <p>
        The viewer hit an unexpected error{error.digest ? <> (digest <span className="mono">{error.digest}</span>)</> : null}. The
        server log has the details.
      </p>
      <p>
        <button type="button" className="expand" onClick={reset}>
          Try again
        </button>
      </p>
    </Notice>
  );
}
