# 8. Deploy on one host behind a Cloudflare Tunnel

## Status

Accepted, 2026-11-22. Supersedes the Google Cloud target (Cloud Run, Cloud SQL, Pub/Sub, Cloud
Scheduler, Cloud Storage) for this build.

## Context

sentrel was first shaped to run on Google Cloud, and the code still shows it: the forwarder
posts a Pub/Sub-push-shaped envelope to `/internal/broker/push`, the scheduler calls internal
HTTP routes the way Cloud Scheduler would, the blob store has a Cloud Storage backend, and
migrations are a separate command. The public instance, though, is meant to run on an
always-on Mac mini that already serves the author's personal website. A managed database, a broker host and a
set of cloud services would cost money every month for a demo, and need infrastructure code
that nothing else in this repository uses.

## Decision

The public deploy is configured as the one-command demo's compose file plus an overlay, on one
host, reached only through a Cloudflare Tunnel. The repository holds the configuration and
[the runbook](../deploy.md); creating the tunnel and starting it are the runbook's steps:

- `compose.public.yaml` sets `SENTREL_ENV=public` (development secrets refused, JSON logs),
  reads every secret from a git-ignored `.env.public`, publishes no host port, and adds a
  pinned `cloudflared` that dials out to Cloudflare;
- the tunnel is remote-managed; its ingress, committed as `deploy/cloudflared/ingress.yml` and
  checked by `tests/test_deploy_config.py`, publishes only
  `^/(api/.*|app(/.*)?|mcp|healthz|readyz)$` to `api:8000` and the MQTT hostname to EMQX's
  WebSocket listener; everything else is the edge's 404;
- as a second line, the app answers 404 to any `/internal/*` request carrying
  `Cf-Connecting-Ip` (`InternalRefusalMiddleware` in `src/sentrel/main.py`);
- `scripts/verify_public.sh` tells the edge's 404 from the app's, path by path.

No Terraform and no Cloud Run in this build.

## Alternatives

| Option | Verdict |
| --- | --- |
| Cloud Run, Cloud SQL, Pub/Sub, Cloud Scheduler, Cloud Storage | Superseded for this build: monthly cost and infrastructure code; kept below as the documented move. |
| A host with an open inbound port | Rejected: exposes the machine and makes it manage TLS certificates. |
| Port forwarding on a home router | Rejected: the same exposure, plus a changing address. |
| Kubernetes on the host | Rejected: an orchestrator for one machine and one image. |

**What a Cloud Run move would change.**

1. **Internal routes would need identity-token checks.** A Cloud Run service URL is public, so
   `/internal/*` could no longer rely on a private network and the tunnel's path filter. Each
   caller (Pub/Sub, Cloud Scheduler, the broker) would present a Google-signed identity token
   that the app verifies (audience and service account), beside or instead of the shared
   secrets in `src/sentrel/internal/auth.py`; or the internal routes would move to a second,
   internal-only service.
2. **Pub/Sub push** would replace the forwarder's HTTP post: the forwarder publishes to a
   topic, and a push subscription with an identity token delivers to `/internal/broker/push`.
   The envelope is already that shape; the forwarder's retries and dead-letter file become the
   subscription's retry policy and dead-letter topic.
3. **The migrate job** would be a Cloud Run job run before each new revision takes traffic, not
   a compose one-shot; the seed likewise, or not at all.
4. **Terraform** for the project: services, jobs, Cloud SQL, Pub/Sub, Scheduler jobs (one per
   scheduler loop), service accounts and IAM, Secret Manager.

EMQX would still need a host that accepts long-lived MQTT connections, and the `gcs` blob store
would turn public snapshots on.

## Consequences

Positive:

- No inbound port and no certificates on the host; Cloudflare terminates TLS.
- No running cost beyond the machine; the deploy is the demo's compose file, which CI's
  `demo-smoke` boots on every push, plus an overlay.

Negative:

- One machine: no redundancy; a power cut or an OS update takes the demo down.
- Backups are a manual `pg_dump` (see the runbook).
- The ingress lives in Cloudflare's dashboard; the committed copy, its test and the verify
  script guard against drift, but cannot prevent it.
- Cloudflare drops a request that sends nothing for 100 s.
- Public camera snapshots are off (the local blob store is not published).

## Revisit if

- The demo needs uptime beyond one machine, or real users arrive.
- Traffic outgrows the host.
- Showing a cloud deploy becomes the point.
