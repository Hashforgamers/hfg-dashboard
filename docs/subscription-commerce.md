# Subscription packages, purchases and kiosk licences

## Cafe flow

Open Account settings → Subscription Details → **Current plan · Upgrade · Add PCs · Invoices**, or `/subscription`.

1. View the purchased plan, renewal/end date and linked-PC usage.
2. Select a package and billing period; optionally select extra PCs when that package allows them.
3. Review the server-generated **Invoice preview — unpaid**. It shows the exact total and subscription period. This preview is not proof of payment and expires after 15 minutes.
4. Pay with Razorpay (or activate a zero-price plan). The backend verifies captured payment details and grants the saved entitlements and PC capacity.
5. Open the immutable payment invoice from Payments & invoices; use the browser's Print / Save as PDF action.
6. If checkout was interrupted, use Resume payment or Check payment. These reuse the same purchase/order; they do not create another order.

Paid plans renew automatically with **autopay** (Razorpay Subscriptions: UPI AutoPay, card or net-banking eMandate); see *Automatic renewals* below. Paying once is still available and does not renew. One-time renewals extend the remaining period rather than throwing away unused days. Mid-period upgrades/additional PCs retain the end date and charge the positive price difference multiplied by remaining time / the original billing-cycle duration, rounded once to paise. Prepaid renewal time is included in the remaining time. Same-cycle upgrades cannot remove purchased features or PC capacity. Downgrades and moves to a shorter billing period during an active period require Hash support; after expiry a new plan/cycle can be selected.

### Plans sold from 2027

| | Starter `hash_starter` | Growth `hash_growth` | Pro `hash_pro` |
|---|---|---|---|
| Monthly / 3 months / yearly (INR) | 1,499 / 3,999 / 11,999 | 2,999 / 7,499 / 23,999 | 5,999 / 13,999 / 41,999 |
| Stations included | 5 | 15 | 40 |
| Extra station per month | 149 | 119 | 99 |

* `sql/20261222_plans_2027.sql` creates them and makes them live; run it after this service is deployed. `sql/20261222_plans_2027_rollback.sql` undoes it.
* A **station** is a linked PC or a paired console TV (`shared_stations`). Older plans count PCs only and keep TVs free.
* `insights` (owner analytics) and `marketing` (Instagram, Meta ads) are sold separately. Plans from before 2027 have no `plan_version` and still include both.
* Older plans are flagged `legacy`: hidden from the public list, but a cafe on one can keep renewing it at its price, up to 30 days after it ends.
* A cafe can move the same plan to a longer billing period; the longer period starts when the paid one ends.
* Moving from an older plan to a new one may drop features. The preview lists them in `dropped_features`.

Base plan prices support monthly, quarterly and yearly amounts. Extra-PC prices are monthly per PC and are multiplied by the number of months in the selected cycle. The configured totals are used directly; this implementation does not infer GST or fabricate a tax breakdown.

## Automatic renewals (autopay)

The review step offers **Set up autopay** (recommended) or **Pay once**.

| Situation | What Razorpay charges at authorisation | Recurring debits start |
|---|---|---|
| No active plan (`new`) | The first cycle's price | One cycle after authorisation |
| Same plan active, autopay off (`renew`) | Nothing (banks may verify with a refunded token amount) | When the paid period ends |
| Upgrade / add PCs (`upgrade`) | The prorated difference, as an upfront add-on | At the current renewal date, at the new price |

* Plans are created in Razorpay automatically per package + cycle + amount and cached in `subscription_gateway_plans`; no manual plan setup is needed. Quarterly = monthly period with interval 3. Mandates run for 5 years (60 / 20 / 5 debits) unless cancelled.
* Every captured debit extends the subscription to Razorpay's `billing_end` (`commercial_terms.paid_through`) and creates its own invoice row (`action = autopay_renewal`). Debits are idempotent by Razorpay payment id.
* While a mandate is live, `current_period_end` is `paid_through + SUBSCRIPTION_AUTOPAY_GRACE_HOURS` (default 72) so the dashboard is not locked while Razorpay charges or retries. A failed debit marks the subscription `past_due` and the dashboard shows a warning. `halted`, `cancelled` or `completed` removes the grace, so access ends at `paid_through`.
* Turning autopay off cancels the Razorpay subscription immediately (no further debits); access continues until `paid_through`.
* When a new mandate is authorised (e.g. upgrade), any older mandate is cancelled at Razorpay so the old price is never debited again. One-time renewals/upgrades are refused while autopay is on.
* Unfinished checkouts (unpaid order or unauthorised mandate) can be cancelled; the server first checks Razorpay for a captured payment and activates instead if one exists.

Autopay APIs (same auth as above, suffix after `/api/vendors/{vendor_id}/subscription`):

| Method | Path | Purpose |
|---|---|---|
| POST | `/purchases/{quote_id}/autopay` | Accept a preview with a Razorpay subscription; returns `razorpay_subscription_id`, `key_id`, `prefill` for Checkout |
| POST | `/purchases/{quote_id}/cancel` | Abandon an unfinished checkout |
| POST | `/purchases/{quote_id}/reconcile` | Also syncs autopay purchases from Razorpay |
| GET | `/autopay` | Current mandate: status, next debit, method, amount |
| POST | `/autopay/sync` | Pull the latest state from Razorpay |
| POST | `/autopay/cancel` | Turn off autopay |

`GET /` now also returns `paid_through` and `autopay`. Existing fields are unchanged.

## Hash-team controls

In the super-admin website (`vendor-Onboard`), Subscription Models defines:

- Package code/name, active status and included PC/kiosk capacity.
- Monthly/quarterly/yearly prices and monthly extra-PC price (zero disables add-ons).
- Feature descriptions for display and separate switches for actual dashboard access.

Feature switches cover kiosk starts/link capacity, console pricing, cafe-wallet top-ups/new self-service charges, pass management, extras management, reports/statistics, tournaments and staff management. Billing, read-only customer wallet history, existing paid-booking actions, refunds and unlink/stop operations remain accessible through their existing authorization rules. Staff permissions still apply independently; buying a feature does not give every staff member permission to use it.

Purchases retain their limits, prices and feature snapshots after catalog edits. The migration also snapshots existing subscriptions. The super-admin subscription list reads purchased limits, including extra PCs. Catalog changes apply to future quotes; already-created quotes remain valid for their acceptance window.

The admin browser now requires HTTP Basic sign-in over the deployed HTTPS site. Credentials are checked server-side, including inside the proxy. The upstream admin API key stays on the server. This adds access protection to the previously unauthenticated proxy; all environments must configure browser credentials before release.

## Deployment order

1. Back up the database and apply `sql/20261001_subscription_commerce.sql` to the shared PostgreSQL database. It adds `subscriptions.commercial_terms`, snapshots old subscriptions, and creates `subscription_checkouts`. Rerunning preserves existing snapshots.
2. Deploy `hfg-dashboard-service`. Keep `SUBSCRIPTION_DEV_MODE=false` for catalog pricing in production. Configure the server's existing Razorpay key ID/secret and a new `SUBSCRIPTION_WEBHOOK_SECRET`.
3. In Razorpay, enable **Subscriptions** and configure an HTTPS webhook to `<dashboard-service>/api/subscription-payments/webhook`, using the same webhook secret, for `payment.captured`, `order.paid` and all `subscription.*` events (`authenticated`, `activated`, `charged`, `pending`, `halted`, `cancelled`, `completed`, `paused`, `resumed`, `updated`). Apply `sql/20261202_subscription_autopay.sql` before deploying. This is required for activation when the browser closes. Test callback signing and provider capture in the target environment.
4. Deploy `hfg-onboard` and `vendor-Onboard`. Configure the same existing `SUPER_ADMIN_API_KEY` in dashboard-service and onboard, with the upstream proxy key in the admin website. Set server-only `SUPER_ADMIN_DASHBOARD_USERNAME` and a unique `SUPER_ADMIN_DASHBOARD_PASSWORD` of at least 16 characters in the admin website. Unconfigured authentication denies access.
5. Deploy `hash-dashboard` together with the new checkout endpoints. Legacy `/create-order` now returns 409 directing clients to the preview flow; old already-issued orders retain the legacy verify endpoint.
6. Sign in as Hash admin, define and save a plan, then test preview → payment → invoice → PC linking with a test cafe and Razorpay test keys before switching live configuration.

No live payment, production migration, webhook registration or deployment was performed by the coding task.

## APIs

All cafe subscription routes require a cafe JWT with `subscription.manage`; status checks accept `dashboard.view`. Cross-cafe access is rejected. Super-admin grants/catalog writes require the server admin credential.

| Method | Path suffix after `/api/vendors/{vendor_id}/subscription` | Purpose |
|---|---|---|
| GET | `/` | Current purchased terms, dates and PC usage |
| GET | `/status` | Active state and feature entitlements |
| POST | `/preview` | `{package_code, billing_cycle, extra_pcs}` → immutable 15-minute quote |
| POST | `/purchases/{quote_id}/pay` | Accept preview; create/reuse provider order or activate free plan |
| POST | `/purchases/{quote_id}/reconcile` | Fetch captured provider payment and atomically activate |
| GET | `/purchases` | Latest 100 pending/paid purchases and invoice references |
| GET | `/purchases/{quote_id}/invoice` | Printable HTML preview before payment, invoice after payment |

Money in these new quote APIs is integer paise (`amount_paise`). Catalog prices remain INR. The quote snapshots plan terms, customer, amount, period and base subscription state. Provider payment IDs/order IDs are unique. Vendor row locks serialize checkout activation and PC linking.

If an administrator independently changes a subscription while payment is in progress, or payment arrives after the purchased period ended, the captured payment is recorded as `paid_unapplied`. The cafe sees a payment receipt and a support message; access is not silently granted against the wrong subscription, and the customer is told not to pay again. Hash must review and resolve/refund such exceptions using the payment reference. Do not reset the row to unpaid or reuse a payment ID.

## Kiosk installer

Manage Consoles includes **Download HashDashPC v1.0.0 (.exe)** and the release folder:

- File: `https://drive.google.com/file/d/107quBG127Sg7lscQEusp_1vFqbvl1-CR/view`
- Folder: `https://drive.google.com/drive/folders/171RmdWLzuBhl0qE5xAhFvmtgyppmN0Cv`

The verified file is `HashDashPC_Setup_v1.0.0.exe` (34,804,132 bytes). The executable was not run or repackaged. Install it on a Windows PC, then use the existing link flow. A new release requires updating the direct link; the folder link remains available.

## Verification

`tests/test_subscription_commerce.py` and `tests/test_subscription_checkout.py` cover real Flask routes/models with mocked payment-provider responses. Set `SUBSCRIPTION_TEST_DATABASE_URL` to an isolated PostgreSQL database to include concurrent webhook/link and migration-rerun checks. Each test creates and removes its own schema. Never point test fixtures at production.

Frontend tests cover preview-before-payment, using the server order amount, invoice access and pending-payment recovery. Admin-auth tests cover missing credentials, malformed headers, invalid credentials and valid server-side sign-in. Production provider/webhook and physical Windows installation still require deployment smoke tests.

## Next charge date (super admin)

`hfg-onboard` forwards to these with the shared `SUPER_ADMIN_API_KEY`:

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/admin/subscriptions/cafes/{vendor_id}/schedule` | Next charge date, amount, autopay state and any change waiting for approval |
| POST | `/api/admin/subscriptions/cafes/{vendor_id}/schedule` | `{date: "YYYY-MM-DD"}` moves it. `result` is `changed` or `needs_approval` |
| POST | `/api/admin/subscriptions/cafes/{vendor_id}/schedule/withdraw` | Drop a change the cafe has not approved |

* Autopay off: the paid period ends on the new date, immediately.
* Autopay on: Razorpay does not allow editing UPI or eMandate subscriptions, and only offers on domestic cards, so a replacement subscription starting on the new date (10 AM IST) is created and `pending.link` is its approval page. The old autopay stays on until the cafe approves, then it is cancelled. The link expires an hour before whichever debit is first, and is dropped if the old autopay debits, so the cafe is never charged twice.

## Plans that are no longer sold

`GET /status` returns `plan_notice` when the cafe's plan is `legacy` (`can_keep: true`) or inactive (`can_keep: false`) and another plan is on sale. `hash-dashboard` asks the cafe whether to continue. `POST /plan-choice {"choice": "keep"}` records that it stays; the answer is stored in `commercial_terms.plan_choice`. Nothing is cut off or changed by the notice itself: autopay continues until the cafe moves or turns it off.

## Sales discounts

Run `sql/20261224_subscription_discounts.sql` first. Until then checkout works as before and giving a discount is refused.

| Method | Path | Use |
|---|---|---|
| POST | `/api/admin/subscriptions/cafes/{vendor_id}/discount` | `{kind: "percent", percent}` or `{kind: "fixed", price, package_code, billing_cycle}`, plus `payments` (null means until removed) and `reason`. Replaces an earlier discount |
| POST | `/api/admin/subscriptions/cafes/{vendor_id}/discount/approval` | Create the autopay approval link again |
| POST | `/api/admin/subscriptions/cafes/{vendor_id}/discount/remove` | Stop it for future purchases |

`GET …/schedule` includes `discount.current` and `discount.history`.

* `terms.recurring_paise` stays the catalog price. `terms.discounted_paise` is what is charged, and `terms.discount` names the discount. Reasons and staff names are never sent to the cafe.
* A percentage covers the plan and its extra PCs. A fixed price replaces only the plan price. A mid-period upgrade is reduced by the same share.
* Every full period paid uses one discounted payment. Upgrades use none.
* Autopay at a discount ends with the discount, because Razorpay cannot raise the price later without the cafe's approval. The cafe is then asked to turn it on again at the regular price. With one payment left and no autopay running, only paying once is offered.
* If autopay is already on, the old price is debited until the cafe approves a replacement autopay (same mechanism as a date change). Removing a discount does not change an autopay the cafe already approved.
