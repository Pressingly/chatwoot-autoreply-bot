# Changelog

Changes to `Pressingly/chatwoot-autoreply-bot`, by release tag.

Tags follow the release pipeline: `vYY.MM.N-rc.N` builds the sandbox image, `vYY.MM.N` the prod image.

Every PR into `foss-sandbox` adds its entry under **Unreleased**. When a tag is cut, rename that heading to the
tag and date and start a new **Unreleased** section. Put anything an operator has to act on under
**Behaviour changes**.

## Unreleased

### Added

- `CONNECT_EDGE_SECRET_REQUIRED=false` waives the `/connect` edge secret where a NetworkPolicy already admits only
  the edge proxy (Fleet's customer clusters, which cannot inject a per-app header). `CONNECT_REAL_EMAILS_ONLY=true`
  lets the Chatwoot administrator check run without `DEFAULT_EMAIL_DOMAIN`, for a Chatwoot that keys its mPass users
  on real emails only; a bare mPass id then matches no administrator. Both are off by default, so the bundle and
  GKE are unchanged. ([FOSS-890](https://pm.moneta.askii.ai/moneta/browse/FOSS-890/))

## v26.12.0 (2026-12-04)

### Added

- `/connect` takes an optional "About this business" description per inbox (at most 2000 characters), sealed
  beside the inbox's key with the same encryption and inbox binding. Admins can edit or remove it without
  re-pasting the key, removing the key removes it, and existing key records keep working without one. The
  reply path uses it ahead of `SYSTEM_PROMPT_ACCOUNT_<id>` and `SYSTEM_PROMPT`, as fenced business context.
  Changes are audited by length, never text.
  ([FOSS-865](https://pm.moneta.askii.ai/moneta/browse/FOSS-865/))
- Chatwoot administrators can use `/connect` for their own accounts: with `CHATWOOT_ADMIN_API_TOKEN` (a service
  user who is administrator in each account) the signed-in email is matched against the account's
  administrators, scoped per account, cached for 60 s and refused when Chatwoot cannot confirm the role.
  ([FOSS-865](https://pm.moneta.askii.ai/moneta/browse/FOSS-865/))

### Changed

- `/connect` now looks like Chatwoot instead of unstyled browser HTML: one inline stylesheet allowed by a
  `style-src` SHA-256 hash in the CSP (no `'unsafe-inline'`, every other directive unchanged), cards, a
  scrollable table, stacked form fields, error banners, dark mode and phone layout. Inboxes without a name or
  account yet show a muted hint, and an empty inbox list shows a friendly message.
  ([FOSS-864](https://pm.moneta.askii.ai/moneta/browse/FOSS-864/))

### Behaviour changes

- New `CHATWOOT_ADMIN_API_TOKEN` turns on `/connect` for each account's Chatwoot administrators and is now the
  main way in; `CONNECT_ADMIN_MPASS_IDS` stays as a break-glass list that manages every account. Either one turns
  the page on and needs `KEY_ENCRYPTION_KEY`, `KEYSTORE_VALKEY_URL`, `PUBLIC_BASE_URL` and `CONNECT_EDGE_SECRET`;
  `CHATWOOT_ADMIN_API_TOKEN` also needs `DEFAULT_EMAIL_DOMAIN`, matching Chatwoot's mPass users.
  The service user must be administrator in each account, and each account needs the `api_and_webhooks`
  feature. Audit lines now carry `via=role|allowlist` and `account=`.
  ([FOSS-865](https://pm.moneta.askii.ai/moneta/browse/FOSS-865/))
- The built-in scope guard (business support only) is now appended after every prompt, including
  `SYSTEM_PROMPT` and `SYSTEM_PROMPT_ACCOUNT_<id>`, followed by the handoff rule. Custom env prompts no longer
  need to restate the scope; the built-in default base is now only the style line.
  ([FOSS-865](https://pm.moneta.askii.ai/moneta/browse/FOSS-865/))
- Rolling back to v26.11.0 ignores inbox business descriptions, and saving a key on v26.11.0 drops that inbox's
  description. ([FOSS-865](https://pm.moneta.askii.ai/moneta/browse/FOSS-865/))

## v26.11.0 (2026-11-23)

### Fixed

- Startup again refuses a bot with no LLM source: a keystore counts only while `CONNECT_ADMIN_MPASS_IDS` turns
  the page on, so a host that only generated `KEY_ENCRYPTION_KEY` no longer starts and hands off every
  conversation. `CONNECT_TRUST_PREFERRED_USERNAME` reads any value but `true`, `1` or `yes` as off instead of
  refusing to start, matching how mpass-auth-proxy reads `LAUNCHPAD_EMAIL_CAPTURE`.
  ([FOSS-829](https://pm.moneta.askii.ai/moneta/browse/FOSS-829/))

### Added

- First release: a Chatwoot Agent Bot service that verifies signed webhooks on `POST /webhook`, keeps a
  per-conversation transcript in Valkey, debounces bursts into one reply per pending conversation, answers
  through any OpenAI-compatible LLM, and hands off to a human by opening the conversation on request, on the
  LLM's `[[HANDOFF]]` signal or on failure. Unauthenticated bodies are capped at `MAX_BODY_BYTES`, the LLM
  call and every Chatwoot call are time-boxed inside the lock lifetime, outstanding turns resume after a restart, and `/healthz` checks Valkey.
  ([FOSS-725](https://pm.moneta.askii.ai/moneta/browse/FOSS-725/))
- Per-inbox LLM keys: admins on `CONNECT_ADMIN_MPASS_IDS` paste a base URL, model and key for an inbox at
  `/connect` (mPass identity from `X-Auth-Request-Email`, CSRF token plus `Origin` check). The key is checked with
  one small completion, encrypted with `KEY_ENCRYPTION_KEY` and stored in `KEYSTORE_VALKEY_URL`. Replies use the
  inbox key, then the env key, else hand off with a private note; a rejected key hands off without retrying.
  A stored key is used only while its host is still on `LLM_BASE_URL_ALLOWLIST`, and LLM calls never follow
  redirects. With `CONNECT_TRUST_PREFERRED_USERNAME=true` (email-capture hosts only), an all-digit
  `X-Auth-Request-Preferred-Username` beside a real email header is matched as the admin's mPass id, so bare-id
  allowlists work there too.
  ([FOSS-829](https://pm.moneta.askii.ai/moneta/browse/FOSS-829/))

### Behaviour changes

- `LLM_API_KEY` and `LLM_MODEL` are now optional and act as the fallback for inboxes without a pasted key. The
  bot still refuses to start with neither an env LLM nor a keystore, or with `LLM_API_KEY` but no `LLM_MODEL`; a
  lone `LLM_MODEL` is ignored. Turning on `CONNECT_ADMIN_MPASS_IDS` needs
  `KEY_ENCRYPTION_KEY`, `KEYSTORE_VALKEY_URL` (an `appendonly`, `noeviction` Valkey), `PUBLIC_BASE_URL` and
  `CONNECT_EDGE_SECRET`, and Traefik must route `/connect` through mpass-auth and send the edge secret. ([FOSS-829](https://pm.moneta.askii.ai/moneta/browse/FOSS-829/))
