# Runtime and chunk-size migration for the LightRAG 1.5.8 ports

OntoRAG now requires Python 3.11 or newer. New chunk configurations must use
at least 64 tokens. Existing document snapshots retain their original sizes,
including sizes below 64, so an interrupted ingestion can still resume.

## Python runtime

Recreate a Python 3.10 environment with a supported interpreter before installing
this version. Use the repository lockfile and the same extras your deployment
already needs; for example, on a development machine with Python 3.12 installed:

```sh
uv sync --python 3.12 --extra api
```

Package metadata and Ruff target Python 3.11. CI tests the minimum supported
version as well as Python 3.12 and 3.14. The Docker images already use Python
3.12. The regenerated lockfile removes Python 3.10-only dependency resolutions;
it preserves the versions selected for supported interpreters.

Changing the Python support declaration does not upgrade an existing machine,
move document storage, or require a graph rebuild. Keep deployment-specific
credentials in the existing approved service configuration.

## New chunk configurations

Check `CHUNK_SIZE`, `CHUNK_F_SIZE`, `CHUNK_R_SIZE`, `CHUNK_V_SIZE`, and
`CHUNK_P_SIZE`, constructor arguments, and `addon_params["chunker"]`. Any explicit
`chunk_token_size` must be at least 64. The default sizes remain unchanged.
Keep overlap below the effective size for strategies that use overlap.

The same minimum applies to new REST text requests, new uploaded/scanned
filename hints such as `paper.[-R(chunk_ts=64,chunk_ol=0)].md`, and startup
`ONTORAG_PARSER` rules. Invalid REST request parameters fail validation before
work is scheduled; invalid upload hints are rejected before the upload is
accepted. Scan ingestion records the invalid hint as a document error.

Validation also runs before the core enqueue operation writes its chunk-options
snapshot. This catches explicitly supplied per-document options and nested
`addon_params` mutations that bypass the constructor. Replacing `addon_params`
with an invalid configuration leaves the previous configuration intact.

## Existing documents and custom strategies

Do not rewrite stored `full_docs.chunk_options` to satisfy the new minimum.
Processing and retry consume the accepted snapshot without applying the new
configuration minimum. Filename hint parsing and canonicalization retain the
old floor of 1, so older filenames still resolve to the same document identity
and remain findable for deletion. A new ingestion of the same undersized hint
must instead select a size of at least 64.

Fixed-token, recursive-character, semantic-vector, paragraph-semantic, and
custom strategies remain available. Direct low-level chunker calls retain
their existing behavior; the new 64-token minimum is an ingress constraint,
not a rewrite of chunk boundaries or persisted content.
