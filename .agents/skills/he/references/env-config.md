# Modular environment configuration (HE-ENV-CONFIG)

Reference specification for [HE-ENV-CONFIG](requirements.md#he-env-config).

## Activation

- A project opts in. The check is active only when one of these holds:
  - `environments` or `environments/` holds any non-schema entry (regular file, symlink, nested file, or non-JSON file; `environments/schema.json` and `environments/*.schema.json` stay ignored).
  - `shipping.environments` is a non-empty list in `hard-eng.gates.json`.
- Hosting manifests and deploy workflows never activate it: a static check cannot tell which projects are hosted, so it does not guess. Every other project stays unaffected, and an empty `shipping.environments` list counts as not set.

## Required environments

- `environments/local.json` is always required when active.
- When `shipping.environments` is set, it names the project's environments: it must include `"local"`, and each listed name needs its file. A project that has no production yet lists `["local", "staging"]` and adds `"production"` with its first production deploy.
- When `shipping.environments` is not set, `environments/production.json` is also required.
- `environments/staging.json` is required when `"staging"` is listed in `shipping.environments`, when `environments/staging.json` exists, or when `trello.json` exists at the repository root.
- Any extra environment name listed in `shipping.environments` must have a matching `environments/<name>.json`, every tracked `environments/<name>.json` must appear in `shipping.environments` when that key is set, and nested or non-JSON files under `environments/` fail.
- `environments` and `environments/*` edits always require a plan (protected in `.hooks/change_size.py`).

## Environment JSON rules

- Regular files only; symlinks at `environments`, `environments/*`, `.gitignore`, `.env*`, or tracked symlinks with a source suffix fail.
- Strict UTF-8 JSON object with at least one key, no duplicate keys, no lone UTF-16 surrogates, max nesting depth 64, and no `NaN`/`Infinity` or out-of-range non-finite numbers.
- The same key paths and JSON types across every environment file, including array element types (`null` is allowed only in `local.json` for scalar keys, never in hosted environments and never replacing an object or array).
- Hosted environments refuse blank strings, `null`, placeholders (`TODO`, `FIXME`, `TBD`, `CHANGEME`, `REPLACE_ME`, `YOUR_*`, `<...>` including placeholder URL hosts), malformed URLs, and loopback hosts (`localhost`, `*.localhost`, IPv4/IPv6 loopback, `0.0.0.0`, IPv4-mapped IPv6, and stdlib `socket.inet_aton` shorthand IPv4 forms across URLs and host keys), inside both scalars and arrays.
- `production.json` refuses Stripe test keys (`pk_test_`, `rk_test_`); non-production environments refuse live publishable keys (`pk_live_`).
- Zero secrets: refuses secret key names and sensitive ancestor sections (public/publishable qualifiers exempt only public API keys; setting names like `minLength`/`algorithm`/`ttl`/`header` stay allowed, also inside a section with a secret name, while a URL inside such a section is refused because it can carry a credential) and secret value patterns (provider secret prefixes, `Bearer`/`Basic`/`Token` auth headers, JWTs, secret webhook URLs, embedded URL passwords on any scheme, URL query signature parameters, and non-public Google API keys).
- The secret scan (`secrets-files`, `secrets-history`) judges these files too, with its rules unchanged. It flags a random value under a field whose name holds `key`, so name a publishable vendor key without that word (`stripe.publishable`, not `stripe.publishableKey` or `stripe.publishable_key`). It flags a Google API key by its shape under any name, so that value cannot sit in a tracked file.
- Production is isolated: `production.json` cannot share a canonical URL, a scalar isolating ID (string or numeric), or a per-project vendor host (`*.supabase.co`, `*.workers.dev`, `*.pages.dev`, `*.vercel.app`, `*.netlify.app`, `*.fly.dev`, `*.run.app`, `*.firebaseapp.com`, `*.web.app`) with any other environment, in the same field or across fields. Other environments may share values with each other, such as `local` using the staging backend. IDs that name the account, not the environment (`accountId`, `zoneId`, `tenantId`), may be shared. A shared multi-tenant API root (`apiUrl`, `baseUrl`, `endpoint` on a non-per-project host) stays allowed when a sibling `projectId`/`projectRef`/`tenantId`/`accountId`/`appId` value keeps production apart, and shared Sentry DSNs remain allowed. Keep a value that is the same everywhere in code, not in these files.

## Dotenv hygiene

- Tracked `.env`, `.env.local`, and `.env.*.local` files (case-insensitive, including symlinks) fail; example templates ending in `.example`, `.sample`, `.template`, or `.dist` remain allowed.
- Repository `.gitignore` (not local `.git/info/exclude`) is checked with `git check-ignore` on sample root and nested `.env.local` and `.env.*.local` paths.
- Tracked `.env.<env>` files (standard variants plus any declared environment name) fail with guidance to migrate non-secret values into `environments/<name>.json`.

## Single config owner

- Production source files (`.ts`, `.tsx`, `.mts`, `.cts`, `.js`, `.jsx`, `.mjs`, `.cjs`, `.py`, `.dart`, `.swift`, `.rs`, `.go`) outside config owners must not read environment variables directly (found by pattern on comment-stripped, string-masked code; import aliases are followed one step; reassigned or shadowed names are not tracked) and must not hard-code environment URLs, domains, publishable keys, or isolating IDs from `environments/*.json` inside string literals (literals are matched as written).
- Static bundler dead-code-elimination reads (`process.env.NODE_ENV`, `import.meta.env.{DEV,PROD,SSR,MODE,BASE_URL}` in read-only positions without mutation, deletion, or chained property access) remain allowed so bundlers can tree-shake dev-only branches.
- Tests, test-support/fixture/mock folders, `scripts/`, `tool/`/`tools/`, build configs (`next.config.*`, `vite.config.*`, `wrangler.*`, etc.), generated/vendored files, comments, string literals (for env-read scanning), and `.hooks/`/`.agents/`/`.claude/` are exempt.
- Declare `shipping.config_owners` in `hard-eng.gates.json` using exact paths or single-segment filename-anchored globs (such as `apps/*/src/config.ts` or `functions/*/lib/config.dart`, where `*` never crosses `/`). Double-star `**` globs, filename wildcards (`src/*.ts`), unmatched globs, and globs covering every production source file in a multi-file package are refused. Explicit `shipping.config_owners` allows intentional multi-file splits (such as `config/client.ts` + `config/server.ts`); without `shipping.config_owners`, at most one canonical config file per package is exempt from env-read and hard-coded value checks.

## Commands

- Full checks enforce the whole repository automatically.
- `check --quick` runs the full gate when `hard-eng.gates.json`, `trello.json`, an `environments/` entry, a package manifest, `.gitignore`, `.gitattributes`, or a `.env*` file changed, and otherwise checks added lines of changed production source files.
- `python3 .hooks/hard-eng.py env-config` prints every current finding or `HE-ENV-CONFIG: clean.`.
