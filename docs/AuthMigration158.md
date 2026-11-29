# Authentication migration from LightRAG v1.5.8

OntoRAG now protects the Ollama-compatible `/api/*` routes by default and uses
account credentials for protected browser access. Programmatic API keys remain
supported by the backend. The WebUI no longer collects, stores or sends them.

## Deployment behavior

| Server configuration | WebUI | Programmatic clients |
| --- | --- | --- |
| `AUTH_ACCOUNTS` configured | Sign in with an account; requests use its bearer token | Valid account bearer token, or a configured `X-API-Key` |
| API key configured, no accounts | Configuration-required screen in both `/webui` and `/workspace` | Valid `X-API-Key` |
| No accounts and no API key | Guest access, as before | Unauthenticated access |

`GET /auth-status` publishes `api_key_configured` as a boolean alongside
`auth_configured`. It never returns the API key. Older servers that omit the
capability field do not qualify for automatic guest access: update the backend
and WebUI together. Discovery failures show a retryable unavailable screen.

## Migrating an API-key-only installation

Keep the existing API key for programmatic clients. Configure `AUTH_ACCOUNTS` and
a strong, non-default `TOKEN_SECRET` through the deployment's approved secret
provisioning process, restart the backend, and sign in with an account. Do not
remove the API key to make the browser fall back to guest access. In this owner's
environment, credential values stay in Vaultwarden and are provisioned by the
owner through the broker; documentation and project files contain references only.

Both browser entry points check server capabilities before mounting protected
screens. A stale guest token is cleared when the server switches to account
login. Ordinary and streaming WebUI requests carry only the current bearer token;
login and authentication discovery omit stale credentials. A key-related rejection
triggers capability discovery without retrying the failed operation with a key.

At startup, the browser removes `apiKey` from supported legacy settings envelopes
without deleting themes, languages, query preferences, histories or session tokens.
Hydration and persistence also strip the removed field, preventing old-tab data
from restoring it to the active settings store. A failed cleanup uses the existing
migration error/retry barrier. Future-version envelopes remain untouched for
rollback safety; this build never hydrates or transmits their credentials. Close
older WebUI tabs after upgrading so they cannot rewrite their obsolete settings.

## Ollama-compatible clients

The default `WHITELIST_PATHS` is now `/health`. With authentication configured,
Ollama-compatible clients must supply a valid configured `X-API-Key` or account
bearer token, including for `/api/version` and `/api/tags` discovery. Health probes
remain public and disclose detailed runtime configuration only to valid callers.

An explicit `WHITELIST_PATHS` still wins. Existing deployments that explicitly set
`/health,/api/*` retain public Ollama access until the operator removes that
exception. Remove it to adopt the new protection; no existing deployment files or
credentials are modified by this code migration.

OntoRAG deliberately applies the `/health` default consistently, including
account-only deployments. Upstream v1.5.8 conditionally retains `/api/*` in its
default whitelist when no API key is configured. A server with neither accounts
nor a key remains open regardless of this default.

## Verification

Regression coverage checks authentication discovery, actual Ollama route access,
account and guest entry behavior, streaming and ordinary request headers,
capability changes, and atomic legacy-key removal. Tests use synthetic credentials
and mocked services; they do not verify any deployed credential or change a live
server's authentication settings.
