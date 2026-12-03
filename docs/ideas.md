# Ideas (not planned)

Ideas that came up while building and are deliberately out of scope for now.

- **Hex-only secrets without a key.** `redact` keeps bare hex strings (40-hex, 64-hex) visible because commit SHAs
  and image digests are core evidence. A hex API token logged with no `token=`-style key in front of it therefore
  survives. Revisit only with a way to tell digests from tokens (e.g. known prefixes or surrounding context).

## Known redaction limits

Text redaction is defence in depth. The primary controls are structural: tools never read Secret values,
annotations are dropped by the tools that fetch objects, and logs reach a model only as quarantined templates.
These gaps in the text rules are known and accepted for now:

- **Fullwidth key names** (`ｐａｓｓｗｏｒｄ=...`). Redaction does not NFKC-normalise; doing so would change every
  string it touches.
- **YAML env with a comment between `- name:` and `value:`**. The env rule looks only at the adjacent line.
- **A quoted header value containing a stray quote** (`Authorization: "Bearer abc"def"`). The value ends at the
  first matching quote; unquoted header values already run to the end of the line.
- **Hex-only secrets with no key** (see above).
- **Prose with no separator** (`SECRET hunter2`). Only `name=`/`name:`/`--flag value` forms are recognised.
- **Bare hosts with no path in Slack output** (`secret.evil.com`) are not removed. Slack would link them, but
  without a path or query they carry no data out; matching every dotted word would also strip file names and
  service DNS names from summaries.
- **Duplicate JSON keys** collapse to the last value after structural redaction, as `json.loads` does. The
  redacted copy can therefore differ from what a lenient reader of the original would have seen.
