# Ticket Return API

The API owns event/zone inventory and checkout state. The TicketR directory is served at `/`; `/demo` remains an alias for the same page.

## Run a local demo

Python 3.9 or newer is required.

```sh
cd backend
python3 -m venv .venv
source .venv/bin/activate
python3 -m pip install -r requirements.txt
export TICKET_ADMIN_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
uvicorn app:app --reload
```

The API listens on `http://127.0.0.1:8000`. Open that address for the concert page. Selecting tickets and clicking **ซื้อบัตร** opens an in-page payment dialog for the email and payment method. Stripe's embedded Checkout form then appears inside the same dialog; card details are entered directly into Stripe's secure iframe, not sent to this server. `/checkout` redirects back to the concert page. `/docs` shows the development API docs. Demo payments never charge money and demo tickets are not valid for admission.

The TicketR directory reads published events from `GET /api/events`. Event records can include artist names, a description, venue name/model, category, a featured flag, a cover image, gallery images, and a seat-map image. Put images under `assets/events/<event-id>/`; the API serves that folder under `/assets/` and accepts only local image paths there (JPEG, PNG, WebP, or AVIF). The cover appears in event cards and the featured carousel; the gallery and seat map appear on the event detail page. The seat map is displayed as an illustrative image, not an interactive seating chart. Existing SQLite databases are upgraded on startup with empty/default values for these optional fields. `venue_model` accepts `rajmangala`, `impact`, or `arena`; the frontend draws an original illustrative venue model rather than downloading a third-party image.

Create an event and its own inventory with the admin token:

```sh
curl -X POST http://127.0.0.1:8000/api/admin/events \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $TICKET_ADMIN_TOKEN" \
  -d '{
    "id": "sample-show",
    "name": "Sample Show",
    "artists": ["Artist One"],
    "description": "A live concert.",
    "venue_name": "IMPACT Arena",
    "venue_model": "impact",
    "category": "Pop",
    "featured": true,
    "cover_image": "/assets/events/sample-show/live-crowd.jpg",
    "gallery_images": ["/assets/events/sample-show/stage.jpg"],
    "seat_map_image": "/assets/events/sample-show/seat-map.png",
    "starts_at": "2027-06-01T19:00:00+07:00",
    "return_cutoff_days": 5,
    "refund_basis_points": 8000,
    "zones": [
      {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 100}
    ]
  }'
```

  Update catalog details on an existing event without replacing its ticket inventory:

  ```sh
  curl -X PATCH http://127.0.0.1:8000/api/admin/events/sample-show \
    -H "Content-Type: application/json" \
    -H "X-Admin-Token: $TICKET_ADMIN_TOKEN" \
    -d '{
      "artists": ["Artist One", "Artist Two"],
      "venue_name": "IMPACT Arena",
      "venue_model": "impact",
      "featured": true,
      "cover_image": "/assets/events/sample-show/live-crowd.jpg",
      "gallery_images": ["/assets/events/sample-show/stage.jpg"],
      "seat_map_image": "/assets/events/sample-show/seat-map.png"
    }'
  ```

The implemented TicketR return policy refunds the configured percentage (80% by default) until the configured cutoff. The remaining 20% is described to customers as funding additional event staff; actual staffing and fund disbursement are handled operationally, not by this app. A third-party resale marketplace is not implemented yet, so do not advertise resale as an available in-app transaction.

## Stripe test mode

The payment dialog uses Stripe Embedded Checkout rather than accepting card numbers or CVV on this server. It offers `promptpay` for PromptPay QR and `card` for supported credit/debit cards, including Visa Debit when supported by the Stripe account/card issuer. Stripe's embedded UI keeps payment on the site; a bank app or redirect-based confirmation may still temporarily switch apps/pages. The server requires a signed Stripe webhook before issuing tickets. Ticket inventory is restored only after the refund succeeds.

1. Create a Stripe account and obtain **test-mode** API keys. Do not put keys in source control or send them in chat.
2. Set `APP_ENV=staging`, `TICKET_PAYMENT_MODE=stripe`, `STRIPE_SECRET_KEY=sk_test_...`, `STRIPE_PUBLISHABLE_KEY=pk_test_...`, `STRIPE_WEBHOOK_SECRET=whsec_...`, and `TICKET_SUCCESS_URL=https://your-staging-site/?payment=success&session_id={CHECKOUT_SESSION_ID}`.
3. Use a public HTTPS staging URL for `TICKET_SUCCESS_URL`. For local webhook testing, Stripe CLI can forward events to `http://localhost:8000/api/payments/stripe/webhook`; use the webhook secret printed by the CLI.
4. Configure these events for the webhook endpoint: `checkout.session.completed`, `checkout.session.async_payment_succeeded`, `checkout.session.async_payment_failed`, `checkout.session.expired`, `refund.updated`, and `refund.failed`.
5. Run the tests and complete a real Stripe **test-mode** checkout and refund before considering the integration verified.

PromptPay payment notification and some refunds are asynchronous. A return to the site or the embedded form's completion callback is not treated as proof of payment; webhook signature, amount, currency, session ID, and idempotency are checked server-side.

## Tests

Run the API and payment regression tests:

```sh
python3 -m unittest -v
```

Install the browser-test dependencies once, then run the TicketR UI automation:

```sh
python3 -m pip install -r requirements-test.txt
python3 -m playwright install chromium
python3 -m unittest -v ui_automation
```

The UI suite starts a temporary local API with a temporary SQLite database and demo payments, creates its own test event, and removes the database when finished. It checks ticket-policy navigation, attendee and terms validation, quantity limits and totals, mobile layout overflow, and successful demo checkout. It never charges money. Set `TICKET_TEST_ARTIFACTS_DIR` when running the UI suite to save a screenshot for each test in that directory's `ui/` subdirectory.

The API/payment suite also covers inventory concurrency, attendee validation, the local-calendar return cutoff, Stripe checkout failure/expiry, and failed refunds. Stripe behavior is tested with a fake gateway and signed local webhook payloads; this does not replace a real Stripe test-mode checkout/refund or production load/accessibility review.

To run both suites and generate separate, clickable HTML reports:

```sh
python3 run_tests.py
```

Open `../test-results/report/test-summary.html` for pass/fail totals and links to each case, or `../test-results/report/test-report.html` for each case's scenario, test data, steps, expected/actual result, duration, and evidence. Case links open the selected details; suite/tag links filter the report. UI screenshots and the raw run log are saved alongside the reports. Re-running the command refreshes the latest report.

## Public staging demo on Render

The repository includes a Render Blueprint at `../render.yaml`. To publish a no-charge demo:

1. Push the project to a private GitHub repository. Do not commit `.env` files, SQLite databases, virtual environments, or `test-results/`.
2. In Render, choose **New → Blueprint**, connect that repository, and deploy the `ticketref` web service. Render will provide an `onrender.com` URL if the service name is available.
3. Keep `APP_ENV=staging` and `TICKET_PAYMENT_MODE=demo`. The Blueprint generates a separate admin token; use the Render dashboard's environment page to view it when creating demo events through `POST /api/admin/events`.
4. Open `/health` on the deployed URL and confirm it returns `{"status":"ok","payment_mode":"demo"}`. Demo checkouts never charge money and generated demo tickets are not valid for admission.

This Blueprint uses Render's Free plan and a temporary SQLite file under `/tmp`. Free web services sleep after inactivity and lose local filesystem changes when they sleep, restart, or redeploy; the first request after sleep can take about a minute. Events, demo orders, and inventory are therefore temporary and must not be used for real sales. Durable data requires an explicitly selected paid persistent disk or a separately configured database; do not upgrade or enable live payments without reviewing the cost and completing the production release gates.

## Production is intentionally blocked

`APP_ENV=production` refuses to start Stripe checkout until production authentication, privacy controls, operational monitoring, and payment reconciliation are complete. Before launch, also move from SQLite to a managed transactional database, add schema migrations and rate limits, secure attendee-name data and admin access, and perform staging/production-readiness reviews. Live payments must not be enabled by bypassing this gate.

Official references:

- [Stripe PromptPay](https://docs.stripe.com/payments/promptpay)
- [Stripe Embedded Checkout](https://docs.stripe.com/checkout/embedded/quickstart)
- [Stripe Checkout fulfillment and webhooks](https://docs.stripe.com/checkout/fulfillment)
- [Stripe webhook signature verification](https://docs.stripe.com/webhooks/signature)
- [Create a Checkout Session](https://docs.stripe.com/api/checkout/sessions/create)
- [Create a refund](https://docs.stripe.com/api/refunds/create)
