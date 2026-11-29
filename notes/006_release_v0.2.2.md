# Wheelhouse v0.2.2

A recovered publisher metadata request no longer poisons an otherwise valid lock. Wheelhouse tracks recognized transient transport failures by the exact upstream GET URL and clears one only after that same resource is read completely. This applies to publisher pages, metadata sidecars, selected proxy tunnel failures and interrupted response bodies. uv's existing bounded retries and the declared sources and routes remain unchanged.

Integrity, package identity, metadata schema, source-policy, authorization and certificate failures remain fatal even when a later request succeeds. An unrecovered speculative request still prevents lock publication even if uv resolves the requested packages. Failed resolution preserves the existing lock and does not download wheels. HTTP error responses are closed before their diagnostics are retained.

Qualification includes the complete artifact suite with uv 0.10.0 and 0.13.6 under the existing 64-task limit. Regressions demonstrate successful same-resource recovery, exhausted transport failures, persistent semantic and security failures, and an unresolved speculative request despite a successful resolver exit. This release does not change provider runtime behavior or qualify CUDA image builds or GPU execution.
