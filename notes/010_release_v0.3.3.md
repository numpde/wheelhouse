# Wheelhouse 0.3.3

Wheel acquisition retries transient proxy CONNECT failures while opening the HTTP response: the existing 502, 503 and 504 tunnel-error signature gets at most three attempts, separated by one and two seconds. Streaming, verification and publication still run once. HTTP responses, TLS failures, timeouts and partially received wheels do not trigger this retry; the verified pool and lock remain unchanged after failure.

Resolver metadata fetching uses the same tunnel-error classifier. Source selection, wheel hashes and interpreter compatibility admission are unchanged.

Publication uses the previously issued Tool image as its interpreter and resolver environment, then builds and tests the candidate artifact from the operation's captured source. Both declared uv versions run the complete unit suite before publication.
