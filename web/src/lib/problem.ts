// An API failure the reader should see in plain words (unreachable, refused token, unreadable answer).
//
// Pages throw it rather than render it, so the response is an HTTP error (500) that uptime checks and logs
// can see, not a 200 with an error message inside. Next replaces a thrown error's message in production but
// keeps a digest the error already carries, so the copy travels to error.tsx in the digest. The copy never
// contains the token (lib/api.ts builds it from the host and status only).

export interface ApiProblem {
  title: string;
  detail: string;
}

const PREFIX = "SHERLOG_API_PROBLEM;";

export function encodeProblem(problem: ApiProblem): string {
  return `${PREFIX}${encodeURIComponent(problem.title)};${encodeURIComponent(problem.detail)}`;
}

/** The problem a digest carries, or null for any other digest (a bug, or one that cannot be decoded). */
export function decodeProblem(digest: string | undefined): ApiProblem | null {
  if (digest === undefined || !digest.startsWith(PREFIX)) return null;
  const parts = digest.slice(PREFIX.length).split(";");
  if (parts.length !== 2 || parts[0] === undefined || parts[1] === undefined) return null;
  try {
    return { title: decodeURIComponent(parts[0]), detail: decodeURIComponent(parts[1]) };
  } catch {
    return null;
  }
}

export class ApiProblemError extends Error {
  readonly digest: string;

  constructor(problem: ApiProblem) {
    super(`${problem.title}: ${problem.detail}`);
    this.name = "ApiProblemError";
    this.digest = encodeProblem(problem);
  }
}
