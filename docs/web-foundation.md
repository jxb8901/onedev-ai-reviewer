# Optional service boundary

Only a WSGI callable is provided. Import oar.web_service.create_app from an
independent service entry point. Default construction returns 404 everywhere.
Trusted startup settings must explicitly enable it and supply a fixed HTTPS
origin. Restart with defaults to disable. Only GET /healthz returns ok.
This indicates process liveness alone. No ledger, login, links or UI.

Before deployment obtain approval for the runtime, production WSGI server
and offline dependency bundle. Under a dedicated unprivileged service manager
account, bind the host itself exclusively to 127.0.0.1. The callable can check
the peer but cannot enforce socket binding. Keep real socket peer metadata,
strip forwarding headers, restrict Host and terminate verified HTTPS at the
enterprise proxy. Restrict health access to monitoring. Cap headers, request
time, rate and body at the proxy and host before buffering (8 KiB body by
default). Reject ambiguous framing. Disable request dumps, debug pages and
access logs containing URIs, credentials or bodies. The app logs nothing.
Stop the host and remove the proxy route to roll back. CLI is unaffected.

The proxy must replace Host with the exact configured authority including
any explicit port. Use a DNS name or IPv4 literal. A mismatched authority
fails closed, even for health probes. Forwarded headers cannot configure
this boundary. The synthetic lifecycle test starts an ephemeral loopback
WSGI test harness for one request at a time. It never installs a server.
The production host, proxy and service manager remain unverified.
