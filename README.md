# Cleaning Quote Platform

The first slice of a recurring-revenue product for cleaning businesses: capture a customer quote request, estimate a starting price, and prepare a proposal.

The controlled customer-acquisition process is documented in [SOFT_LAUNCH_PLAYBOOK.md](SOFT_LAUNCH_PLAYBOOK.md).

## Run locally

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000` for the default customer page. Each business has its own public quote page at `/b/<business_id>`, and the owner workspace is at `http://127.0.0.1:5000/dashboard` after login.

Copy `.env.example` to `.env` for local environment values. The `.env` file is ignored by Git and must never be committed.

## Test

```bash
python -m unittest discover -s tests -v
```

Quote requests are stored in SQLite at `instance/quotes.db` by default, so they survive application restarts. Set `DATABASE_PATH` to use a different database location.

## Managed PostgreSQL

For production, create a managed PostgreSQL database with Render, Neon, Supabase, or another provider. Copy its connection string into the web service environment as `DATABASE_URL`.

Example environment variables:

```text
DATABASE_URL=postgresql://user:password@host:5432/database
SECRET_KEY=<long-random-secret>
DEBUG=False
RATELIMIT_STORAGE_URI=memory://
RESEND_API_KEY=<transactional-email-api-key>
MAIL_FROM=Get Cleaning Quote <quotes@getcleaningquote.co>
GOOGLE_PLACES_API_KEY=<server-side-google-places-api-key>
```

When `DATABASE_URL` is present, the app uses PostgreSQL instead of SQLite and creates or updates the required schema on startup. Do not commit the connection string. Each cleaning business receives an isolated workspace and a public quote page at `/q/<business-slug>`. For multiple web instances, point `RATELIMIT_STORAGE_URI` at a shared rate-limit store supported by Flask-Limiter rather than its in-memory default.

Transactional email uses Resend's HTTPS API because free Render web services block outbound SMTP ports. Verify the sending domain with Resend, then configure `RESEND_API_KEY` and `MAIL_FROM` in Render. Quote submissions remain available if email is temporarily unavailable, but proposals are only marked `sent` after successful delivery.

The consumer directory at `/cleaners` uses Google Places API (New) Text Search. Enable Places API (New) in Google Cloud, create a server-side API key with API and application restrictions, and configure `GOOGLE_PLACES_API_KEY`. Directory searches retrieve current business information live and do not copy Google reviews into the application database.

The interface supports English and Spanish without duplicating routes. Consumer pages default to English unless the browser or saved cookie prefers Spanish. Providers choose and save a workspace language during registration or in Settings. Quote requests store the customer's language so transactional proposal emails can use the appropriate language.

### Render setup

1. Create a PostgreSQL instance in Render.
2. Create a Web Service from this repository.
3. Set the build command to `pip install -r requirements.txt`.
4. Set the start command to `gunicorn --workers 2 --bind 0.0.0.0:$PORT app:app`.
5. Add `DATABASE_URL` using the database's internal connection URL.
6. Set a random `SECRET_KEY` of at least 32 characters, `DEBUG=False`, and `SESSION_COOKIE_SECURE=True` in Render.
7. Provision a private Redis-compatible service and set its connection URL as `RATELIMIT_STORAGE_URI` on the web service. Both Gunicorn workers must use the same instance. Use `rediss://` when the provider offers TLS.
8. Set up developer access and the support cleanup job as described below.
9. Deploy and check `/api/health`. Verify the session cookie has the Secure and HttpOnly attributes over HTTPS, and confirm rate limits apply across workers.
10. Submit a test quote, open its confirmation link, restart or redeploy, and confirm the request remains in the dashboard.

The current SQLite database is not automatically copied into PostgreSQL. For this early MVP, create fresh production data. Before launch, use a proper database dump/import process if existing customer data must be retained.

### Developer access and support chat

Set `DEVELOPER_EMAIL` to the existing owner account. Generate a dedicated Base32 authenticator key in a trusted terminal with `python -c 'import base64, secrets; print(base64.b32encode(secrets.token_bytes(20)).decode())'`. Save it as `DEVELOPER_TOTP_SECRET` in Render's environment and add it manually to your authenticator as a time-based, six-digit account. Keep a recovery copy in your password manager. In the dashboard, click **Verify developer access** and enter your password and current code. The inbox and feedback controls unlock for one hour. To recover from a lost authenticator, replace the key through the hosting dashboard and enroll the replacement key.

Human handoff is off by default. Set `SUPPORT_HUMAN_HANDOFF=True` only when the support inbox is staffed.

Chats expire after 30 days without activity. The cleanup command deletes expired rows from the active database and can share the daily activity email job below. If you skip email, schedule `flask --app app purge-support-chats` with `0 0 * * *` instead. Existing backups follow the backup provider's retention settings.

### Backup restore check

Enable managed PostgreSQL backups and confirm the provider's restore retention. Restore a recent backup to a new, isolated PostgreSQL instance. Check the expected account, profile, quote and chat tables and representative records, then run the app against the restored database in a private environment with email and AI credentials unset. Test a login and quote read there before relying on the backup. Keep the live database connection unchanged during the drill.

### Marketplace upgrades

- Set `OLLAMA_API_KEY` and `OLLAMA_QUOTE_MODEL` to enable **Draft with AI** in the single- and multi-cleaner quote forms. The quote model is configured separately from Phenias.
- Enable the Google Geocoding API and set a restricted server-side `GOOGLE_GEOCODING_API_KEY` for **Nearest first**. Platform profiles can add their service city or postal code, offered languages, and whether they can take same-day requests in **Settings**. Distances are approximate straight-line distances within matching results. The app looks up approximate locations during distance searches. Profiles without a distance estimate still appear.
- Check the **Cleaner verification requests** section under **Visitor feedback**. Contact applicants privately to check their evidence. Keep identity documents and insurance or license paperwork out of the app. Record the approval and its expiration only after the check.
- After a customer accepts a quote, propose a time from the cleaner dashboard. The customer confirms the booking through their private quote link. After the booked time, request completion confirmation from the dashboard. Both parties can review after the customer confirms completion. Customers see their cleaner's review privately through the same link.

## Site activity

Set `DEVELOPER_EMAIL` to your existing owner account email. Sign in to that account and open **Site activity** from the dashboard to see the last 30 days of daily totals. The report contains aggregates only and is available without developer MFA. The separate support inbox continues to use developer MFA in production.

### Daily activity email

To email the previous completed UTC day's totals to the owner at 6:00 p.m. Central, create a Render Cron Job from the same repository and deploy branch. Use these settings:

- Build command: `pip install -r requirements.txt`
- Schedule: `0 0,23 * * *`
- Command: `flask --app app purge-support-chats && flask --app app send-activity-digest`

The command checks America/Chicago time and sends at the matching UTC hour only. Share the web service's `DATABASE_URL`, `DEVELOPER_EMAIL`, `RESEND_API_KEY`, `MAIL_FROM`, `SECRET_KEY`, and `RATELIMIT_STORAGE_URI` with the job. Keep `DEBUG=False` and `SESSION_COOKIE_SECURE=True`. Use `flask --app app send-activity-digest --preview` to print the summary without sending email.

### Google Ads quote conversions

Set `GOOGLE_ADS_QUOTE_CONVERSION_LABEL` to the label for **Customer Quote Request Completed** to enable tracking. The app reuses the existing Google tag and sends one conversion per successful form submission. Multi-cleaner requests count once. The event runs in a separate same-origin frame with the saved quote ID and without the quote details. After deployment, verify the US and Canadian paths in Google Tag Assistant, including a refresh and an invalid submission, before using the conversion for bidding.

The account configured in `DEVELOPER_EMAIL` can open **Dashboard → Test quote tracking**. To inspect a run, connect Tag Assistant directly to `/developer/conversion-test` while signed in. Choose a country, quote flow, and scenario, then inspect `quote_conversion_diagnostic` in the Data Layer view. A successful quote produces one diagnostic event, an invalid one produces none, and a repeat adds no second event. Each run uses an isolated in-memory SQLite database. The diagnostic checks the configured destination and application behavior without submitting a Google Ads conversion or testing ad-click attribution.

## Production process

Install dependencies and run the app with Gunicorn instead of Flask's development server:

```bash
pip install -r requirements.txt
gunicorn --workers 2 --bind 0.0.0.0:8000 app:app
```

Set a strong `SECRET_KEY` and `DEBUG=False` in the hosting provider's environment. The `.env.example` file lists the local configuration names. SQLite is suitable for local development; production deployment should use a managed PostgreSQL database before handling real customer data.
