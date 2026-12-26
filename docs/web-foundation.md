# Restricted intranet host

Python 3.6 is EOL. This stdlib WSGI host is a limited internal MVP, unsuitable
for general production or public exposure. No pip install, daemon autostart
or CLI dependency. Leave it disabled unless isolation is independently verified.

The ordinary offline package includes src/oar/web_host.py. After verifying
package identity and checksum, install as usual. Use a dedicated unprivileged
account, a protected working directory and owner-only external settings.
Run from the installed prefix with a clean environment and fixed source path.

    cd /opt/oar
    PYTHONPATH=/opt/oar/src python3 -B -m oar.web_host --config /etc/oar/web.json

An empty object exits without binding. A synthetic example for a verified
single audience is shown below. Never assert these flags without approval.

    {"enabled":true,"mode":"trusted-intranet","origin":"https://review.example.invalid",
     "project":"group/name","network_verified":true,"audience_safe":true}

Bind is fixed to 127.0.0.1:8765. Restrict local users and firewall access.
An operator-approved HTTPS proxy must enforce the network audience, replace
Host with the exact configured authority, strip forwarded identity headers,
reject ambiguous framing and chunked requests, cap headers and bodies
(8 KiB each), set total deadlines and rate limits before buffering, suppress
URI/body/credential logging and restrict /healthz. The host has a 5-second
socket inactivity timeout, one active request, backlog four and 60 requests
per minute globally. It cannot enforce the proxy's wall-clock deadline.

Under an approved service manager stop with SIGTERM, restart after configuration
changes, verify the health response and absence of listener on shutdown.
Disable by removing the proxy route, stopping the process and setting
enabled false. Confirm CLI still runs. Do not deploy based on synthetic CI.
