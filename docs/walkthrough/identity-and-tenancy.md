# Identity and tenancy

Every request is made by a principal: a signed-in user (with a role in one tenant: `viewer`,
`operator` or `admin`), a tenant's service key (`sk_...`), or a platform administrator. The
scopes in the tables of these walkthroughs come from that role or key. Tenant isolation itself is
Postgres row-level security, forced on every tenant-scoped table; see
[decision 0001](../adr/0001-row-level-security-for-tenancy.md). The commands below assume an API
on port 8000, run on the host as in [Running sentrel on the host](../development.md).

## Try it

```bash
curl localhost:8000/healthz
curl -s localhost:8000/api/v1/auth/login -H 'content-type: application/json' \
  -d '{"email":"admin@northwind-cold.example","password":"<your password>"}'
curl -s localhost:8000/api/v1/sites -H 'authorization: Bearer <accessToken>'
```

Interactive docs are at `/api/v1/docs`.

## Users

Create another user (for example a platform administrator):

```bash
uv run sentrel admin create-user --email ops@example.com --display-name "Ops" [--platform-admin]
```

Without `--password` the command prompts for it (hidden, entered twice). Pass
`--password <10+ characters>` instead to set it non-interactively.

## Platform administrators

A platform admin belongs to no tenant. To act inside one (the tenant-scoped routes), send
`X-Sentrel-Tenant: <tenant slug>` with the request; the header is ignored for everyone else.

## Endpoints

All under `/api/v1`. Send `Authorization: Bearer <token or service key>`; JSON is camelCase.
`/tenants` routes need platform administration; the rest act inside the caller's tenant.

| Method | Path | Scope |
| --- | --- | --- |
| POST | `/auth/login` | none (unauthenticated) |
| GET | `/auth/me` | any credential |
| POST | `/auth/switch` | a signed-in user (not a service key) |
| POST, GET | `/tenants` | `tenants:manage` |
| GET, PATCH, DELETE | `/tenants/{id}` | `tenants:manage` |
| POST, GET | `/members` | `members:manage` |
| PATCH, DELETE | `/members/{id}` | `members:manage` |
| POST, GET | `/service-principals` | `principals:manage` |
| DELETE | `/service-principals/{id}` | `principals:manage` |
| GET | `/sites`, `/sites/{id}`, `/sites/{site_id}/zones`, `/zones/{id}` | `hierarchy:read` |
| POST, PATCH, DELETE | `/sites`, `/sites/{id}`, `/sites/{site_id}/zones`, `/zones/{id}` | `hierarchy:write` |

## Known limits

- **No server-side sign-out.** There is no refresh token and no revocation list: an access token
  stays valid until it expires (`SENTREL_ACCESS_TOKEN_MINUTES`, 60 by default). The role is
  read on every request, not from the token, so a role change applies at once. Switching
  tenant (`/auth/switch`) issues a token for another of the user's tenants with the same
  expiry as the one presented, so it never extends a session.
- **No password change or reset.** A password is set once: by `sentrel admin create-user`, by
  `POST /members` when it creates the user, or by the seed.
- **No single sign-on.** Email and password, or a service key; no OAuth or SAML.
- **Sign-in has no rate limit per client address**; put one in front of `/api/v1/auth/login`
  (the [deploy runbook](../deploy.md#limits) suggests a Cloudflare rule).
- **Service keys never expire**; revoke them by hand (`DELETE /service-principals/{id}`).
- **One role per user per tenant.** A user can belong to several tenants, with a role in each.
