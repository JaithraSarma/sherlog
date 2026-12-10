"use client";

import { Notice } from "@/components/Notice";
import { decodeProblem } from "@/lib/problem";

// Two kinds of error reach here. An API problem (unreachable, refused token, unreadable answer) carries its
// copy in the digest and is shown as is. Anything else is a bug in the viewer: Next hides its message in
// production, so the digest is what links the page to the server log.
export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  const problem = decodeProblem(error.digest);
  return (
    <div className="reading">
      {problem !== null ? (
        <Notice title={problem.title} problem>
          <p>{problem.detail}</p>
          <p>
            <button type="button" className="expand" onClick={reset}>
              Try again
            </button>
          </p>
        </Notice>
      ) : (
        <Notice title="This page failed to render" problem>
          <p>
            The viewer hit an unexpected error
            {error.digest ? (
              <>
                {" "}
                (digest <span className="mono">{error.digest}</span>)
              </>
            ) : null}
            . The server log has the details.
          </p>
          <p>
            <button type="button" className="expand" onClick={reset}>
              Try again
            </button>
          </p>
        </Notice>
      )}
    </div>
  );
}
