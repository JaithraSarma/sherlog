// Proves the read token never reaches the browser: after a build made with a canary token in the environment,
// no file a browser can be sent may contain the canary or the server-only variable names. That is everything
// under .next/static, plus prerendered pages under .next/server/app (HTML, RSC payloads and their metadata),
// which are served as they are. Every route is dynamic today, so the second set is empty, but a future static
// page would be checked. Run as `SHERLOG_API_READ_TOKEN=<canary> npm run build && SHERLOG_API_READ_TOKEN=<canary>
// npm run check:bundle`.

import { existsSync, readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

const canary = process.env.SHERLOG_API_READ_TOKEN;
if (!canary || canary.length < 16) {
  console.error("check-bundle: set SHERLOG_API_READ_TOKEN to a canary of at least 16 characters, for the build and this check");
  process.exit(2);
}
const needles = [canary, "SHERLOG_API_READ_TOKEN", "SHERLOG_API_URL"];
const staticRoot = join(process.cwd(), ".next", "static");
const prerenderRoot = join(process.cwd(), ".next", "server", "app");
const PRERENDERED = /.(html|rsc|body|meta)$/;

function* files(dir) {
  if (!existsSync(dir)) return;
  for (const name of readdirSync(dir)) {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) yield* files(path);
    else yield path;
  }
}

let checked = 0;
const leaks = [];
const targets = [...files(staticRoot), ...[...files(prerenderRoot)].filter((p) => PRERENDERED.test(p))];
for (const path of targets) {
  const text = readFileSync(path, "latin1");
  checked += 1;
  for (const needle of needles) {
    if (text.includes(needle)) leaks.push(`${path} contains ${needle === canary ? "the canary token" : needle}`);
  }
}
if (checked === 0) {
  console.error(`check-bundle: no files under ${staticRoot}; run the build first`);
  process.exit(2);
}
if (leaks.length > 0) {
  console.error(leaks.join("\n"));
  process.exit(1);
}
console.log(`check-bundle: ${checked} browser-servable files, none contain the token or the server-only variable names`);
