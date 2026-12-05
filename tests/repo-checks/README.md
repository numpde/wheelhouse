# Tool repository checks

Bundle checks exercise deterministic standalone construction and isolated imports.
Release-note checks retain the Tool publication convention: each paragraph or list
item occupies one source line. Generic Python quality rules belong to Ruffer and
are no longer copied into this repository.

Run `make tests/repo-checks DOCKER_CONTEXT=<context>` after building the declared
`tool` image. The common operation retains captured inputs, outputs and worker logs.
