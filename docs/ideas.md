# Ideas (not planned)

Ideas that came up while building and are deliberately out of scope for now.

- **Hex-only secrets without a key.** `redact` keeps bare hex strings (40-hex, 64-hex) visible because commit SHAs
  and image digests are core evidence. A hex API token logged with no `token=`-style key in front of it therefore
  survives. Revisit only with a way to tell digests from tokens (e.g. known prefixes or surrounding context).
