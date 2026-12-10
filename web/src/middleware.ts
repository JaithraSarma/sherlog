import { NextResponse, type NextRequest } from "next/server";

// A fresh nonce per request: Next reads it from the request's CSP header and puts it on the inline scripts it
// emits for hydration, so script-src needs neither 'unsafe-inline' nor 'unsafe-eval' in production. Lives
// here rather than in next.config's static headers because a static header cannot carry a per-request nonce.
export function middleware(request: NextRequest) {
  const nonce = btoa(crypto.randomUUID());
  const dev = process.env.NODE_ENV === "development";
  const csp = [
    "default-src 'self'",
    // React's development build evaluates strings for its debugging call stacks; production never does.
    `script-src 'self' 'nonce-${nonce}' 'strict-dynamic'${dev ? " 'unsafe-eval'" : ""}`,
    // The dev server injects styles at runtime; the production build only links stylesheets.
    `style-src 'self'${dev ? " 'unsafe-inline'" : ` 'nonce-${nonce}'`}`,
    "img-src 'self'",
    "font-src 'self'",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'none'",
    "frame-ancestors 'none'",
    ...(dev ? [] : ["upgrade-insecure-requests"]),
  ].join("; ");

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("content-security-policy", csp);
  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("content-security-policy", csp);
  return response;
}

export const config = {
  // Static assets are served without running the middleware; every page response gets the policy.
  matcher: [{ source: "/((?!_next/static|_next/image|favicon.ico).*)" }],
};
