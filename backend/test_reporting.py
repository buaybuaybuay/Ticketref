import html
import os
import re
import time
import unittest
from datetime import datetime
from pathlib import Path
from string import Template
from urllib.parse import quote


def _case(case_id, title, scenario, test_data, steps, expected, suite, tags, screenshots=()):
    return {
        "case_id": case_id,
        "title": title,
        "scenario": scenario,
        "test_data": test_data,
        "steps": steps,
        "expected": expected,
        "suite": suite,
        "tags": tags,
        "screenshots": screenshots,
    }


CASE_DETAILS = {
    "test_homepage_owns_checkout_and_legacy_checkout_url_returns_home": _case(
        "API-001",
        "Home page and legacy checkout route",
        "Verify the home page is served by the API and legacy routes preserve expected navigation.",
        "Temporary test app; paths /, /checkout, and /demo.",
        ["GET / and /demo.", "GET /checkout without following redirects.", "Inspect page content and redirect target."],
        "Home and demo return the app page; checkout redirects to /.",
        "API & application",
        ["api", "routing"],
    ),
    "test_event_directory_exposes_catalog_metadata_and_inventory_summary": _case(
        "API-002",
        "Event directory and inventory summary",
        "Verify published event metadata, zone inventory, and local event images are returned consistently.",
        "Catalog Show, two artists, one zone at 250000 satang with capacity 4, local JPEG asset.",
        ["Create an event with catalog metadata.", "Read the event directory and details.", "Read the zone inventory and local image."],
        "Metadata is preserved, minimum price and available count are correct, and the local image is served.",
        "API & application",
        ["api", "catalog"],
    ),
    "test_event_metadata_can_be_updated_without_replacing_inventory": _case(
        "API-003",
        "Update event metadata",
        "Verify metadata edits do not change ticket inventory and null updates are rejected.",
        "Existing event with Floor capacity 2; update artists, venue, featured flag, and gallery.",
        ["PATCH published event metadata.", "Read event details and available tickets.", "Attempt a null metadata value."],
        "Metadata changes persist, inventory remains 2, and null data returns 422.",
        "API & application",
        ["api", "catalog", "validation"],
    ),
    "test_event_images_reject_external_and_traversal_paths": _case(
        "API-004",
        "Reject external and traversal image paths",
        "Verify event image fields accept only safe local asset paths.",
        "External URL, ../ traversal path, and path outside /assets/events/.",
        ["PATCH the event with each invalid image path.", "Check each response status."],
        "Every unsafe image path is rejected with HTTP 422.",
        "API & security",
        ["api", "security", "validation"],
    ),
    "test_existing_event_schema_is_migrated_with_safe_metadata_defaults": _case(
        "API-005",
        "Migrate legacy event database",
        "Verify older event schemas gain optional metadata with safe defaults.",
        "Temporary SQLite database with the pre-metadata events table and one legacy event.",
        ["Create the legacy schema and row.", "Start the application against that database.", "Read the migrated event."],
        "Migration succeeds and missing metadata uses documented defaults.",
        "API & database",
        ["api", "database", "migration"],
    ),
    "test_new_events_default_to_eighty_percent_refund": _case(
        "API-006",
        "Default return percentage",
        "Verify newly created events use the standard refund percentage when omitted.",
        "New event with no explicit refund_basis_points value.",
        ["Create an event without a refund percentage.", "Read event details."],
        "The event reports an 80% refund policy.",
        "API & returns",
        ["api", "returns"],
    ),
    "test_return_is_allowed_at_cutoff_but_rejected_after_it": _case(
        "API-007",
        "Return cutoff boundary",
        "Verify a ticket is returnable at the local-calendar cutoff and not after it.",
        "Two-ticket demo order; mocked clock at the exact return deadline and one microsecond after.",
        ["Create a two-ticket order.", "Return the first ticket at the deadline.", "Attempt to return the second ticket after the deadline."],
        "The first return succeeds with the configured refund; the later request is rejected and the order remains partially paid.",
        "API & returns",
        ["api", "returns", "boundary"],
    ),
    "test_purchase_and_return_restore_inventory_once": _case(
        "API-008",
        "Demo purchase and one-time return",
        "Verify purchase reduces inventory and a successful return restores it only once.",
        "One demo ticket priced at 250000 satang; 80% return policy.",
        ["Purchase one ticket.", "Return the ticket with its access token.", "Repeat the return and re-read inventory."],
        "Refund is 200000 satang; duplicate return is rejected; inventory is restored once.",
        "API & returns",
        ["api", "returns", "inventory"],
    ),
    "test_return_is_rejected_after_local_calendar_cutoff": _case(
        "API-009",
        "Reject return after cutoff",
        "Verify a return request is denied once the event's local-calendar cutoff has passed.",
        "Event starts in 4 days with a 5-day return cutoff; one demo ticket.",
        ["Create and purchase a ticket.", "Request its return using the order token."],
        "Return is rejected with HTTP 409.",
        "API & returns",
        ["api", "returns", "boundary"],
    ),
    "test_order_access_token_is_required": _case(
        "API-010",
        "Protect order details with access token",
        "Verify an order cannot be read without its bearer access token.",
        "Existing demo order; missing and incorrect bearer token.",
        ["Read the order without a token.", "Read it with an incorrect token."],
        "Missing token returns 401 and an incorrect token does not reveal the order.",
        "API & security",
        ["api", "security", "privacy"],
    ),
    "test_inventory_cannot_be_oversold": _case(
        "API-011",
        "Prevent sequential overselling",
        "Verify a second purchase cannot exceed available inventory.",
        "Floor zone has capacity 2; first order requests both tickets.",
        ["Purchase two tickets.", "Attempt to purchase one additional ticket."],
        "First order succeeds; the second is rejected with HTTP 409.",
        "API & inventory",
        ["api", "inventory"],
    ),
    "test_concurrent_orders_cannot_oversell_the_last_ticket": _case(
        "API-012",
        "Prevent concurrent overselling",
        "Verify simultaneous requests competing for the final ticket cannot both succeed.",
        "One-ticket event; two buyers submit at the same synchronization barrier.",
        ["Create an event with capacity 1.", "Submit two purchase requests concurrently.", "Read remaining inventory."],
        "Exactly one request succeeds, the other returns 409, and inventory is zero.",
        "API & inventory",
        ["api", "inventory", "concurrency"],
    ),
    "test_order_input_validation_rejects_invalid_attendees_without_reserving_stock": _case(
        "API-013",
        "Validate attendee names and ticket limit",
        "Verify invalid names and a quantity over the allowed maximum do not reserve tickets.",
        "One-word name, five attendee names, and whitespace-only name.",
        ["Submit each invalid order.", "Read the zone inventory."],
        "Each request returns 422 and inventory remains unchanged.",
        "API & validation",
        ["api", "validation", "inventory"],
    ),
    "test_rules_and_admin_auth_are_enforced": _case(
        "API-014",
        "Require rules acceptance and admin authentication",
        "Verify order rule acceptance and protected event creation.",
        "Order with accepted_rules false; admin request with incorrect token.",
        ["Submit an order without accepting rules.", "Attempt event creation with an invalid admin token."],
        "Both requests are denied with HTTP 422 and HTTP 401 respectively.",
        "API & security",
        ["api", "security", "validation"],
    ),
    "test_checkout_is_disabled_when_payment_is_not_configured": _case(
        "API-015",
        "Disable checkout without payment provider",
        "Verify the service refuses to create orders when payments are disabled.",
        "Application configured with payment_mode=disabled.",
        ["Submit a valid order request."],
        "Checkout returns HTTP 503 and does not create an order.",
        "API & payments",
        ["api", "payments", "configuration"],
    ),
    "test_production_rejects_demo_payment_mode": _case(
        "API-016",
        "Block demo payment mode in production",
        "Verify production startup cannot use demo payments.",
        "APP_ENV=production and payment_mode=demo.",
        ["Construct the application with production/demo configuration."],
        "Application startup raises a configuration error.",
        "API & release gates",
        ["api", "security", "configuration"],
    ),
    "test_stripe_checkout_reserves_inventory_and_waits_for_signed_webhook": _case(
        "API-017",
        "Stripe checkout, idempotency, and fulfillment",
        "Verify pending checkout reserves inventory and tickets are issued only after a valid paid webhook.",
        "Fake Stripe gateway; PromptPay; one ticket at 250000 satang; same and conflicting idempotency-key requests.",
        ["Create checkout and retry the same request.", "Attempt a different request with the same key.", "Send a signed paid event twice.", "Read checkout status and tickets."],
        "A retry reuses the checkout; a conflicting request is rejected; the paid webhook issues one ticket exactly once.",
        "API & payments",
        ["api", "payments", "idempotency"],
    ),
    "test_card_checkout_returns_embedded_session_details": _case(
        "API-018",
        "Create card embedded checkout",
        "Verify card payment creates an embedded checkout session with the expected response fields.",
        "Fake Stripe gateway; card payment; valid customer email and idempotency key.",
        ["Submit a valid card checkout request.", "Inspect gateway method and response fields."],
        "The gateway receives card method and the API returns session and client-secret details.",
        "API & payments",
        ["api", "payments"],
    ),
    "test_promptpay_amount_limits_are_checked_before_reserving_stock": _case(
        "API-019",
        "Enforce PromptPay amount minimum",
        "Verify unsupported PromptPay totals fail before inventory is reserved.",
        "PromptPay order total of 999 satang, below the supported minimum.",
        ["Submit the checkout request.", "Check inventory and fake gateway calls."],
        "Request returns 422; inventory is unchanged and no gateway checkout is created.",
        "API & payments",
        ["api", "payments", "validation", "inventory"],
    ),
    "test_stripe_checkout_rejects_invalid_receipt_email_without_reserving_stock": _case(
        "API-020",
        "Validate payment receipt email",
        "Verify invalid customer email is rejected before contacting Stripe.",
        "Card checkout with customer_email=not-an-email.",
        ["Submit checkout with a valid attendee and invalid email.", "Read inventory and gateway calls."],
        "Request returns 422; no inventory is reserved and the gateway is not called.",
        "API & payments",
        ["api", "payments", "validation"],
    ),
    "test_failed_or_expired_checkout_releases_reserved_inventory": _case(
        "API-021",
        "Release inventory after failed or expired checkout",
        "Verify terminal asynchronous payment events free the reserved tickets.",
        "Fake Stripe sessions receiving async_payment_failed and checkout.session.expired events.",
        ["Create each pending checkout.", "Send the corresponding signed terminal webhook.", "Read checkout state and inventory."],
        "Checkout changes to failed or expired and reserved inventory is restored.",
        "API & payments",
        ["api", "payments", "inventory", "webhook"],
    ),
    "test_promptpay_refund_restock_happens_only_after_refund_webhook": _case(
        "API-022",
        "Restore inventory only after refund succeeds",
        "Verify a pending PromptPay refund does not restore stock until Stripe confirms success.",
        "Paid PromptPay ticket; fake refund provider returns pending; signed refund.updated success event.",
        ["Pay through the fake gateway webhook.", "Request ticket return.", "Check inventory before and after the refund webhook."],
        "Inventory remains reserved while refund is pending and is restored after success.",
        "API & returns",
        ["api", "payments", "returns", "inventory", "webhook"],
    ),
    "test_async_payment_success_issues_tickets_after_paid_webhook": _case(
        "API-023",
        "Fulfill asynchronous payment",
        "Verify an asynchronous success notification issues tickets only when payment_status is paid.",
        "Pending PromptPay checkout and signed async_payment_succeeded event.",
        ["Create checkout.", "Send signed paid asynchronous-success event.", "Read checkout and ticket details."],
        "Checkout becomes paid and one ticket with the expected attendee name is issued.",
        "API & payments",
        ["api", "payments", "webhook"],
    ),
    "test_stripe_webhook_amount_and_currency_must_match_reserved_checkout": _case(
        "API-024",
        "Reject mismatched webhook amount or currency",
        "Verify payment webhook data must match the reserved checkout.",
        "Signed webhook variants with amount 249999 instead of 250000, or currency USD instead of THB.",
        ["Create a pending checkout for each variant.", "Send the signed mismatched event.", "Read order state and inventory."],
        "Each event is rejected with HTTP 400; no paid order or ticket is created and reserved inventory remains consistent.",
        "API & security",
        ["api", "payments", "security", "webhook"],
    ),
    "test_failed_stripe_refund_keeps_ticket_active_and_inventory_reserved": _case(
        "API-025",
        "Keep ticket active after failed refund",
        "Verify a failed refund does not return the ticket or its inventory to sale.",
        "Paid card ticket; fake Stripe refund followed by signed refund.failed webhook.",
        ["Complete payment with a signed webhook.", "Request a ticket return.", "Send refund.failed and inspect order/inventory."],
        "Ticket remains active, order remains paid, and inventory remains reserved.",
        "API & returns",
        ["api", "payments", "returns", "inventory", "webhook"],
    ),
    "test_invalid_stripe_signature_is_rejected": _case(
        "API-026",
        "Reject invalid Stripe webhook signature",
        "Verify a forged webhook cannot be processed.",
        "Webhook body with missing/invalid signature.",
        ["POST the event with an invalid signature.", "Inspect response."],
        "Webhook returns HTTP 400 and no event is processed.",
        "API & security",
        ["api", "security", "webhook"],
    ),
    "test_production_stripe_mode_is_blocked_until_release_gates_are_complete": _case(
        "API-027",
        "Keep live Stripe behind production release gates",
        "Verify Stripe production mode remains blocked until required operational gates are complete.",
        "Production environment with a fake Stripe gateway and test keys.",
        ["Construct the application with production Stripe configuration."],
        "Application startup raises a release-gate configuration error.",
        "API & release gates",
        ["api", "security", "configuration"],
    ),
    "test_stripe_gateway_creates_embedded_checkout_and_idempotent_refunds": _case(
        "API-028",
        "Verify Stripe gateway request contract",
        "Verify checkout, session retrieval, and refund requests use expected fields and idempotency keys.",
        "HTTP mock transport; THB checkout and refund; synthetic Stripe test identifiers.",
        ["Create and retrieve an embedded checkout session.", "Create a refund.", "Inspect request form fields and headers."],
        "Requests use expected amounts, currency, return URL, payment method, and idempotency keys.",
        "API & payments",
        ["api", "payments", "integration"],
    ),
    "test_stripe_webhook_signature_rejects_stale_and_modified_payloads": _case(
        "API-029",
        "Reject stale or modified webhook payload",
        "Verify webhook signature validation enforces timestamp tolerance and payload integrity.",
        "Correct HMAC for a synthetic event; stale timestamp and modified payload variants.",
        ["Verify the valid signature.", "Verify the same signature outside tolerance.", "Verify a modified payload."],
        "Valid event is accepted; stale and modified events raise signature errors.",
        "API & security",
        ["api", "security", "webhook"],
    ),
    "test_policy_popup_keeps_user_on_the_event_page": _case(
        "UI-001",
        "Ticket policy dialog navigation and keyboard",
        "Verify event policy content and dialog dismissal do not navigate away from the event.",
        "Automation Test Concert; 80% return, 5-day cutoff, 20% retained amount.",
        ["Select Standing Floor and open policy details.", "Check policy copy and event URL.", "Close with button, reopen, then dismiss with Escape."],
        "Dialog content is correct; both dismiss actions close it without leaving the event page.",
        "Browser UI",
        ["ui", "accessibility", "navigation"],
        ["ticket-policy-dialog.png"],
    ),
    "test_valid_ticket_selection_opens_payment_popup": _case(
        "UI-002",
        "Open payment dialog for valid selection",
        "Verify a valid attendee and accepted policy open the payment dialog.",
        "One Standing Floor ticket; attendee Ada Lovelace; accepted terms.",
        ["Select the zone.", "Enter attendee name and accept rules.", "Click Buy and inspect the payment dialog."],
        "Payment dialog displays the event and zone while the URL remains on event details.",
        "Browser UI",
        ["ui", "checkout"],
    ),
    "test_purchase_requires_full_attendee_name_and_policy_acceptance": _case(
        "UI-003",
        "Block purchase for invalid name or missing acceptance",
        "Verify client-side validation prevents checkout until attendee name and rules are valid.",
        "Blank name, one-word name, then Ada Lovelace without accepting rules.",
        ["Attempt purchase with blank name.", "Attempt with a one-word name.", "Enter full name and attempt without accepting rules.", "Accept rules and retry."],
        "Each invalid attempt shows the relevant message and keeps payment dialog closed; valid data opens it.",
        "Browser UI",
        ["ui", "validation", "checkout"],
        ["purchase-validation-dialog.png"],
    ),
    "test_quantity_controls_update_attendees_total_and_maximum": _case(
        "UI-004",
        "Update quantity, attendees, and total",
        "Verify ticket quantity controls update attendee fields, price, and maximum.",
        "Zone price 150000 satang; supported quantity range 1 to 4.",
        ["Select the zone.", "Increase quantity to 4.", "Check attendee fields, total, and disabled increase button.", "Decrease quantity to 3."],
        "Attendee fields and totals match quantity; maximum is enforced at 4.",
        "Browser UI",
        ["ui", "checkout", "validation"],
    ),
    "test_mobile_event_page_keeps_purchase_controls_visible_without_horizontal_overflow": _case(
        "UI-005",
        "Mobile purchase form layout",
        "Verify key purchase controls remain visible and the page does not overflow horizontally on a mobile viewport.",
        "Chromium viewport 390 x 844; event detail page.",
        ["Set mobile viewport.", "Select a ticket zone.", "Check attendee input, purchase button, and document width."],
        "Purchase controls are visible and document width does not exceed the viewport.",
        "Browser UI",
        ["ui", "responsive"],
    ),
    "test_demo_checkout_completes_and_displays_ticket_without_charging": _case(
        "UI-006",
        "Complete demo checkout without charge",
        "Verify an end-to-end demo purchase creates a visible ticket without charging money.",
        "Ada Lovelace; ada@example.com; card option; demo payment mode.",
        ["Select zone, enter attendee, and accept rules.", "Enter email and choose card.", "Continue and inspect result/ticket."],
        "Demo result states no real charge and displays the generated ticket for Ada Lovelace.",
        "Browser UI",
        ["ui", "checkout", "payments"],
        ["demo-checkout-success.png"],
    ),
    "test_invalid_receipt_email_blocks_demo_order_submission": _case(
        "UI-007",
        "Block checkout for invalid email",
        "Verify browser email validation prevents order submission.",
        "Valid attendee and terms; email value not-an-email.",
        ["Open payment dialog.", "Enter malformed email.", "Submit and inspect validity and network requests."],
        "Email is invalid, no order POST is sent, and no success result is displayed.",
        "Browser UI",
        ["ui", "validation", "payments"],
    ),
}


class ReportingTestResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.records = []
        self._start_times = {}
        self._subtest_errors = {}

    def startTest(self, test):
        self._start_times[test] = time.monotonic()
        super().startTest(test)

    def _record(self, test, status, detail=""):
        method = getattr(test, "_testMethodName", None)
        full_name = test.id() if hasattr(test, "id") else str(test)
        class_name = test.__class__.__name__
        case = CASE_DETAILS.get(method, {})
        module_name = test.__class__.__module__
        suite = case.get(
            "suite",
            "Browser UI" if module_name == "ui_automation" else "API & application",
        )
        case_id = case.get("case_id")
        if not case_id:
            slug = re.sub(r"[^A-Za-z0-9]+", "-", full_name).strip("-").upper()
            case_id = "TC-" + slug[-48:]
        started = self._start_times.get(test, time.monotonic())
        self.records.append(
            {
                "case_id": case_id,
                "test_id": full_name,
                "method": method or full_name,
                "class_name": class_name,
                "title": case.get("title", method or full_name),
                "scenario": case.get("scenario", "Automated test execution."),
                "test_data": case.get("test_data", "See test implementation and run log."),
                "steps": case.get("steps", ["Run the test case.", "Inspect assertions and outcome."]),
                "expected": case.get("expected", "All test assertions pass."),
                "suite": suite,
                "tags": case.get("tags", ["automated"]),
                "status": status,
                "detail": detail,
                "duration": max(0.0, time.monotonic() - started),
                "screenshots": case.get("screenshots", ()),
            }
        )

    def addSuccess(self, test):
        super().addSuccess(test)
        errors = self._subtest_errors.get(test, [])
        self._record(test, "failed" if errors else "passed", "\n".join(errors))

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._record(test, "failed", self._exc_info_to_string(err, test))

    def addError(self, test, err):
        super().addError(test, err)
        self._record(test, "error", self._exc_info_to_string(err, test))

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self._record(test, "skipped", reason)

    def addExpectedFailure(self, test, err):
        super().addExpectedFailure(test, err)
        self._record(test, "expected failure", self._exc_info_to_string(err, test))

    def addUnexpectedSuccess(self, test):
        super().addUnexpectedSuccess(test)
        self._record(test, "failed", "Unexpected success for an expected-failure test.")

    def addSubTest(self, test, subtest, err):
        super().addSubTest(test, subtest, err)
        if err:
            self._subtest_errors.setdefault(test, []).append(
                self._exc_info_to_string(err, subtest)
            )


class Tee:
    def __init__(self, *streams):
        self.streams = streams

    def write(self, text):
        for stream in self.streams:
            stream.write(text)
            stream.flush()

    def flush(self):
        for stream in self.streams:
            stream.flush()


def _e(value):
    return html.escape(str(value), quote=True)


def _status_badge(status):
    return '<span class="badge {}">{}</span>'.format(_e(status), _e(status.upper()))


def _relative_href(path, report_dir):
    return Path(os.path.relpath(path, report_dir)).as_posix()


def _evidence_html(record, report_dir, evidence_dir, log_path):
    links = [
        '<a href="{}">Run log</a>'.format(_e(_relative_href(log_path, report_dir)))
    ]
    ui_dir = evidence_dir / "ui"
    screenshot_names = [record["method"] + ".png"] + list(record["screenshots"])
    screenshot_paths = []
    for name in screenshot_names:
        path = ui_dir / name
        if path.is_file() and path not in screenshot_paths:
            screenshot_paths.append(path)
    if not screenshot_paths:
        return "API assertions and outcomes are recorded in the run log. " + " · ".join(links)
    evidence = []
    for path in screenshot_paths:
        href = _relative_href(path, report_dir)
        evidence.append(
            '<a class="evidence-link" href="{}" target="_blank" rel="noopener">'
            '<img src="{}" alt="Evidence for {}" loading="lazy">'
            '<span>{}</span></a>'.format(
                _e(href),
                _e(href),
                _e(record["title"]),
                _e(path.name),
            )
        )
    return '<div class="evidence-grid">{}</div><p>{}</p>'.format(
        "".join(evidence),
        " · ".join(links),
    )


def _actual_result(record):
    status = record["status"]
    if status == "passed":
        return "PASS — all assertions passed."
    if status == "skipped":
        return "SKIPPED — {}".format(record["detail"])
    if status == "expected failure":
        return "Expected failure — {}".format(record["detail"])
    return "{} — see the failure details and run log.".format(status.upper())


def _case_details_html(record, report_dir, evidence_dir, log_path):
    steps = "".join("<li>{}</li>".format(_e(step)) for step in record["steps"])
    failure = ""
    if record["detail"]:
        failure = '<pre class="failure">{}</pre>'.format(_e(record["detail"]))
    return """
<details class="case" id="{case_id}" data-search="{search}" data-suite="{suite_filter}" data-tags="{tag_filter}">
  <summary>
    <span><b>{case_id}</b> {title}</span>
    <span>{badge}</span>
  </summary>
  <div class="case-body">
    <dl>
      <dt>Suite / tags</dt><dd>{suite} · {tags}</dd>
      <dt>Scenario</dt><dd>{scenario}</dd>
      <dt>Test data</dt><dd>{test_data}</dd>
      <dt>Test steps</dt><dd><ol>{steps}</ol></dd>
      <dt>Expected result</dt><dd>{expected}</dd>
      <dt>Actual result</dt><dd>{actual}{failure}</dd>
      <dt>Duration</dt><dd>{duration:.3f} sec</dd>
      <dt>Evidence</dt><dd>{evidence}</dd>
    </dl>
  </div>
</details>
""".format(
        case_id=_e(record["case_id"]),
        search=_e(" ".join(
            [record["case_id"], record["title"], record["scenario"], record["suite"]]
            + record["tags"]
        )),
        suite_filter=_e(record["suite"]),
        tag_filter=_e(",".join(record["tags"])),
        title=_e(record["title"]),
        badge=_status_badge(record["status"]),
        suite=_e(record["suite"]),
        tags=_e(", ".join(record["tags"])),
        scenario=_e(record["scenario"]),
        test_data=_e(record["test_data"]),
        steps=steps,
        expected=_e(record["expected"]),
        actual=_e(_actual_result(record)),
        failure=failure,
        duration=record["duration"],
        evidence=_evidence_html(record, report_dir, evidence_dir, log_path),
    )


def _summary_page(records, generated_at, duration):
    counts = {
        status: sum(record["status"] == status for record in records)
        for status in ("passed", "failed", "error", "skipped", "expected failure")
    }
    suites = sorted({record["suite"] for record in records})
    tags = sorted({tag for record in records for tag in record["tags"]})

    def stats_table(groups, group_values, filter_name):
        rows = []
        for name in groups:
            subset = [record for record in records if name in group_values(record)]
            passed = sum(record["status"] == "passed" for record in subset)
            failed = sum(record["status"] in ("failed", "error") for record in subset)
            skipped = sum(record["status"] == "skipped" for record in subset)
            rows.append(
                "<tr><td><a href=\"test-report.html?{}={}\">{}</a></td><td>{}</td>"
                "<td>{}</td><td>{}</td><td>{}</td></tr>".format(
                    _e(filter_name),
                    _e(quote(name, safe="")),
                    _e(name),
                    len(subset),
                    passed,
                    failed,
                    skipped,
                )
            )
        return "".join(rows)

    case_rows = "".join(
        '<tr><td><a href="test-report.html#{case_id}">{case_id}</a></td>'
        "<td>{title}</td><td>{suite}</td><td>{badge}</td></tr>".format(
            case_id=_e(record["case_id"]),
            title=_e(record["title"]),
            suite=_e(record["suite"]),
            badge=_status_badge(record["status"]),
        )
        for record in records
    )
    overall = (
        "PASSED"
        if counts["failed"] == 0 and counts["error"] == 0
        else "FAILED"
    )
    return Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TicketR Test Summary</title><style>
:root{color-scheme:dark;--bg:#111418;--panel:#1b2025;--line:#343c43;--text:#edf2f4;--muted:#a9b5bc;--green:#73e29a;--red:#ff7f7f;--accent:#65b8ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:1180px;margin:0 auto;padding:36px 22px 64px}header{display:flex;justify-content:space-between;align-items:center;gap:20px;margin-bottom:28px}
h1{font-size:clamp(26px,4vw,40px);margin:0}h2{font-size:20px;margin:30px 0 12px}.muted{color:var(--muted)}
.badge{display:inline-block;border-radius:20px;padding:3px 10px;font-size:12px;font-weight:700;text-transform:uppercase}
.badge.passed{background:#173c27;color:#9af0b3}.badge.failed,.badge.error{background:#4b2224;color:#ffaaaa}.badge.skipped,.badge.expected\\ failure{background:#483b1c;color:#ffe092}
.status{font-weight:800;letter-spacing:.08em;color:var(--green)}.status.failed{color:var(--red)}
.actions{display:flex;gap:10px;flex-wrap:wrap}.button{display:inline-block;padding:10px 15px;border:1px solid var(--line);border-radius:8px;color:var(--text);text-decoration:none;background:var(--panel)}
.cards{display:grid;grid-template-columns:repeat(4,minmax(130px,1fr));gap:12px}.card{background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:16px}.card b{display:block;font-size:28px}.card span{color:var(--muted)}
section{margin-top:24px;padding:20px;background:var(--panel);border:1px solid var(--line);border-radius:12px;overflow:auto}
table{width:100%;border-collapse:collapse;min-width:560px}th,td{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line)}th{color:var(--muted);font-size:12px;text-transform:uppercase}
a{color:var(--accent)}td a{color:var(--text)}.table-cases{min-width:720px}
@media(max-width:700px){header{align-items:flex-start;flex-direction:column}.cards{grid-template-columns:repeat(2,minmax(120px,1fr))}}
</style></head><body><main>
<header><div><p class="muted">DEMO AUTOMATED TESTING</p><h1>Test Summary</h1>
<p class="muted">Generated $generated · Duration $duration sec</p></div>
<div class="actions"><span class="status $status_class">$overall</span>
<a class="button" href="test-report.html">Open detailed Test Report →</a></div></header>
<div class="cards">
<div class="card"><b>$total</b><span>Total test cases</span></div>
<div class="card"><b>$passed</b><span>Passed</span></div>
<div class="card"><b>$failed</b><span>Failed / errors</span></div>
<div class="card"><b>$skipped</b><span>Skipped</span></div>
</div>
<section><h2>Statistics by Suite</h2><table><thead><tr><th>Suite</th><th>Total</th><th>Pass</th><th>Fail</th><th>Skip</th></tr></thead>
<tbody>$suite_rows</tbody></table></section>
<section><h2>Statistics by Tag</h2><table><thead><tr><th>Tag</th><th>Total</th><th>Pass</th><th>Fail</th><th>Skip</th></tr></thead>
<tbody>$tag_rows</tbody></table></section>
<section><h2>Test Cases <span class="muted">($total)</span></h2>
<table class="table-cases"><thead><tr><th>ID</th><th>Test case</th><th>Suite</th><th>Result</th></tr></thead>
<tbody>$case_rows</tbody></table></section>
<p class="muted">Detailed scenarios, test data, steps, expected/actual results, and evidence are in the linked Test Report.</p>
</main></body></html>""").substitute(
        generated=_e(generated_at),
        duration="{:.2f}".format(duration),
        overall=overall,
        status_class="" if overall == "PASSED" else "failed",
        total=str(len(records)),
        passed=str(counts["passed"]),
        failed=str(counts["failed"] + counts["error"]),
        skipped=str(counts["skipped"]),
        suite_rows=stats_table(
            suites,
            lambda record: [record["suite"]],
            "suite",
        ),
        tag_rows=stats_table(
            tags,
            lambda record: record["tags"],
            "tag",
        ),
        case_rows=case_rows,
    )


def _report_page(records, generated_at, report_dir, evidence_dir, log_path):
    case_html = "".join(
        _case_details_html(record, report_dir, evidence_dir, log_path)
        for record in records
    )
    passed = sum(record["status"] == "passed" for record in records)
    failed = sum(record["status"] in ("failed", "error") for record in records)
    return Template("""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>TicketR Test Report</title><style>
:root{color-scheme:dark;--bg:#111418;--panel:#1b2025;--line:#343c43;--text:#edf2f4;--muted:#a9b5bc;--green:#73e29a;--red:#ff7f7f;--accent:#65b8ff}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:32px 20px 60px}header{display:flex;justify-content:space-between;align-items:center;gap:16px;flex-wrap:wrap}
h1{margin:0;font-size:34px}h2{font-size:18px}.muted{color:var(--muted)}a{color:var(--accent)}
.actions{display:flex;align-items:center;gap:12px}.button{padding:9px 13px;border:1px solid var(--line);border-radius:8px;text-decoration:none;color:var(--text);background:var(--panel)}
.toolbar{position:sticky;top:0;z-index:2;margin:20px 0;padding:12px;background:#171b20;border:1px solid var(--line);border-radius:10px;display:flex;gap:10px}
input{width:100%;padding:10px 12px;background:#0e1114;color:var(--text);border:1px solid var(--line);border-radius:7px}
.case{margin:10px 0;border:1px solid var(--line);background:var(--panel);border-radius:10px;overflow:hidden}
.case summary{cursor:pointer;list-style:none;padding:14px 16px;display:flex;justify-content:space-between;gap:12px;align-items:center}
.case summary::-webkit-details-marker{display:none}.case summary:hover{background:#222a31}.case-body{border-top:1px solid var(--line);padding:8px 18px 18px}
dl{display:grid;grid-template-columns:145px 1fr;gap:9px 16px}dt{font-weight:700;color:var(--muted)}dd{margin:0;overflow-wrap:anywhere}ol{margin:0;padding-left:22px}li{margin:4px 0}
.badge{display:inline-block;border-radius:20px;padding:3px 10px;font-size:12px;font-weight:700;text-transform:uppercase;white-space:nowrap}
.badge.passed{background:#173c27;color:#9af0b3}.badge.failed,.badge.error{background:#4b2224;color:#ffaaaa}.badge.skipped,.badge.expected\\ failure{background:#483b1c;color:#ffe092}
.evidence-grid{display:flex;gap:12px;flex-wrap:wrap}.evidence-link{display:block;width:min(280px,100%);color:var(--accent)}.evidence-link img{display:block;width:100%;border:1px solid var(--line);border-radius:7px}.evidence-link span{font-size:12px}
.failure{white-space:pre-wrap;overflow:auto;background:#111;padding:12px;border-radius:8px;color:#ffb6b6}
@media(max-width:620px){dl{grid-template-columns:1fr;gap:3px}dd{margin-bottom:10px}.case summary{align-items:flex-start}}
</style></head><body><main>
<header><div><p class="muted">Generated $generated</p><h1>Detailed Test Report</h1>
<p class="muted">$total cases · $passed passed · $failed failed/errors</p></div>
<div class="actions"><a class="button" href="test-summary.html">← Test Summary</a><a href="test-run.log">Run log</a></div></header>
<div class="toolbar"><input id="filter" type="search" placeholder="Filter by case, suite, or scenario" aria-label="Filter test cases"></div>
<div id="cases">$case_html</div>
<script>
var filterInput=document.getElementById("filter");
var params=new URLSearchParams(location.search);
function applyFilters(){
  var query=filterInput.value.toLowerCase();
  var tag=params.get("tag");
  var suite=params.get("suite");
  document.querySelectorAll(".case").forEach(function(item){
    var matchesQuery=item.dataset.search.toLowerCase().includes(query);
    var matchesTag=!tag||item.dataset.tags.split(",").includes(tag);
    var matchesSuite=!suite||item.dataset.suite===suite;
    item.hidden=!(matchesQuery&&matchesTag&&matchesSuite);
  });
}
filterInput.addEventListener("input",applyFilters);
function openCaseFromHash(){
  var target=document.getElementById(location.hash.slice(1));
  if(target&&target.matches("details.case"))target.open=true;
}
applyFilters();
openCaseFromHash();
window.addEventListener("hashchange",openCaseFromHash);
</script></main></body></html>""").substitute(
        generated=_e(generated_at),
        total=str(len(records)),
        passed=str(passed),
        failed=str(failed),
        case_html=case_html,
    )


def write_reports(result, report_dir, evidence_dir, log_path, generated_at, duration):
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    records = result.records
    report_dir.joinpath("test-summary.html").write_text(
        _summary_page(
            records,
            generated_at,
            duration,
        ),
        encoding="utf-8",
    )
    report_dir.joinpath("test-report.html").write_text(
        _report_page(records, generated_at, report_dir, evidence_dir, log_path),
        encoding="utf-8",
    )
