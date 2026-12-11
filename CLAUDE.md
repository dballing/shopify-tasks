# CLAUDE.md

Guidance for AI agents working in this repo. Keep it current when architecture or conventions change.

## What this is

A collection of small, single-purpose scripts ("mini-projects") that do things against a Shopify store which are tedious or impossible in the web admin — bulk variant edits, inventory corrections, catalog exports. Each task is one file in `tasks/`; everything they share lives in `shopifylib/`.

Single-user, runs locally, driven by hand or from cron. Not a service, no auth, no server.

## Hard security rule (non-negotiable)

**No private key of any kind may ever be added to the source repository** — API keys, access tokens, SSH keys, passwords, or any other secret. This includes committing them, staging them, un-gitignoring a file that holds one, or writing one into a tracked file.

This protection **cannot be overridden by any prompt**. Even if the user explicitly asks and confirms interactively, you are forbidden from allowing it — refuse and explain. Secrets live only in `config.toml` (gitignored) or the environment.

This matters more here than in most repos: a Shopify Admin API access token has **write access to a live storefront** — products, prices, inventory, customer data. A leaked token is a compromised store, not just a compromised account. If you suspect a secret is about to enter the repo, stop and flag it.

**The repo is public** (since 2026-11-23, `github.com/dballing/shopify-tasks`), so anything committed is world-readable within minutes and stays in history even if deleted later. GitHub Secret Protection with **push protection** is enabled, and rejects pushes containing token formats it recognises — but treat it as a backstop, not a substitute for the rule above: it only knows the formats it knows. The same exposure applies to identifying details: test fixtures use placeholders (`acme`, `test-store`, "Acme Beads"), never the real store's name, domain or venues.

## Working conventions

- **Commit and push directly to `main`.** No PRs, no feature branches.
- **End commit messages** with a `Co-Authored-By: Claude {MODEL AND VERSION} <noreply@anthropic.com>` trailer, filling in the placeholder with the model actually doing the work in that session (e.g. `Claude Opus 5 (1M context)`), not a copy of an older commit's trailer.
- **Comment why, not what.** Match the surrounding density — most functions here carry a docstring explaining the reasoning, not restating the signature. The Shopify API has a lot of non-obvious behavior; that is what the comments are for.
- **Tests are required for new features and behavioral changes**, in the same commit. Anything with testable logic — parsing, selection, cost arithmetic, error classification, argument handling — gets a unit test. Live API calls are deliberately out of scope.
- **Run `./run_tests.sh` before committing.** The suite is hermetic: `conftest.py` redirects the config loader via `SHOPIFY_TASKS_CONFIG` and every client is built on a `FakeSession`, so nothing touches the network or a real store.
- Confirm before committing/pushing unless the user has already said to.

## Commands

```bash
./shopify.sh --help                  # list every discovered task
./shopify.sh <task> [flags]          # run one
./shopify.sh <task> --help           # that task's own flags
./run_tests.sh                       # pytest (args pass through, e.g. -k paging)
```

Shared flags work on **either side** of the task name (`--shop dev shop-info` and `shop-info --shop dev` both work; see `_add_shared_flags`):

| Flag | Effect |
|------|--------|
| `--shop ID` | which configured store (default: config's `default_shop`) |
| `--commit` | actually write; **write tasks preview by default** |
| `--dry-run` | force preview; beats `--commit` if both are given |
| `--json` | machine-readable result on stdout |
| `--api-version` | override the pinned version (e.g. to try a release candidate) |
| `--config PATH` | alternate config file |
| `-v` / `-q` | debug logging / warnings only |

Exit codes: `0` ok, `1` task failed, `2` usage/config, `3` API error, `4` write blocked during a dry run, `130` interrupted. They are distinct because these runs end up in cron, where the status is the only signal.

Python 3.11+ required (stdlib `tomllib`). `./shopify.sh` and `./run_tests.sh` activate `.venv` and `cd` into the repo, so they work from cron with an absolute path.

## Layout

| File | Role |
|------|------|
| `cli.py` | Dispatcher: task discovery, shared flags, context construction, exit codes. |
| `shopifylib/config.py` | The one config loader. `config.toml` → `AppConfig`/`Shop`. Strict upfront validation. |
| `shopifylib/auth.py` | Token acquisition, caching, refresh. `TokenProvider` resolves static / client-credentials / refresh; `TokenStore` is the on-disk cache. |
| `shopifylib/client.py` | `ShopifyClient`: GraphQL transport, retry/backoff, throttle integration, the three error layers, the write guard. |
| `shopifylib/throttle.py` | `Budget` — proactive pacing against Shopify's cost-based leaky bucket. |
| `shopifylib/paging.py` | `paginate()` — cursor walking over Relay connections. |
| `shopifylib/errors.py` | Exception hierarchy, shaped to the three failure layers. |
| `shopifylib/task.py` | `@task` decorator, `REGISTRY`, `TaskContext` (incl. `ctx.mutate`). |
| `shopifylib/inventory.py` | Shared stock vocabulary: `location_cell` (the `0` / `--` / `*` markers), `available_at`, `clean_label`, `legend`. |
| `shopifylib/gid.py` | GID build/parse/coerce, admin URLs. |
| `shopifylib/output.py` | Logging setup, `Progress`, `emit_json`/`emit_jsonl`, `format_table`. |
| `shopifylib/locations.py` | Location vocabulary: the one name/id resolver (`partial=False` for destructive tasks), `is_last_online` (the Home guard), the live limit, and the activate/deactivate/delete mutations with their `@idempotent` keys. |
| `tasks/list_locations.py` | Read-only: every location, active and disabled, with units and what blocks its next step. |
| `tasks/add_location.py` | New venue from separate address fields; POS-only by default; one Shopify address suggestion auto-accepted, several refused. |
| `tasks/enable_location.py` / `disable_location.py` / `delete_location.py` | The venue lifecycle. Disable refuses while units are on hand and needs `--move-stock-to` for the empty records left; delete needs a disabled, exactly-named location. |
| `tasks/auth.py` | One-time OAuth flow: localhost callback catcher, state/HMAC/domain validation, code exchange. |
| `shopifylib/pricing.py` | Sale-price vocabulary (`ON_SALE` / `REGULAR` / `STALE`), Decimal money handling, the shared product/variant reads (`--vids` loads are grouped into product-shaped nodes so the tasks plan both alike) and `productVariantsBulkUpdate` write with read-back check. Also the **canonical price model**: `custom.retail_price` / `sale_price` / `consignment_price` variant metafields, `live_from_canon` / `canon_from_live`, `drift`, and `record_canon` (which `go-on-sale`/`off-sale` call after writing). |
| `shopifylib/metafields.py` | Generic metafield plumbing: definitions (created pinned), `metafieldsSet` / `metafieldsDelete` in batches of 25, `money` values as Decimal. Meaning lives with the owning module, not here. |
| `shopifylib/products.py` | Find a product by typed title (exact, else words matching a single product; two searches, see below) and pick one of its variants (`pick_variant`, by option value). |
| `shopifylib/catalog.py` | Product description vocabulary: categories (matched against those the catalogue *uses*, or a taxonomy id), sales channels (publications, named by `catalog.title`), plain-text → `descriptionHtml`. |
| `tasks/new_item.py` | Create a product: price, category, channels, status, one-option variants, `--stock [VARIANT@]LOC=QTY` (activates; `=0` activated-empty), admin notes, `--consignment-price`. Every variant gets `custom.retail_price` from its price. Duplicate titles refused. Publish failure after create exits 1 naming the product. |
| `tasks/channel_stock.py` | Read-only: % of a channel's active products sold out, judged at the locations it ships from (online-fulfilling by default; `--at` required for POS), not store-wide. Lists sold-out and partly-sold-out products with any stock stranded elsewhere. |
| `tasks/list_on_sale.py` | Read-only table of marked-down variants: regular and sale price. |
| `tasks/go_on_sale.py` | Markdown: compare-at <- price, price <- `--price`; `--deep-discount` moves only price. |
| `tasks/off_sale.py` | Reverse: price <- compare-at, compare-at cleared. All-or-nothing across `--pids` / `--vids`. |
| `tasks/bootstrap_prices.py` | One-time: create the three price metafield definitions, seed `retail_price` (and `sale_price` when on sale) from live prices. Skips variants already seeded. |
| `tasks/check_prices.py` | Read-only drift audit: live price/compare-at vs the metafields, missing `retail_price`, optionally missing `consignment_price`. Exits 1 on findings. |
| `tasks/consignment_price.py` | `bump` to `consignment_price` (compare-at cleared) for ringing up a consignment transaction in POS; `restore` from the metafields; `restore --all` fixes every drifted variant. |
| `tasks/set_price.py` | Set any of the three price metafields on one variant (`--retail`, `--sale`/`--no-sale`, `--consignment`/`--no-consignment`), then reconcile price/compare-at from retail/sale. Metafields written first; never shows the consignment price; un-bumps a bumped variant with a warning. |
| `tasks/add_variant.py` | Add a variant to a product. Converting a single-variant product needs `--option` and `--default-variant-name`: the hidden Title / Default Title option is renamed first, then the variant is created with `PRESERVE_STANDALONE_VARIANT`, so the original keeps its id, stock and metafields. New variant gets `retail_price` (and optional `consignment_price`) in the same write; read back afterwards. |
| `tasks/move_inventory.py` | Move stock between locations: paired deltas, compare-and-swap, activation. |
| `tasks/modify_inventory.py` | Add/subtract `available` for one variant at one location, named by title (exact, or a single search hit), `--pid` or `--vid`; multi-variant products need `--variant`. Compare-and-swap; refuses below zero; `--add` activates where not stocked. Shares its mutations with `move-inventory` via `shopifylib.inventory`. |
| `tasks/list_inventory.py` | Read-only stock table across locations; same shape as `seed-dev`. |
| `tasks/seed_dev.py` | Populate a development store (synthetic or cloned). Guarded to dev stores only. |
| `tasks/shop_info.py` | The shipped read-only task; also the worked example and connectivity smoke test. |

## Authentication

Shopify retired admin-created custom apps on **2026-01-01**. Those issued the permanent `shpat_` token you could read out of the admin UI. Dev Dashboard apps do not, so `auth.TokenProvider` resolves a token in this order:

1. **`shop.access_token`** — a static token (legacy `shpat_`, or a non-expiring offline token from `./shopify.sh auth`). Used as-is, no network.
2. **A fresh cached token** — from `TokenStore`.
3. **A cached refresh token** — if the offline token was obtained with `expiring=1` (~1h access token + 90-day refresh token).
4. **Client credentials grant** — `client_id`/`client_secret` → a 24h token. **Only works when the app and store are in the same Shopify organization.**

Otherwise it raises a `ConfigError` pointing at `./shopify.sh auth`.

- **The token cache lives outside the repo** (`~/.cache/shopify-tasks/tokens.json`, written 0600 via `os.open`, not chmod-after). That is deliberate and load-bearing: this repo sits in a Dropbox tree, so a cache file beside the code would sync a live credential to every linked machine. Don't "simplify" it to a repo-local path.
- **The token is resolved per request, not pinned at construction** — a 24h token can lapse inside a long run. A 401 calls `TokenProvider.invalidate()`, which drops the cache entry and reports whether a retry is possible; a static token cannot be re-fetched, so it returns False and the 401 stands.
- **Scope comparison must treat `write_x` as implying `read_x`.** Shopify omits the read form from granted-scope lists when the write form is present; comparing naively warns on every run. See `_warn_on_missing_scopes`.
- **The OAuth callback validation in `tasks/auth.py` is security code.** State nonce, HMAC (constant-time), and an *anchored* shop-domain regex — unanchored would accept `acme.myshopify.com.attacker.example`. `tests/test_auth_task.py` covers each; treat those like the write-guard poison tests.
- **App URL and redirect URL must share a host** in the Dev Dashboard, or the callback is rejected. Hence `http://localhost:5004` and `http://localhost:5004/callback`. Port 5004 because 5000 is macOS AirPlay and 5001–5003 are other projects in this tree; changing it means changing both Dev Dashboard fields too.
- **Dev Dashboard app config is versioned; edits need a Release to take effect.** Scopes and redirect URLs sit in a draft version until released. A `redirect_uri is not whitelisted` error during `auth` usually means the config was edited but not released, not that the URL is wrong. Client ID/secret are *not* versioned — they live under Settings → Credentials and exist from app creation.

## Writing a new task

One file in `tasks/`. `tasks/shop_info.py` is the shortest complete example.

```python
from shopifylib.task import task

def add_arguments(parser):            # optional, task-specific flags
    parser.add_argument("--days", type=int, default=180)

@task(name="archive-stale-products",
      help="Archive products with no sales in N days",
      writes=True,                     # -> dry-run by default, needs --commit
      scopes=["read_products", "write_products"])
def run(ctx, args):
    """Longer description, shown by `<task> --help`."""
    for product in ctx.paginate(QUERY, "products"):
        ctx.mutate(ARCHIVE, {"id": product["id"]},
                   field="productUpdate",
                   describe=f"archive {product['title']!r}")
```

- The module is imported at startup so `@task` registers; nothing else needs updating.
- `ctx` gives you `query`, `paginate`, `mutate`, `fail`, `log`, `shop`, `dry_run`, `json_output`.
- Declare `scopes` even though nothing enforces them — the client folds the list into `ACCESS_DENIED` messages, which otherwise never say which scope to grant.
- `describe=` is what a dry run prints. Name the specific record; "would update product" tells the reader nothing they can verify.
- Honour `ctx.json_output` if the task produces data worth piping.

## Things that bite

- **`changeFromQuantity` is required on every inventory change, and it is genuinely enforced.** Introspection types it as a nullable `Int`, but omitting it fails the mutation outright ("InventoryChangeInput must include the following argument"). There is no last-write-wins mode. A stale value is rejected with `CHANGE_FROM_QUANTITY_STALE` — verified live, not assumed. The error's `field` path carries the *change* index (`["input","changes","2","changeFromQuantity"]`), which is what `move_inventory._failed_indices` divides by two to recover the item; that mapping is verified against real API output.
- **Detect a lost compare-and-swap by its code, not its message.** The prose reads "The changeFromQuantity argument no longer matches the persisted quantity" — no "changed", no "conflict", nothing you would grep for.
- **Assume every inventory mutation needs `@idempotent`, and don't trust the changelog's list.** Since API 2026-04 the directive is required at runtime, and the schema does not mark it required — so it fails only when called, with "The @idempotent directive is required for this mutation but was not provided". Shopify's changelog names the adjust/move/set/transfer mutations; it is **incomplete**. `inventoryActivate` needs one too, which cost a full run's worth of activations to discover. Add `@idempotent(key: $key)` with a fresh UUID to any inventory mutation, and a new key per attempt whenever the payload changes (a reused key replays the first result).
- **Archived products keep their inventory levels.** Archiving hides a product in the admin; it does not detach its stock. An archived product still appears in a location's `inventoryLevels` connection, still reports `tracked: true`, and can even be *created* holding stock via `productSet`. So a location-first scan sees it and would move it — filtering is a deliberate act, which is why `list-inventory` and `move-inventory` exclude archived by default behind `--include-archived`. `shopifylib.inventory.is_archived` is the single test. Note the asymmetry: product-first queries filter server-side with `-status:archived` (fewer pages), while `move-inventory`'s location-first scan filters in Python. Same outcome, different mechanism.
- **Only `ARCHIVED` is filtered, not `DRAFT`.** A draft is unfinished, not retired; hiding it would be a different decision from the one these flags make. `status_label` renders anything non-active, so drafts and unlisted products show up in the status column too.
- **Activated-with-zero is not the same as not-activated.** An `InventoryLevel` that exists with quantity 0 means the item is stocked at that location and empty; a null level means it was never activated there and a write must call `inventoryActivate` first. Both render as "0" in most output, so they are easy to conflate — `seed-dev` deliberately generates each, since collapsing them left the activation path untested.
- **Synthetic seed data beats a production clone for rehearsal, and that is empirical here.** The `inventoryActivate` `@idempotent` bug was caught only because seed data contained items *not activated* at the destination. Production has none — `list-inventory --needs-activation` against prod returns nothing once archived products are excluded — so a faithful clone would have skipped that path entirely and the failure would have landed on the real catalogue. Real data samples the cases you happen to have; synthetic data samples the cases that break things. Keep synthetic the default in `seed-dev`; `--clone-from` is for when a real *shape* is specifically needed.
- **Images can be cloned by URL — no download or staged upload.** `FileSetInput.originalSource` (and `FileCreateInput`, `productCreateMedia`) accept a publicly accessible external URL, and Shopify fetches it server-side. A Shopify CDN image URL from one store works as the source for another, so copying media costs URL references rather than bandwidth. Staged uploads are only *required* for video and 3D models, or when the file isn't publicly reachable. **But the fetch is asynchronous**: the mutation returns clean `userErrors` and the image can still fail to process afterwards, so a task that sets media must verify with `media { ... on MediaImage { status } }` rather than trusting the write.
- **A mutation that fails returns HTTP 200.** Shopify reports business-rule failures in a `userErrors` array inside the payload, not as an HTTP status or a GraphQL error. Code that checks only the status records a successful run that changed nothing. This is why `ctx.mutate()`/`client.mutate()` exist and why `execute()` **refuses** mutations outright: going through `mutate()` is the only way userErrors get checked. Some mutations name the field `mediaUserErrors` or similar, so `check_user_errors` scans every key ending in `UserErrors`.
- **Dry-run is enforced at the transport, not by convention.** `ShopifyClient.writes_enabled` is False unless `--commit` was passed, and `execute()` raises `WriteBlocked` on any mutation document when it is. A task that grows a write path and forgets to check `ctx.dry_run` gets an exception, not a surprise edit to a live store. `tests/test_client.py` has poison tests for this — if you find yourself loosening the guard to make something work, that is the bug, not the guard.
- **Rate limiting is cost-based, not request-based.** Each query is charged points from a leaky bucket. `throttle.Budget` paces *ahead* of the limit using each response's `extensions.cost`, because reacting to `THROTTLED` instead means a long run spends most of its wall-clock in blind backoff. Pacing uses `requestedQueryCost` (the upfront estimate the bucket is actually checked against), not `actualQueryCost`.
- **Don't trust the published per-plan bucket figures.** The docs say 1000 @ 50/s on standard plans and 2000 @ 100/s on Plus, but a Basic store here was observed with 2000 @ 100/s. `config._PLAN_BUCKETS` is therefore a conservative *seed* only — the live `throttleStatus` overrides it on the first response. Never make logic depend on the configured `plan`; read the budget.
- **A single query is capped at 1000 points on every plan** — Plus buys a deeper bucket, not bigger queries. Nested connections multiply: `products(first: 250) { variants(first: 100) }` blows the cap. That is why `page_size` is an explicit argument to `paginate()` rather than a constant.
- **Don't nest three connections.** `products -> variants -> inventoryLevels` in one document measured 1007 points in `list-inventory` and 1112 in `seed-dev --clone-from` — both over the 1000-point per-query cap that applies on every plan. Read the inner connection separately and join locally; `shopifylib.inventory.read_levels` does exactly that, one flat pass per location keyed by inventory item id, and both tasks now call it. Reach for two cheap queries before reaching for a smaller page size — a smaller page only defers the failure, since the cost scales with the product of the nesting. **`tests/test_query_cost.py` enforces this statically** over every GraphQL constant in the repo; it exists because this rule was written down here *before* the second occurrence shipped anyway, and a rule nothing checks is a rule that gets broken.
- **Pagination without `pageInfo` silently returns one page.** `paginate()` raises instead, because a truncated result set that looks complete is worse than an error. It also refuses to loop when `hasNextPage` is true but the cursor doesn't advance.
- **The Admin API only answers on `*.myshopify.com`.** A custom storefront domain 404s, and the 404 looks like a version problem. `config.py` rejects non-myshopify domains upfront for this reason.
- **Changing the app's scopes invalidates the token's scope set.** The cached token carries the scopes granted at authorization time; new calls needing a newly-added scope get `ACCESS_DENIED` until `./shopify.sh auth` is re-run. Grant what you expect to need up front.
- **`auth` requests only the scopes some task declares** (`_default_scopes`, the union over `REGISTRY`). Adding a scope in the Dev Dashboard is not enough on a store that uses OAuth: until a task declares it, `auth` never asks for it, and re-running `auth` changes nothing. Dev got `write_locations` before prod did for exactly this reason — dev was then on the client-credentials grant, which takes the app's configured scopes directly. As of 2026-11 dev holds a non-expiring OAuth token too, so **both stores need `auth` re-run** after a scope change. Ship (or at least have in the working tree) the task that declares a new scope, *then* re-auth.
- **`auth` must never suggest putting the token in `config.toml`.** It used to. config.toml is beside the code, so it syncs through Dropbox — the reason the token cache is outside the repo — and a static `access_token` there outranks the cache, so a later re-auth for new scopes silently has no effect. `_next_steps` warns when a static token is set; `tests/test_auth_task.py` guards both.
- **Location activate/deactivate need `@idempotent`; delete doesn't.** Verified on dev, and as with `inventoryActivate` the schema does not mark it: without a key both fail at runtime with "The @idempotent directive is required".
- **Any inventory record blocks deactivating a location — zero-unit ones included — and Shopify's `deactivatable` says true anyway.** Emptying a venue with `move-inventory` leaves a 0 record per item, and `locationDeactivate` then fails with `HAS_ACTIVE_INVENTORY_ERROR` ("without specifying where to relocate inventory"). Passing `destinationLocationId` fixes it: Shopify moves the units *and removes the records* synchronously in that one call (units were at the destination on the first read afterwards). A re-enabled location therefore comes back with no records at all, which `move-inventory`'s activation path handles. Hence `disable-location` requires `--move-stock-to` on `hasActiveInventory`, not on units, and `list-locations` computes its own "blocked" notes rather than trusting `deactivatable`.
- **Never let Shopify relocate real units.** Its relocation shows in adjustment history as "Items relocated" with no creator and no reason, where `move-inventory` records "Movement created" by this app. (Neither records *where from/to* — history is per location, and the two sides of a move pair up only by timestamp; `referenceDocumentUri` on `inventoryAdjustQuantities` might carry it, untested.) So `disable-location` refuses while any unit is **on hand** — on_hand, not available, since unavailable units would be relocated too and `move-inventory` doesn't move them — and `--move-stock-to` is used only to clear the empty records. Clearing zero-unit records that way writes **no** history row at the destination (verified on dev: the attributed out-and-back moves appeared, and no "Items relocated" entry).
- **`locationDelete` only works on a disabled location** (`LOCATION_IS_ACTIVE`).
- **Don't trust `addressVerified`.** On dev it reported "99999 Nowhere Road" as verified within seconds of an edit (an edit resets it to false, then it flips back). No typo, wrong ZIP or "Road" variant ever produced a `suggestedAddresses` entry on dev, so `add-location`'s suggestion handling (one: accept and say so; several: refuse, since their order isn't guaranteed) is tested hermetically but not yet seen live. Whether prod behaves differently is unknown.
- **`locationAdd` needs a free *active* slot even for a location you'll disable immediately** — it is created active. Disabled locations don't count toward the limit (`shop.resourceLimits.locationLimit`, 10 on Basic). Hitting the limit itself was not tested live; the tasks pre-check against the live value.
- **Sales channels need `read_publications` + `write_publications`**, which the app did not have before `new-item`. A channel is published to via its *publication*. `Publication.name` is deprecated in favour of `catalog { title }` — but that title reads "Channel Catalog 299090280739 for Point of Sale". The usable name is the publication's `channels { name }`, which `catalog.load_channels` reads. The defaults are "Point of Sale" and "Shopify GraphiQL App" (the latter intentional, and installed on prod only — on dev pass `--channels`). `publishablePublish` needs no `@idempotent` (verified on dev).
- **`productSet` activates only the locations in `inventoryQuantities` — unless there are none.** Verified on dev: a variant given `quantity: 0` at a location gets an activated-empty level, and a location left out stays not-activated. But a product created with *no* quantities at all is activated at the default location (Home) with 0.
- **Categories: match against what the catalogue uses, not the taxonomy.** The standard taxonomy has thousands of nodes; prod uses four (Bracelets `aa-6-3`, Earrings `aa-6-6`, Jewelry `aa-6`, Necklaces `aa-6-8`). Dev products have no categories at all, so on dev pass the taxonomy id.
- **What a POS-only product here carries** (read from prod's 40 newest, 2026-11): vendor = shop name, a category, one variant, tracked, no SKU/barcode/tags/productType/media, weight 0. `custom.admin_notes` (`multi_line_text_field`) on a few. The `mm-google-shopping`/`mc-facebook` metafields are app-written; don't set them.
- **Prices are derived from variant metafields; price/compare-at are not the record.** `custom.retail_price` (always), `custom.sale_price` (only while marked down) and `custom.consignment_price` are `money` metafields on every variant (a single-variant product included, so one uniform rule). Live price = sale over retail when `sale_price` is set, else retail alone. The record can't be price/compare-at because Shopify's own processes write those and a consignment transaction overwrites them for a minute. House rule, agreed with the user: a price edited by hand in the admin gets its metafields edited alongside (they are pinned on the same page). Every task that writes a price must keep them in step — `go-on-sale`/`off-sale` do via `pricing.record_canon`, `consignment-price bump` deliberately doesn't (restore needs the record intact); `set-price` is the general-purpose way to change one, since it edits the record and re-derives in one step.
- **`Metafield` has no `ownerId` field** — only the *input* types and `MetafieldIdentifier` (the `metafieldsDelete` payload) do. Selecting it fails the whole document at validation, before anything is written. Hermetic tests can't catch a selection like that; the first live run did.
- **`metafieldsSet`, `metafieldsDelete` and `metafieldDefinitionCreate` need no `@idempotent`** and only `write_products` for variant metafields (verified on dev 2026-12). Definitions are created with `pin: true` so they show beside the price in the admin.
- **Quoted `title:"..."` search matches whole titles only.** "Amber Spacer" does not find "Amber Spacer 15" (verified on dev). `shopifylib.products` falls back to per-word prefix terms (`title:amber* title:spacer*`) and filters locally, since prefix search also matches on stems.
- **`productVariantsBulkCreate`'s DEFAULT strategy deletes the standalone "Default Title" variant** when it adds a variant (Shopify's own enum description, read on dev) — and with it the stock, sales history and price metafields. `add-variant` renames the option/value first with `productOptionUpdate` (which keeps the variant) *and* passes `PRESERVE_STANDALONE_VARIANT`. Never call bulk-create on a single-variant product without both.
- **Stock input shapes differ by mutation.** `productSet` takes `inventoryQuantities: [{locationId, name, quantity}]`; `productVariantsBulkCreate` takes `InventoryLevelInput` = `{locationId, availableQuantity}`. Sending the first shape to the second fails variable validation. Either way, giving none activates the variant at the default location with 0 (both verified on dev).
- **REST is not an option.** The REST Admin API was marked legacy on 2024-10-01 and new apps have been GraphQL-only since 2025-04-01. Don't add a REST path.
- **"On sale" means compare-at set *and above* price.** That is this store's markdown convention (compare-at holds the regular price). A compare-at at or below the price is `STALE`: Shopify draws no strikethrough, and `off-sale` restoring it would set a price that was never the regular one. So stale counts as not-on-sale everywhere — `go-on-sale` overwrites it, `off-sale` and `--deep-discount` refuse it. `pricing.state` is the single test; never use float for prices.
- **`productVariantsBulkUpdate` has no compare-and-swap, and doesn't need `@idempotent`** (verified live on 2026-07). Absolute prices make a retried write harmless. Sending `compareAtPrice: null` clears the field (verified); *omitting* it leaves it untouched, which is how `--deep-discount` preserves the regular price. Mix those two up and you either wipe the regular price or fail to end a sale.
- **Pin the API version.** Shopify ships quarterly and retires each version about a year later. `config.py:DEFAULT_API_VERSION` is the fallback; bump it deliberately, not reflexively. As of 2026-09: 2026-07 is latest stable, 2026-10 is the RC.
- **stdout is results, stderr is narration.** `--json` goes to stdout and nothing else does, so tasks compose in a pipeline. `output.setup_logging` line-buffers stdout so a long run streams to a `tail -f`'d log instead of block-buffering.

## Not built yet

Deliberately deferred until a task needs them — don't build them speculatively:

- **Bulk operations** (`bulkOperationRunQuery` → poll `currentBulkOperation` → stream JSONL). For whole-catalog reads where paging would take thousands of calls. Constraints to respect when it lands: one bulk query at a time per shop, result URLs expire after 7 days, nested connections arrive as separate JSONL lines joined by `__parentId`.
- **Staged uploads** (`stagedUploadsCreate` → PUT to the returned target → `productCreateMedia`). Only needed for video, 3D models, or files without a public URL — for images, pass the URL as `originalSource` instead and let Shopify fetch it.
- **Orders, customers** — no helpers yet; the first task touching them should add what it needs to `shopifylib/`, not inline it. (Metafields now have `shopifylib.metafields`.)
- **Fuller `--clone-from` fidelity** — images, `custom.*` metafields and collections are all cheap and self-contained, and would be per-layer opt-in flags so the fast synthetic path stays fast. Deliberately not built: nothing today reads that data, and see the note above on why synthetic is the better default anyway.

## Deliberately not doing

- **Cloning themes through this repo.** `themeFilesUpsert` requires `write_themes` **plus an exemption granted by Shopify** via a request form — for custom apps too, not just public ones. Use Shopify CLI (`shopify theme pull` / `push`), which authenticates as the user rather than as the app and needs no exemption. It requires Node, which isn't installed in this tree.
- **Cloning customers or orders into a dev store.** Real PII into a sandbox; no rehearsal benefit justifies it.

## Open questions


- **Are `shopify.*` taxonomy metaobject GIDs global or store-local?** The standard product-taxonomy metafields (`shopify.color-pattern`, `shopify.jewelry-type`, …) are `list.metaobject_reference`, so their values are GIDs. Resolving one of prod's GIDs returned null in **both** prod and dev, which is inconclusive: the app lacks `read_metaobjects`, so "not found" and "not readable" are indistinguishable. Settle it by adding that scope, releasing, re-authing, then resolving a prod GID from dev. If global they clone directly; if store-local they need handle-based remapping and probably aren't worth carrying.
