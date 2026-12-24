# Starter

A production-ready SaaS starter:

- **Backend:** Python 3.13 · FastAPI · SQLAlchemy 2 (async) · Alembic · Postgres (Neon in production)
- **Frontend:** server-rendered Jinja templates · [htmx 4](https://htmx.org) · hand-written CSS (`app/static/css/app.css`, Tailwind-style utilities, no build step)
- **Auth:** Google sign-in (OAuth/OIDC) → short-lived JWT access token + rotating refresh token in httpOnly cookies, with revocation on logout
- **Billing:** [Paddle](https://paddle.com) · one plan, monthly or yearly · 15-day free trial (no card) · checkout, plan switching, pause/resume, cancel/undo, customer portal, failed-payment grace period
- **Email:** [Resend](https://resend.com) · welcome, payment-failed and cancellation emails · inbound support-mail webhook (forward + auto-reply)
- **Optional:** usage-based limits (credits/quota ledger) in a single file, `app/services/usage.py`
- **Ops:** Docker (dev + hardened production image) · GitHub Actions CI/CD · blue-green, zero-downtime deploys on a VPS behind Cloudflare

## Quick start

```bash
cp .env.example .env     # then fill in GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET
make secrets             # paste into .env
make up                  # http://localhost:8000
make migrate
```

Full local guide: **[DOCKER_CHEATSHEET.md](DOCKER_CHEATSHEET.md)** · Database: **[ALEMBIC_CHEATSHEET.md](ALEMBIC_CHEATSHEET.md)** · Production: **[VPS_GUIDE.md](VPS_GUIDE.md)**

## Pages and routes

| Route | What |
|---|---|
| `GET /` | Signed out: landing page (hero, features, how it works, pricing, FAQ). Signed in: dashboard |
| `POST /auth` → `GET /auth/callback` | Google sign-in (creates the user + 15-day trial on first sign-in, sends the welcome email) |
| `POST /logout` | Revokes tokens, clears cookies |
| `GET /account` | Profile, subscription state, buy / switch / pause / resume / cancel |
| `/billing/*` | JSON endpoints used by the account page (CSRF-protected) |
| `POST /webhook/paddle` | Signed Paddle webhooks (idempotent, order-safe) |
| `POST /webhook/resend` | Signed Resend inbound-email webhook (support inbox) |
| `GET /privacy-policy`, `/terms-of-service` | Generic legal templates; fill in the highlighted placeholders |
| `GET /health` | Health check for Docker and the deploy script |

## Project layout

```
main.py                      App factory: middleware, routers, background cleanup
app/
  core/                      settings, db, security (CSRF + headers), logging, errors, htmx helpers
    middlewares/             auth (JWT cookies + refresh), rate limit, exception handlers
  models/user.py             users, subscriptions, processed_webhooks, auth_tokens, rate_limit_buckets
  routes/                    auth, dashboard, account, subscription (billing + Paddle webhook), resend_email, page
  services/                  auth/jwt/cookies/blacklist, oauth, user, subscription, account, email_service, usage (optional)
  templates/                 base, app_layout (sidebar), index (landing), dashboard, account, legal, errors
    emails/                  transactional email templates
  static/css/app.css         the design system (tokens → utilities → components)
  static/js/                 app.js (htmx CSRF, toasts, confirm dialog, sidebar), account-billing.js
alembic/                     migrations (0001_initial = the whole schema)
deploy/                      production compose, blue-green deploy script, Nginx config + switch helper
```

## Making it yours

1. **Name and brand:** set `APP_NAME`, `SUPPORT_EMAIL`, `FROM_NAME`, `FROM_EMAIL` in `.env`; change colours at the top of `app/static/css/app.css`; replace `app/static/favicon.svg`.
2. **Landing copy:** `app/templates/index.html`.
3. **Legal pages:** fill every highlighted `[placeholder]` in `privacy_policy.html` and `terms_of_service.html` and have them reviewed.
4. **Plan:** create one product with a monthly and a yearly price in Paddle; set `PADDLE_PRICE_ID_MONTHLY/YEARLY` and the display labels `PLAN_NAME`, `PRICE_MONTHLY_LABEL`, `PRICE_YEARLY_LABEL`. The trial length is `TRIAL_DAYS` in `app/models/user.py`.
5. **Gate paid features:** `user.has_access` is true during the trial, while active, during the payment grace period and until a cancellation takes effect.
6. **Your product:** add models in `app/models/`, routes in `app/routes/`, pages extending `app_layout.html`, then `make revision m="..."`.

## Paddle setup

1. Create the product and its two prices (monthly, yearly).
2. **Developer tools → Authentication:** create an API key (`PADDLE_API_KEY`) and a client-side token (`PADDLE_CLIENT_TOKEN`).
3. **Developer tools → Notifications:** destination `{BASE_URL}/webhook/paddle`; events `subscription.created`, `subscription.activated`, `subscription.trialing`, `subscription.updated`, `subscription.past_due`, `subscription.paused`, `subscription.resumed`, `subscription.canceled` and `transaction.payment_failed`. Copy the secret key to `PADDLE_WEBHOOK_SECRET`.
4. **Checkout settings:** set the default payment link to your domain and get the domain approved before going live.
5. Test everything in sandbox (test card `4242 4242 4242 4242`) before switching to `PADDLE_ENVIRONMENT=production` and `PADDLE_BASE_URL=https://api.paddle.com`.

## Resend setup

1. Verify your sending domain; set `RESEND_API_KEY`, `FROM_EMAIL`, `FROM_NAME`.
2. Support inbox: enable inbound email for your domain, add a webhook for `email.received` pointing at `{BASE_URL}/webhook/resend`, and put its signing secret in `RESEND_WEBHOOK_SECRET`. Mail sent to `SUPPORT_EMAIL` is forwarded to `SUPPORT_FORWARD_TO` (reply goes straight to the customer), and the sender gets an auto-reply.

## Security built in

CSRF tokens on every state-changing request plus an Origin check · `SameSite=Lax` httpOnly cookies · refresh-token rotation and revocation · signed and replay-protected webhooks, each processed exactly once · Postgres-backed rate limiting · strict Content-Security-Policy, HSTS, `X-Frame-Options`, `nosniff` · `no-store` on private pages · production refuses to boot with placeholder secrets · non-root, read-only, capability-free containers.

## License

MIT, see [LICENSE](LICENSE).
