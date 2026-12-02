# Deploying the denoise service on whiteale

The service listens on `127.0.0.1:8300` and is published as `https://denoise.metabolomics.us`
through nginx. Three pieces live outside this repository and need the operator: the nginx vhost,
the DNS record with its certificate, and the unit and config on whiteale. There are no secrets and
no environment variables: the YAML config is the only configuration.

> **Automatic deployment (current).** Production no longer follows sections 1-6 by hand. Every push
> to `main` that passes `gate` and `service-gate` runs the `deploy` step (`ops/ci/woodpecker-deploy.sh`),
> which asks the head `kvm-node-12` to deploy that commit to `kvm-node-7` and `kvm-node-8`. Everything
> privileged lives in the `denoise_deploy` and `denoise_nodes` roles and the nginx vhost of
> `metabolomics-us/fiehnlab-slurm-cluster`; its `docs/runbooks/denoise-service.md` lists the one-time
> operator steps (certificate, roles, Warewulf overlay, GitHub deploy key, Woodpecker secret
> `denoise_deploy_ssh_key`) and the rollback. This repo supplies data only: `requirements-service.lock`
> (hash-pinned; regenerate with `uv pip compile requirements-service.in --python-version 3.9
> --python-platform x86_64-manylinux_2_28 --generate-hashes --only-binary :all: -o requirements-service.lock`)
> and `ops/deploy/smoke.json` (expected fingerprint and a smoke request; update it in the same commit as
> any chemistry change). Sections 1-6 remain as a single-host fallback.
>
> This applies to the REST service only. The MCP endpoint (`denoise_mcp/`, section 7) is not part of
> that step: it is a manual git checkout on whiteale that is updated by hand.

## 1. nginx vhost

This vhost already exists and is managed: `ansible/roles/nginx/files/conf.d/denoise.conf` in
`metabolomics-us/fiehnlab-slurm-cluster`. It declares `upstream denoise_backend` with the two service
nodes on the private 192.168.5.0/24 fabric (`192.168.5.26:8300`, `192.168.5.27:8300`,
`hash $remote_addr consistent`, `max_fails=2`), an `:80` server that answers the ACME challenge and
301s everything else, and a 443 server with `client_max_body_size 2m`, `proxy_read_timeout 60s`,
keepalive, and `proxy_set_header X-Forwarded-For $remote_addr`.

That last line is the one to defend in review. The service trusts the FIRST `X-Forwarded-For` entry
as its rate-limit key (`trusted_proxy: true`), so the proxy must overwrite the header, never append:
`$proxy_add_x_forwarded_for` would keep a client-supplied value in front and let any client choose
its own key. And `$remote_addr` has to be the real client: after any change, make a request from a
known machine and check nginx's access log shows that machine, not a router. If NAT hides client
addresses, every request shares one rate-limit key and the limiter degenerates into one shared bucket.

The role owns whiteale's whole `conf.d` and ships it with purge enabled (`nginx_conf_d_purge: true`),
so a hand-placed file there is deleted on the next run. Anything you want to keep belongs in the role.

`location /` also publishes `/docs` and `/openapi.json`. That is intended: they are the public
API documentation and expose nothing the API does not already offer.

It also publishes `/mcp`, the *connect an agent* guide (`denoise_service/static/mcp.html`, served by
the app itself, static HTML with no script of its own). No vhost change is needed for it, and it is
not the MCP endpoint: that is a different name, `denoise.mcp.metabolomics.us`, below.

## 2. DNS and TLS

Operator-owned: nothing in this repository holds a key, a certificate, or the Route 53 credentials.
Both names point at whiteale (`128.120.143.172`), and they are issued differently, because that is
how the estate does each:

- `denoise.metabolomics.us` is a **DNS-01** lineage: the `certbot` role lists it in
  `certbot_dns_certs` and issues it with `--dns-route53`. Adding a name there needs the IAM user's
  `_acme-challenge` permission widened first, or issuance fails on the TXT record.
- `denoise.mcp.metabolomics.us` is a **HTTP-01 webroot** lineage, the same way
  `mcp.metabolomics.us` and `masswiki.mcp.metabolomics.us` get theirs, because the vhost already
  serves `/.well-known/acme-challenge/` from `/var/lib/letsencrypt`:

  ```bash
  sudo -u certbot /usr/local/sbin/certbot-apptainer certonly --webroot \
      -w /var/lib/letsencrypt -d denoise.mcp.metabolomics.us \
      --non-interactive --agree-tos -m berlinguyinca@gmail.com --key-type ecdsa
  ```

  It has to run as `certbot`, not root: the wrapper refuses uid 0. Renewal is the
  `certbot-apptainer.timer`, and the deploy hook touches the stamp a root `.path` unit watches, so
  nginx reloads itself after a renewal -- certbot never gets a way to run anything as root.

Order matters at first install: nginx will not load a 443 server whose certificate files are missing,
so `nginx -t` fails until the certificate exists. Put an `:80`-only copy of the vhost's first server
block in `conf.d` (that is all the challenge needs), issue, then install the real file.

## 3. Install the unit and config on whiteale

```bash
sudo useradd --system --home-dir /opt/denoise-service --shell /usr/sbin/nologin denoise
sudo mkdir -p /opt/denoise-service /etc/denoise-service
sudo git clone https://github.com/metabolomics-us/impossible-mass-denoise.git /opt/denoise-service/app
sudo python3 -m venv /opt/denoise-service/venv
sudo /opt/denoise-service/venv/bin/pip install -r /opt/denoise-service/app/requirements.txt \
    --require-hashes -r /opt/denoise-service/app/requirements-service.lock
sudo cp /opt/denoise-service/app/denoise_service/config.example.yaml /etc/denoise-service/config.yaml
sudo cp /opt/denoise-service/app/ops/deploy/denoise-service.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now denoise-service
systemctl status denoise-service
curl -s http://127.0.0.1:8300/healthz
```

Keep `host: 127.0.0.1` and `trusted_proxy: true` in the config (nginx is the only client).
The unit runs as the unprivileged `denoise` user with a read-only file system and a 1 GiB memory
cap. To update, `git pull` in `/opt/denoise-service/app` and `sudo systemctl restart denoise-service`.

## 4. Smoke test from outside

```bash
curl -s https://denoise.metabolomics.us/healthz
curl -s -X POST https://denoise.metabolomics.us/v1/classify \
     -H 'Content-Type: application/json' \
     -d '{"mode":"neg","peaks":[[104.11,100],[86.06,45],[96.9691,10]]}'
```

The first returns the status and chemistry fingerprint; the second returns one entry per peak
with a `possible` flag and a `summary`. The conversion endpoint is checked the same way:

```bash
curl -s -X POST https://denoise.metabolomics.us/v1/convert \
     -H 'Content-Type: application/json' \
     -d '{"mode":"pos","text":"181.0707:100 100.5:20 85.0284:40"}'
```

It returns the input text in its own format with the impossible ions removed
(`181.0707:100 85.0284:40`) plus one `records` entry per spectrum.

## 5. Rollback

```bash
sudo systemctl stop denoise-service
```

Nothing else depends on the service. BinView degrades with a visible note while it is stopped.
Use `sudo systemctl disable denoise-service` as well to keep it down across reboots.

## 6. Operations notes

- The service keeps one worker on purpose. One process owns the formula cache, the rate limiter
  and the work queue; more workers would each hold their own copy and the limits would no longer
  mean what the config says. Do not add `--workers` or run a second instance behind nginx.
- The lookup cache is cleared by the service itself: on a timer (`cache_clear_seconds`, default
  3600) and after any job that leaves more than `max_cache_entries` (default 200000) entries.
  No cron job is needed. Work per request is bounded by `max_request_lookups` (default 200000)
  and each client may have `max_inflight_per_client` (default 4) jobs in flight.
- Access-log lines now go to stderr, so `journalctl -u denoise-service` shows one line per
  request with method, path, status, ion count and milliseconds. The service never logs spectrum
  contents. Client addresses are not in that line; nginx's access log is still where they live.
- `ExecStart` uses `python -B`: with `ProtectSystem=strict` the service cannot write
  `__pycache__`, and the write would fail silently (a startup cost only). `-B` is optional.

## 7. The MCP endpoint (`denoise.mcp.metabolomics.us`)

`denoise_mcp/` is a second surface on the same host: the same filter, spoken as Model Context
Protocol so agents and IDE clients can call it. It listens on `127.0.0.1:8301` and is published as
`https://denoise.mcp.metabolomics.us/mcp`. The nginx vhost, the DNS record and the certificate for
this name are operator-owned, as they were for the REST service before roles took over.

> **denoise-mcp is deployed by hand, not by CI (as of 2026-12-02).** On whiteale it is a manual git
> checkout at `/opt/denoise-mcp/app`. Merging to `main` auto-deploys only the REST service, to
> `kvm-node-7` and `kvm-node-8`; it does NOT update denoise-mcp, which can therefore run an older
> commit than the REST service until someone moves it. To update denoise-mcp, an operator on whiteale:
>
> 1. moves the checkout to the new commit (`git fetch` and check out the commit in
>    `/opt/denoise-mcp/app`);
> 2. reinstalls `requirements-mcp.lock` into `/opt/denoise-mcp/venv` if it changed;
> 3. restarts the unit (`sudo systemctl restart denoise-mcp`);
> 4. checks the startup log fingerprint and the smoke requests below against `ops/deploy/smoke.json`.

Two files in this repository describe it: `ops/deploy/nginx-denoise-mcp.conf` (vhost) and
`ops/deploy/denoise-mcp.service` (unit). The vhost differs from the REST one on purpose: an MCP call
is a long streamed response, so it needs `proxy_buffering off` and a long `proxy_read_timeout`, or
progress notifications arrive bundled at the end and long cleans 504.

The vhost serves `/mcp` and nothing else: every other path gets a 404 that names
https://denoise.metabolomics.us/mcp, where the guide people and agents read lives (on the REST host,
see section 1). A browser opened on the endpoint address therefore lands on instructions instead of a
protocol error. Keep this repository's copy (`ops/deploy/nginx-denoise-mcp.conf`) byte-for-byte identical to
the role's copy (`ansible/roles/nginx/files/conf.d/denoise-mcp.conf` in
`metabolomics-us/fiehnlab-slurm-cluster`) — that role owns `conf.d`, ships it with
`nginx_conf_d_purge: true`, and rewrites the file. The role also runs
`scripts/test-nginx-conf-d.sh`, which re-states the one http-context rule nginx would
otherwise enforce at load time on the whole host. One trap learned the hard way: `conf.d` files are included
into a single http context, and nginx refuses the same directive twice in one context. This file once
carried `limit_req_status 429;` at http level, which the estate's `flasheic-mcp.conf` already sets
there; `nginx -t` failed with "limit_req_status directive is duplicate" and the whole reverse proxy
stopped reloading, not just this vhost. `denoise_mcp/tests/test_deployable.py` now forbids re-adding
it.

It gets its own venv, because the MCP SDK needs Python >= 3.10 while the REST service runs on the
nodes' system Python 3.9:

```bash
sudo dnf -y install python3.12 python3.12-pip          # appstream on Rocky 9; 3.9 is the system default
sudo useradd --system --home-dir /opt/denoise-mcp --shell /usr/sbin/nologin denoise  # same user as the service
sudo mkdir -p /opt/denoise-mcp
sudo git clone https://github.com/metabolomics-us/impossible-mass-denoise.git /opt/denoise-mcp/app
sudo python3.12 -m venv /opt/denoise-mcp/venv            # >= 3.10: the MCP SDK refuses 3.9
sudo /opt/denoise-mcp/venv/bin/pip install -r /opt/denoise-mcp/app/requirements-mcp.lock
    # regenerate that lock the same way as the service one:
    # uv pip compile requirements-mcp.in --python-version 3.12 --python-platform x86_64-manylinux_2_28
    #     --generate-hashes --only-binary :all: -o requirements-mcp.lock
sudo cp /opt/denoise-mcp/app/ops/deploy/denoise-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now denoise-mcp
journalctl -u denoise-mcp -n 20            # expect: "tables loaded: ... fingerprint <fp> | ceiling 1700 Da"
curl -s http://127.0.0.1:8301/mcp -o /dev/null -w '%{http_code}\n'    # 421: alive, and refusing a Host that is not the allowlisted name
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8301/mcp \
    -H 'Host: denoise.mcp.metabolomics.us' -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    --data '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'
    # 200, and the body names four tools. `Accept` must cover both media types (`*/*` also does);
    # naming one of them, or sending no Accept at all, is 406, and a POST with no Content-Type is
    # 400. All three are asserted in denoise_mcp/tests/test_http_hosting.py.
```

Readiness is `GET /healthz`, in the uniform WCMC shape `{status: ok|degraded|down, version,
checks: [{name, status, latency_ms}]}` (200 for ok and degraded, 503 for down), served by the same
process and proxied by the `location = /healthz` block in `nginx-denoise-mcp.conf`. `GET /` and
`GET /health` are 404. `/healthz` applies the same Host allowlist as `/mcp` (421 otherwise), and
`version` is the package version (`denoise_mcp.__version__`). Asserted in `denoise_mcp/tests/test_http_hosting.py`. Never probe with
`GET /mcp`. To read the fingerprint, a bounded POST answers in hundredths of a second and, with
`service_info`, carries it:

```bash
curl -sS --max-time 10 -X POST https://denoise.mcp.metabolomics.us/mcp \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    --data '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' | head -c 120
    # 200, about 0.02 s through nginx, four tool names. Send
    # {"method":"tools/call","params":{"name":"service_info","arguments":{}}}
    # instead to get the table fingerprint and every limit, which is what smoke.json's `mcp` checks.
```

Never probe with `GET /mcp`: an `Accept` that offers `text/event-stream` (and `*/*` does) opens the
notification stream and stays open, so a check built on it reports a timeout on a healthy service.
The REST service is the surface that has a health endpoint -- `GET /healthz`, in
`denoise_service/app.py` -- and `/health` is 404 there too; sections 3 and 4 use `/healthz`.
`--stateless` on this unit means a restart costs a client only a new `initialize`, which is also why
there is no session store to lose.

Every limit `service_info` reports is a flag on the server (`--max-peaks`, `--max-batch`,
`--max-formula-ions`, `--max-model-ions`, `--max-result-peaks`, `--max-answer-bytes`), so tuning one
is an `ExecStart` edit and a restart, not a code change. `--max-answer-bytes` refuses values under
2048, which is what a bare summary costs on the wire: a smaller budget does not squeeze an answer, it
empties one, and the process says so at startup instead of serving `answer_oversized` to everyone. The
four work-budget limits (`max_label`, `max_label_lookups`, `max_request_lookups`,
`max_explanation_work_us`) are deliberately not flags: they bound the CPU one request may buy, and a
deployment that raises a size limit should not raise that by accident.

Smoke it the way a client does, with the JSON-RPC expectation in `ops/deploy/smoke.json` (`mcp`
block):

```bash
curl -s https://denoise.mcp.metabolomics.us/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \
  | head -5                              # an SSE frame: event: message / data: {...protocolVersion...}
```

Then call `clean_spectrum` with `smoke.json`'s `mcp.request` and check the answer against
`mcp.expect`. Every tool answers in the contract envelope `structuredContent` =
`{data, provenance, page, partial: {missing}, truncated}`, so the keys below live under
`structuredContent.data`: `data.summary` holds the counts (`2` kept, `2` removed) and the
fingerprint, `data.removed` is the list of removals with their reasons, and `data.kept` is
`null` until you ask for it with `include_kept: true`. `truncated` must be `false` here.

```bash
curl -sS --max-time 30 -X POST https://denoise.mcp.metabolomics.us/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"clean_spectrum","arguments":{"mode":"pos","peaks":[[181.0707,100.0],[100.5,20.0],[123.9,5.0],[85.0284,40.0]]}}}' \
  | sed -n 's/^data: //p' \
  | python3 -c 'import json,sys; e=json.load(sys.stdin)["result"]["structuredContent"]; s=e["data"]; print(s["summary"]["kept"], s["summary"]["removed"], s["summary"]["fingerprint"], s["kept"], [p["mz"] for p in s["removed"]], e["truncated"], e["partial"]["missing"])'
    # 2 2 5aae4ec26694da4d None [100.5, 123.9] False []
```

That `None` for `kept` is the right answer, not a fault: the kept peaks are opt-in because that
list is the part of an answer a caller rarely needs and the part that overflows a harness, and the
same reply says so in `kept_omitted` (`include_kept=true would add 2 peaks (~74 bytes as JSON)`).
A `clean_batch` too big for the 20 KB cap is trimmed to the leading spectra that fit; the dropped
ones are named in `partial.missing` (`spectra[N:M]`) and `truncated` is `true`.
`denoise_mcp/tests/test_deploy_contract.py` walks this same expectation against a real `--stateless`
server on a socket, so the file and the wire cannot drift apart again without a test naming it. The
fingerprint check that protects the REST release applies here too: `denoise-mcp` logs the table
fingerprint at startup, `ops/deploy/smoke.json` records the expected one, and
`python -m denoise_mcp --expect-fingerprint <fp>` refuses to start on a mismatch — a way to prove a
release is serving the chemistry you think it is before it takes traffic.

The two surfaces share nothing but the tables, so they can be restarted independently: stopping
`denoise-mcp` leaves the REST service and the web page untouched, and vice versa. `--stateless` in
the unit means a restart costs a connected client nothing but a new `initialize`.
