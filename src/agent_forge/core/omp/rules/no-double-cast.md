---
description: Do not silence a type mismatch with `as unknown as`; parse or narrow instead.
condition: "\\bas\\s+unknown\\s+as\\b"
scope: "tool:edit(*.{ts,tsx,mts,cts}), tool:write(*.{ts,tsx,mts,cts})"
---
`as unknown as T` tells the compiler to trust a shape nothing checked. At a boundary (database, API response, tool output, JSON), parse with the schema the project uses and derive the type from it. Inside the code, fix the type that is wrong instead of forcing it. Tests are the one common exception: a partial fake cast to the real interface is fine there.
