---
description: Never swallow an error into a plausible value; rethrow, return a typed failure, or report it with context.
astCondition:
  - "$P.catch(() => {})"
  - "$P.catch(() => null)"
  - "$P.catch(() => undefined)"
  - "$P.catch(() => [])"
  - "$P.catch(() => false)"
  - "try { $$$A } catch { }"
  - "try { $$$A } catch ($E) { }"
scope: "tool:edit(*.{ts,tsx,js,jsx,mts,cts}), tool:write(*.{ts,tsx,js,jsx,mts,cts})"
---
An error is being swallowed. A failure that turns into `undefined`, `null`, `[]`, `false` or silence looks like a valid result downstream: the caller caches it, counts it, or shows it, and nobody notices until the data is wrong.

Pick one:
- let it propagate (rethrow, or no `catch` at all);
- return a typed failure the caller must handle (`{ ok: false, reason }`, a `Result`, a `found | not_found | unavailable` union);
- report it at error level with the context needed to recover, then decide explicitly what the caller sees.

An empty `catch` is acceptable only when the failure truly has no consequence; then say why in a comment on that line.
