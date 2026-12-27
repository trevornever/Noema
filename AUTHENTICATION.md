# Authenticated API mode (Keycloak)

Noema has two mutually exclusive modes:

- `local` (default): anonymous access, intended for a trusted single-user
  localhost host only. Never publish this mode behind an Internet-facing proxy.
- `oidc`: a bearer access token is required for stream, tree and export.
  The browser studio is intentionally disabled in this mode until interactive
  authorization-code/PKCE login and logout are implemented. Use an authenticated
  API client. The unauthenticated health endpoint exposes only liveness details.

## Configure an existing Keycloak deployment

Use a TLS-protected, self-hosted Keycloak realm. See the
[official OIDC endpoint guide](https://www.keycloak.org/securing-apps/oidc-layers).
Create a confidential resource-server client (for example `noema-api`) and
configure a client scope/audience mapper so the access tokens issued to approved
interactive or API clients contain `noema-api` in `aud`. Configure the
introspection response to include the standard access token claims
`typ=Bearer`, `sub`, `iss`, `aud`, `exp` and `active=true`.
Use ordinary bearer access tokens, not ID, refresh, or offline tokens.
Do not enable direct password grants merely to test the integration.

Set the following in your private `.env` (not the repository):

```dotenv
NOEMA_AUTH_MODE=oidc
NOEMA_AUTH_ISSUER=https://identity.example/realms/noema
NOEMA_AUTH_INTROSPECTION_URL=https://identity.example/realms/noema/protocol/openid-connect/token/introspect
NOEMA_AUTH_CLIENT_ID=noema-api
NOEMA_AUTH_CLIENT_SECRET=<your confidential client secret>
NOEMA_AUTH_AUDIENCE=noema-api
```

Replace example domains with the actual issuer and use a certificate trusted by
the container's OS. Keep the Compose port bound to loopback. Restart the app
with `docker compose up -d --build noema`. OIDC configuration is validated at
factory initialization; incomplete or insecure configuration aborts startup.
Keycloak itself is not bundled or deployed by this change.

Acquire an access token through an approved OAuth client using its supported
login flow. Send it only in the HTTPS Authorization header. For a local
loopback smoke test, Bash can read the token without echoing it:

```bash
read -rs -p "Access token: " TOKEN; printf '\n'
printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | \
  curl --fail-with-body --config - http://127.0.0.1:8000/api/v1/sessions/smoke/tree
unset TOKEN
```

Missing or rejected credentials return 401. Identity-provider failure returns
503, never anonymous access. Authorization is checked at the beginning of each
request; an in-flight streaming response is not re-introspected until the next
request. No credentials are persisted by Noema. Introspection uses the configured
HTTPS endpoint only, without following redirects or caching token responses.

## Session ownership and backups

The public session identifier remains stable across token renewal and process
restarts. Internally, authenticated sessions are namespaced by a versioned
SHA-256 digest of the verified issuer, subject, and public session ID, using a
reserved prefix that no public session ID can contain. A different identity
using the same public ID sees its own empty tree or its own data, never another
user's data. Each parent lookup is scoped to this namespace before streaming.

Anonymous legacy data is not automatically assigned to the first user who
names a session. It remains accessible in trusted local mode only. Authenticated
data remains unreachable through local-mode API routes. An explicit, reviewed
ownership migration is required to transfer legacy data. Changing issuer or
subject identifiers changes session resolution; preserve them across identity
provider recovery. The database backup must be accompanied by a separate
Keycloak realm/identity backup and secure configuration recovery plan.

## Remaining release gates

This is the authenticated API milestone, not a public deployment: test a real
Keycloak realm, add interactive browser/mobile PKCE flows and logout, establish
TLS ingress and operational rate limits, verify revocation/expiry under load,
and rehearse identity plus database recovery before public exposure.
