# Signed hint contract

No route, runtime dependency or production adapter is enabled. The test
fixture is synthetic. Before wiring to the optional service verify the
exact deployed server, signature bytes and header, delivery freshness,
event mapping, actor IDs, bot exclusions and REST pagination. An adapter
must be bound to one configured server, version and secret. Reject malformed
and ambiguous headers at the proxy. Cap request time, rate and bytes there.
Never derive a network destination from the body. No browser auth fallback.

HintGate accepts at most 8 KiB and checks signature before parsing. Only
preconfigured zero-argument targets may run. A target must resolve current
scope, perform bounded #81 REST synchronization and return True only after
a successful commit. Never trust the hint as feedback. No review path.

Single process, one in-flight target, at most one sync start per second.
Retry busy or failed delivery with bounded backoff. Cache up to 256 successful
body digests for five minutes. This only coalesces duplicates. It does not
guarantee freshness or durable replay protection. Restart loses pending
hints and cache. Authoritative #81 idempotency and scheduled full CLI sync
remain required for lost, edited, deleted and out-of-order observations.
No raw logs, review, publication or active knowledge updates.
