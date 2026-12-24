from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import unittest
import hashlib
import hmac
import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs

import httpx
from fastapi.testclient import TestClient

from app import create_app, return_deadline
from payments import StripeGateway, verify_stripe_webhook


class FakeStripeGateway:
    def __init__(self):
        self.checkout_calls = []
        self.checkout_sessions = {}
        self.retrieve_calls = []
        self.refund_calls = []

    def create_checkout_session(self, **kwargs):
        self.checkout_calls.append(kwargs)
        session = {
            "session_id": "cs_test_" + kwargs["checkout_id"],
            "client_secret": "cs_test_" + kwargs["checkout_id"] + "_secret_test",
        }
        self.checkout_sessions[session["session_id"]] = session
        return session

    def retrieve_checkout_session(self, session_id):
        self.retrieve_calls.append(session_id)
        return self.checkout_sessions[session_id]

    def create_refund(self, **kwargs):
        self.refund_calls.append(kwargs)
        return {
            "id": "re_test_" + kwargs["return_id"],
            "status": "pending",
            "amount": kwargs["amount_cents"],
            "payment_intent": kwargs["payment_intent_id"],
            "metadata": {"return_id": kwargs["return_id"]},
        }


class TicketApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        db_path = str(Path(self.temp_dir.name) / "test.sqlite3")
        self.client = TestClient(
            create_app(
                database_path=db_path,
                admin_token="test-admin-token",
                payment_mode="demo",
                environment="test",
            )
        )
        self.client.__enter__()
        self.event_id = "future-show"
        starts_at = (
            datetime.now(timezone.utc) + timedelta(days=20)
        ).astimezone(timezone(timedelta(hours=7))).isoformat()
        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": self.event_id,
                "name": "Future Show",
                "starts_at": starts_at,
                "return_cutoff_days": 5,
                "refund_basis_points": 8000,
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 2}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

    def tearDown(self):
        self.client.__exit__(None, None, None)
        self.temp_dir.cleanup()

    def create_order(self, names=None):
        return self.client.post(
            "/api/events/{}/orders".format(self.event_id),
            json={
                "zone_id": "floor",
                "names": names or ["Ada Lovelace"],
                "accepted_rules": True,
            },
        )

    def test_homepage_owns_checkout_and_legacy_checkout_url_returns_home(self):
        home = self.client.get("/")
        checkout = self.client.get("/checkout", follow_redirects=False)
        demo = self.client.get("/demo")

        self.assertEqual(home.status_code, 200)
        self.assertIn('id="app"', home.text)
        self.assertIn('id="event-grid"', home.text)
        self.assertEqual(checkout.status_code, 307)
        self.assertEqual(checkout.headers["location"], "/")
        self.assertEqual(demo.status_code, 200)
        self.assertIn('id="app"', demo.text)

    def test_event_directory_exposes_catalog_metadata_and_inventory_summary(self):
        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "catalog-show",
                "name": "Catalog Show",
                "artists": ["Artist One", "Artist Two"],
                "description": "A live concert.",
                "venue_name": "IMPACT Arena",
                "venue_model": "impact",
                "category": "Pop",
                "featured": True,
                "cover_image": "/assets/events/tattoo-stadium-2026/live-crowd.jpg",
                "gallery_images": ["/assets/events/tattoo-stadium-2026/stadium-stage.jpg"],
                "seat_map_image": "/assets/events/tattoo-stadium-2026/seat-map.jpg",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=40)).isoformat(),
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 4}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

        event = next(
            item for item in self.client.get("/api/events").json()
            if item["id"] == "catalog-show"
        )
        self.assertEqual(event["artists"], ["Artist One", "Artist Two"])
        self.assertEqual(event["venue_model"], "impact")
        self.assertTrue(event["featured"])
        self.assertEqual(
            event["cover_image"],
            "/assets/events/tattoo-stadium-2026/live-crowd.jpg",
        )
        self.assertEqual(
            event["gallery_images"],
            ["/assets/events/tattoo-stadium-2026/stadium-stage.jpg"],
        )
        self.assertEqual(
            event["seat_map_image"],
            "/assets/events/tattoo-stadium-2026/seat-map.jpg",
        )
        self.assertEqual(event["min_price_cents"], 250000)
        self.assertEqual(event["available_tickets"], 4)
        details = self.client.get("/api/events/catalog-show").json()["event"]
        self.assertEqual(details["gallery_images"], event["gallery_images"])
        image = self.client.get(event["seat_map_image"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["content-type"], "image/jpeg")

    def test_event_metadata_can_be_updated_without_replacing_inventory(self):
        response = self.client.patch(
            "/api/admin/events/{}".format(self.event_id),
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "artists": ["Artist One"],
                "venue_name": "IMPACT Arena",
                "venue_model": "impact",
                "featured": True,
                "gallery_images": ["/assets/events/tattoo-stadium-2026/stadium-stage.jpg"],
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

        details = self.client.get("/api/events/{}".format(self.event_id)).json()
        self.assertEqual(details["event"]["artists"], ["Artist One"])
        self.assertEqual(details["event"]["venue_name"], "IMPACT Arena")
        self.assertTrue(details["event"]["featured"])
        self.assertEqual(
            details["event"]["gallery_images"],
            ["/assets/events/tattoo-stadium-2026/stadium-stage.jpg"],
        )
        self.assertEqual(details["zones"][0]["available"], 2)

        invalid = self.client.patch(
            "/api/admin/events/{}".format(self.event_id),
            headers={"X-Admin-Token": "test-admin-token"},
            json={"venue_name": None},
        )
        self.assertEqual(invalid.status_code, 422)

    def test_event_images_reject_external_and_traversal_paths(self):
        headers = {"X-Admin-Token": "test-admin-token"}
        for invalid_path in (
            "https://example.com/image.jpg",
            "/assets/events/../secret.jpg",
            "/assets/other/image.jpg",
        ):
            response = self.client.patch(
                "/api/admin/events/{}".format(self.event_id),
                headers=headers,
                json={"cover_image": invalid_path},
            )
            self.assertEqual(response.status_code, 422, invalid_path)

    def test_existing_event_schema_is_migrated_with_safe_metadata_defaults(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        with sqlite3.connect(str(legacy_path)) as conn:
            conn.execute(
                """CREATE TABLE events (
                       id TEXT PRIMARY KEY, name TEXT NOT NULL, starts_at TEXT NOT NULL,
                       return_cutoff_days INTEGER NOT NULL,
                       refund_basis_points INTEGER NOT NULL, status TEXT NOT NULL
                   )"""
            )
            conn.execute(
                """INSERT INTO events
                   (id, name, starts_at, return_cutoff_days, refund_basis_points, status)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    "legacy-show",
                    "Legacy Show",
                    (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                    5,
                    8000,
                    "published",
                ),
            )
        client = TestClient(
            create_app(
                database_path=str(legacy_path),
                admin_token="test-admin-token",
                payment_mode="demo",
                environment="test",
            )
        )
        with client:
            event = client.get("/api/events/legacy-show").json()["event"]
        self.assertEqual(event["artists"], [])
        self.assertEqual(event["venue_model"], "arena")
        self.assertFalse(event["featured"])
        self.assertEqual(event["cover_image"], "")
        self.assertEqual(event["gallery_images"], [])
        self.assertEqual(event["seat_map_image"], "")

    def test_new_events_default_to_eighty_percent_refund(self):
        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "default-refund-policy",
                "name": "Default Refund Policy",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 1}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        event = self.client.get("/api/events/default-refund-policy").json()["event"]
        self.assertEqual(event["refund_basis_points"], 8000)

    def make_stripe_client(self, database_name="stripe.sqlite3"):
        gateway = FakeStripeGateway()
        client = TestClient(
            create_app(
                database_path=str(Path(self.temp_dir.name) / database_name),
                admin_token="test-admin-token",
                payment_mode="stripe",
                environment="staging",
                stripe_gateway=gateway,
                stripe_webhook_secret="whsec_test",
                stripe_success_url="https://tickets.example.test/?payment=success&session_id={CHECKOUT_SESSION_ID}",
                stripe_publishable_key="pk_test_example",
            )
        )
        client.__enter__()
        response = client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "stripe-show",
                "name": "Stripe Show",
                "starts_at": (
                    datetime.now(timezone.utc) + timedelta(days=20)
                ).astimezone(timezone(timedelta(hours=7))).isoformat(),
                "return_cutoff_days": 5,
                "refund_basis_points": 8000,
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 2}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        return client, gateway

    def stripe_webhook(self, client, event):
        payload = json.dumps(event, separators=(",", ":")).encode("utf-8")
        timestamp = int(datetime.now(timezone.utc).timestamp())
        signed = str(timestamp).encode("ascii") + b"." + payload
        signature = hmac.new(b"whsec_test", signed, hashlib.sha256).hexdigest()
        return client.post(
            "/api/payments/stripe/webhook",
            content=payload,
            headers={"Stripe-Signature": "t={},v1={}".format(timestamp, signature)},
        )

    def test_return_is_allowed_at_cutoff_but_rejected_after_it(self):
        order = self.create_order(["Ada Lovelace", "Grace Hopper"]).json()
        starts_at = self.client.get(
            "/api/events/{}".format(self.event_id)
        ).json()["event"]["starts_at"]
        deadline = return_deadline(starts_at, 5)

        with patch("app.utc_now", return_value=deadline):
            returned = self.client.post(
                "/api/orders/{}/tickets/{}/return".format(
                    order["order_id"], order["tickets"][0]["id"]
                ),
                headers={"Authorization": "Bearer " + order["access_token"]},
            )
        self.assertEqual(returned.status_code, 200, returned.text)
        self.assertEqual(returned.json()["refund_cents"], 200000)

        with patch("app.utc_now", return_value=deadline + timedelta(microseconds=1)):
            too_late = self.client.post(
                "/api/orders/{}/tickets/{}/return".format(
                    order["order_id"], order["tickets"][1]["id"]
                ),
                headers={"Authorization": "Bearer " + order["access_token"]},
            )
        self.assertEqual(too_late.status_code, 409)

        order_status = self.client.get(
            "/api/orders/{}".format(order["order_id"]),
            headers={"Authorization": "Bearer " + order["access_token"]},
        ).json()
        self.assertEqual(order_status["status"], "paid")
        self.assertEqual(
            [ticket["status"] for ticket in order_status["tickets"]].count("returned"),
            1,
        )

    def test_purchase_and_return_restore_inventory_once(self):
        purchase = self.create_order()
        self.assertEqual(purchase.status_code, 201, purchase.text)
        order = purchase.json()
        self.assertEqual(order["mode"], "demo")
        self.assertEqual(order["total_cents"], 250000)

        zone = self.client.get("/api/events/{}".format(self.event_id)).json()["zones"][0]
        self.assertEqual(zone["available"], 1)

        returned = self.client.post(
            "/api/orders/{}/tickets/{}/return".format(order["order_id"], order["tickets"][0]["id"]),
            headers={"Authorization": "Bearer " + order["access_token"]},
        )
        self.assertEqual(returned.status_code, 200, returned.text)
        self.assertEqual(returned.json()["refund_cents"], 200000)
        order_status = self.client.get(
            "/api/orders/{}".format(order["order_id"]),
            headers={"Authorization": "Bearer " + order["access_token"]},
        ).json()["status"]
        self.assertEqual(order_status, "refunded")

        repeated = self.client.post(
            "/api/orders/{}/tickets/{}/return".format(order["order_id"], order["tickets"][0]["id"]),
            headers={"Authorization": "Bearer " + order["access_token"]},
        )
        self.assertEqual(repeated.status_code, 409)
        zone = self.client.get("/api/events/{}".format(self.event_id)).json()["zones"][0]
        self.assertEqual(zone["available"], 2)

    def test_return_is_rejected_after_local_calendar_cutoff(self):
        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "cutoff-passed",
                "name": "Cutoff Passed",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=4)).isoformat(),
                "return_cutoff_days": 5,
                "refund_basis_points": 8000,
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 1}
                ],
            },
        )
        self.assertEqual(response.status_code, 201)
        purchase = self.client.post(
            "/api/events/cutoff-passed/orders",
            json={"zone_id": "floor", "names": ["Ada Lovelace"], "accepted_rules": True},
        ).json()
        returned = self.client.post(
            "/api/orders/{}/tickets/{}/return".format(
                purchase["order_id"], purchase["tickets"][0]["id"]
            ),
            headers={"Authorization": "Bearer " + purchase["access_token"]},
        )
        self.assertEqual(returned.status_code, 409)

    def test_order_access_token_is_required(self):
        order = self.create_order().json()
        response = self.client.get("/api/orders/{}".format(order["order_id"]))
        self.assertEqual(response.status_code, 401)

        response = self.client.get(
            "/api/orders/{}".format(order["order_id"]),
            headers={"Authorization": "Bearer wrong-token"},
        )
        self.assertEqual(response.status_code, 404)

    def test_inventory_cannot_be_oversold(self):
        self.assertEqual(self.create_order(["One Person", "Two Person"]).status_code, 201)
        response = self.create_order()
        self.assertEqual(response.status_code, 409)

    def test_concurrent_orders_cannot_oversell_the_last_ticket(self):
        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "last-ticket-show",
                "name": "Last Ticket Show",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                "zones": [
                    {"id": "floor", "name": "Floor", "price_cents": 250000, "capacity": 1}
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)

        barrier = threading.Barrier(2)

        def place_order(name):
            barrier.wait(timeout=5)
            return self.client.post(
                "/api/events/last-ticket-show/orders",
                json={
                    "zone_id": "floor",
                    "names": [name],
                    "accepted_rules": True,
                },
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(place_order, ["Ada Lovelace", "Grace Hopper"])
            )

        self.assertCountEqual(
            [response.status_code for response in responses],
            [201, 409],
        )
        available = self.client.get(
            "/api/events/last-ticket-show"
        ).json()["zones"][0]["available"]
        self.assertEqual(available, 0)

    def test_order_input_validation_rejects_invalid_attendees_without_reserving_stock(self):
        for names in (["Ada"], ["One Person"] * 5, ["   "]):
            with self.subTest(names=names):
                response = self.client.post(
                    "/api/events/{}/orders".format(self.event_id),
                    json={
                        "zone_id": "floor",
                        "names": names,
                        "accepted_rules": True,
                    },
                )
                self.assertEqual(response.status_code, 422)

        available = self.client.get(
            "/api/events/{}".format(self.event_id)
        ).json()["zones"][0]["available"]
        self.assertEqual(available, 2)

    def test_rules_and_admin_auth_are_enforced(self):
        response = self.client.post(
            "/api/events/{}/orders".format(self.event_id),
            json={"zone_id": "floor", "names": ["Ada Lovelace"], "accepted_rules": False},
        )
        self.assertEqual(response.status_code, 422)

        response = self.client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "wrong-token"},
            json={
                "id": "another-show",
                "name": "Another Show",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(),
                "zones": [{"id": "a", "name": "A", "price_cents": 100, "capacity": 1}],
            },
        )
        self.assertEqual(response.status_code, 401)

    def test_checkout_is_disabled_when_payment_is_not_configured(self):
        other = TestClient(
            create_app(
                database_path=str(Path(self.temp_dir.name) / "disabled.sqlite3"),
                admin_token="test-admin-token",
                payment_mode="disabled",
                environment="test",
            )
        )
        with other:
            response = other.post(
                "/api/events/{}/orders".format(self.event_id),
                json={
                    "zone_id": "floor",
                    "names": ["Ada Lovelace"],
                    "accepted_rules": True,
                },
            )
        self.assertEqual(response.status_code, 503)

    def test_production_rejects_demo_payment_mode(self):
        with self.assertRaises(RuntimeError):
            create_app(
                database_path=str(Path(self.temp_dir.name) / "production.sqlite3"),
                admin_token="test-admin-token",
                payment_mode="demo",
                environment="production",
            )

    def test_stripe_checkout_reserves_inventory_and_waits_for_signed_webhook(self):
        client, gateway = self.make_stripe_client()
        self.addCleanup(client.__exit__, None, None, None)
        idempotency_key = secrets.token_urlsafe(32)
        request = {
            "zone_id": "floor",
            "names": ["Ada Lovelace"],
            "accepted_rules": True,
            "payment_method": "promptpay",
            "customer_email": "ada@example.com",
        }
        response = client.post(
            "/api/events/stripe-show/orders",
            json=request,
            headers={"Idempotency-Key": idempotency_key},
        )
        self.assertEqual(response.status_code, 201, response.text)
        checkout = response.json()
        self.assertEqual(checkout["status"], "pending_payment")
        self.assertEqual(checkout["publishable_key"], "pk_test_example")
        self.assertIn("secret", checkout["checkout_client_secret"])
        self.assertEqual(gateway.checkout_calls[0]["payment_method"], "promptpay")
        self.assertEqual(client.get("/api/events/stripe-show").json()["zones"][0]["available"], 1)

        repeated = client.post(
            "/api/events/stripe-show/orders",
            json=request,
            headers={"Idempotency-Key": idempotency_key},
        )
        self.assertEqual(repeated.status_code, 201)
        self.assertEqual(repeated.json()["checkout_id"], checkout["checkout_id"])
        self.assertEqual(len(gateway.checkout_calls), 1)
        self.assertEqual(gateway.retrieve_calls, [checkout["session_id"]])

        mismatched_request = dict(request)
        mismatched_request["names"] = ["Grace Hopper"]
        conflict = client.post(
            "/api/events/stripe-show/orders",
            json=mismatched_request,
            headers={"Idempotency-Key": idempotency_key},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(len(gateway.checkout_calls), 1)
        self.assertEqual(client.get("/api/events/stripe-show").json()["zones"][0]["available"], 1)

        session = {
            "id": "cs_test_" + checkout["checkout_id"],
            "object": "checkout.session",
            "mode": "payment",
            "currency": "thb",
            "amount_total": 250000,
            "payment_status": "paid",
            "payment_intent": "pi_test_123",
            "metadata": {"checkout_id": checkout["checkout_id"]},
        }
        event = {
            "id": "evt_test_paid",
            "type": "checkout.session.completed",
            "data": {"object": session},
        }
        self.assertEqual(self.stripe_webhook(client, event).status_code, 200)
        result = client.get(
            "/api/checkouts/by-session/{}".format(session["id"]),
            headers={"Authorization": "Bearer " + idempotency_key},
        )
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "paid")
        self.assertEqual(len(result.json()["tickets"]), 1)

        self.assertEqual(self.stripe_webhook(client, event).status_code, 200)
        self.assertEqual(len(client.get("/api/checkouts/by-session/{}".format(session["id"]),
                                        headers={"Authorization": "Bearer " + idempotency_key}).json()["tickets"]), 1)

    def test_card_checkout_returns_embedded_session_details(self):
        client, gateway = self.make_stripe_client("card.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        response = client.post(
            "/api/events/stripe-show/orders",
            json={
                "zone_id": "floor",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "card",
                "customer_email": "ada@example.com",
            },
            headers={"Idempotency-Key": secrets.token_urlsafe(32)},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(gateway.checkout_calls[0]["payment_method"], "card")
        self.assertIn("checkout_client_secret", response.json())
        self.assertTrue(response.json()["session_id"].startswith("cs_test_"))

    def test_promptpay_amount_limits_are_checked_before_reserving_stock(self):
        client, gateway = self.make_stripe_client("limits.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        client.post(
            "/api/admin/events",
            headers={"X-Admin-Token": "test-admin-token"},
            json={
                "id": "small-amount",
                "name": "Small Amount",
                "starts_at": (datetime.now(timezone.utc) + timedelta(days=20)).isoformat(),
                "zones": [
                    {"id": "low", "name": "Low", "price_cents": 999, "capacity": 1}
                ],
            },
        )
        response = client.post(
            "/api/events/small-amount/orders",
            json={
                "zone_id": "low",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "promptpay",
                "customer_email": "ada@example.com",
            },
            headers={"Idempotency-Key": secrets.token_urlsafe(32)},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(client.get("/api/events/small-amount").json()["zones"][0]["available"], 1)
        self.assertEqual(gateway.checkout_calls, [])

    def test_stripe_checkout_rejects_invalid_receipt_email_without_reserving_stock(self):
        client, gateway = self.make_stripe_client("invalid-email.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        response = client.post(
            "/api/events/stripe-show/orders",
            json={
                "zone_id": "floor",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "card",
                "customer_email": "not-an-email",
            },
            headers={"Idempotency-Key": secrets.token_urlsafe(32)},
        )
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            client.get("/api/events/stripe-show").json()["zones"][0]["available"],
            2,
        )
        self.assertEqual(gateway.checkout_calls, [])

    def test_failed_or_expired_checkout_releases_reserved_inventory(self):
        cases = (
            ("checkout.session.async_payment_failed", "failed"),
            ("checkout.session.expired", "expired"),
        )
        for index, (event_type, expected_status) in enumerate(cases):
            with self.subTest(event_type=event_type):
                client, _ = self.make_stripe_client(
                    "checkout-terminal-{}.sqlite3".format(index)
                )
                self.addCleanup(client.__exit__, None, None, None)
                access_token = secrets.token_urlsafe(32)
                checkout_response = client.post(
                    "/api/events/stripe-show/orders",
                    json={
                        "zone_id": "floor",
                        "names": ["Ada Lovelace"],
                        "accepted_rules": True,
                        "payment_method": "promptpay",
                        "customer_email": "ada@example.com",
                    },
                    headers={"Idempotency-Key": access_token},
                )
                self.assertEqual(checkout_response.status_code, 201, checkout_response.text)
                checkout = checkout_response.json()
                self.assertEqual(
                    client.get("/api/events/stripe-show").json()["zones"][0]["available"],
                    1,
                )

                event = {
                    "id": "evt_terminal_{}".format(index),
                    "type": event_type,
                    "data": {
                        "object": {
                            "id": checkout["session_id"],
                            "metadata": {"checkout_id": checkout["checkout_id"]},
                        }
                    },
                }
                webhook = self.stripe_webhook(client, event)
                self.assertEqual(webhook.status_code, 200, webhook.text)
                self.assertEqual(
                    client.get("/api/events/stripe-show").json()["zones"][0]["available"],
                    2,
                )
                status_response = client.get(
                    "/api/checkouts/by-session/{}".format(checkout["session_id"]),
                    headers={"Authorization": "Bearer " + access_token},
                )
                self.assertEqual(status_response.json()["status"], expected_status)

    def test_promptpay_refund_restock_happens_only_after_refund_webhook(self):
        client, gateway = self.make_stripe_client("refund.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        idempotency_key = secrets.token_urlsafe(32)
        checkout = client.post(
            "/api/events/stripe-show/orders",
            json={
                "zone_id": "floor",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "promptpay",
                "customer_email": "ada@example.com",
            },
            headers={"Idempotency-Key": idempotency_key},
        ).json()
        session_id = "cs_test_" + checkout["checkout_id"]
        event = {
            "id": "evt_refund_paid",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": session_id,
                    "mode": "payment",
                    "currency": "thb",
                    "amount_total": 250000,
                    "payment_status": "paid",
                    "payment_intent": "pi_test_refund",
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                }
            },
        }
        self.assertEqual(self.stripe_webhook(client, event).status_code, 200)
        order = client.get(
            "/api/checkouts/by-session/{}".format(session_id),
            headers={"Authorization": "Bearer " + idempotency_key},
        ).json()
        ticket_id = order["tickets"][0]["id"]
        response = client.post(
            "/api/orders/{}/tickets/{}/return".format(checkout["checkout_id"], ticket_id),
            headers={"Authorization": "Bearer " + idempotency_key},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["status"], "refund_pending")
        self.assertEqual(gateway.refund_calls[0]["amount_cents"], 200000)
        self.assertEqual(client.get("/api/events/stripe-show").json()["zones"][0]["available"], 1)

        refund_id = "re_test_" + gateway.refund_calls[0]["return_id"]
        refund_event = {
            "id": "evt_refund_complete",
            "type": "refund.updated",
            "data": {
                "object": {
                    "id": refund_id,
                    "status": "succeeded",
                    "amount": 200000,
                    "payment_intent": "pi_test_refund",
                    "metadata": {"return_id": gateway.refund_calls[0]["return_id"]},
                }
            },
        }
        self.assertEqual(self.stripe_webhook(client, refund_event).status_code, 200)
        self.assertEqual(client.get("/api/events/stripe-show").json()["zones"][0]["available"], 2)

    def test_async_payment_success_issues_tickets_after_paid_webhook(self):
        client, _ = self.make_stripe_client("async-success.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        access_token = secrets.token_urlsafe(32)
        checkout_response = client.post(
            "/api/events/stripe-show/orders",
            json={
                "zone_id": "floor",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "promptpay",
                "customer_email": "ada@example.com",
            },
            headers={"Idempotency-Key": access_token},
        )
        self.assertEqual(checkout_response.status_code, 201, checkout_response.text)
        checkout = checkout_response.json()
        event = {
            "id": "evt_async_paid",
            "type": "checkout.session.async_payment_succeeded",
            "data": {
                "object": {
                    "id": checkout["session_id"],
                    "mode": "payment",
                    "currency": "thb",
                    "amount_total": 250000,
                    "payment_status": "paid",
                    "payment_intent": "pi_test_async_paid",
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                }
            },
        }
        webhook = self.stripe_webhook(client, event)
        self.assertEqual(webhook.status_code, 200, webhook.text)

        order = client.get(
            "/api/checkouts/by-session/{}".format(checkout["session_id"]),
            headers={"Authorization": "Bearer " + access_token},
        ).json()
        self.assertEqual(order["status"], "paid")
        self.assertEqual(len(order["tickets"]), 1)
        self.assertEqual(order["tickets"][0]["attendee_name"], "Ada Lovelace")

    def test_stripe_webhook_amount_and_currency_must_match_reserved_checkout(self):
        cases = (
            ("amount", 249999, "thb"),
            ("currency", 250000, "usd"),
        )
        for label, amount_total, currency in cases:
            with self.subTest(mismatch=label):
                client, _ = self.make_stripe_client(
                    "webhook-mismatch-{}.sqlite3".format(label)
                )
                self.addCleanup(client.__exit__, None, None, None)
                access_token = secrets.token_urlsafe(32)
                checkout_response = client.post(
                    "/api/events/stripe-show/orders",
                    json={
                        "zone_id": "floor",
                        "names": ["Ada Lovelace"],
                        "accepted_rules": True,
                        "payment_method": "card",
                        "customer_email": "ada@example.com",
                    },
                    headers={"Idempotency-Key": access_token},
                )
                self.assertEqual(checkout_response.status_code, 201)
                checkout = checkout_response.json()
                event = {
                    "id": "evt_mismatch_{}".format(label),
                    "type": "checkout.session.completed",
                    "data": {
                        "object": {
                            "id": checkout["session_id"],
                            "mode": "payment",
                            "currency": currency,
                            "amount_total": amount_total,
                            "payment_status": "paid",
                            "payment_intent": "pi_test_mismatch",
                            "metadata": {"checkout_id": checkout["checkout_id"]},
                        }
                    },
                }
                webhook = self.stripe_webhook(client, event)
                self.assertEqual(webhook.status_code, 400)
                checkout_status = client.get(
                    "/api/checkouts/by-session/{}".format(checkout["session_id"]),
                    headers={"Authorization": "Bearer " + access_token},
                )
                self.assertEqual(checkout_status.json()["status"], "pending")
                self.assertEqual(
                    client.get("/api/events/stripe-show").json()["zones"][0]["available"],
                    1,
                )
                self.assertEqual(
                    client.get(
                        "/api/orders/{}".format(checkout["checkout_id"]),
                        headers={"Authorization": "Bearer " + access_token},
                    ).status_code,
                    404,
                )

    def test_failed_stripe_refund_keeps_ticket_active_and_inventory_reserved(self):
        client, gateway = self.make_stripe_client("failed-refund.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        access_token = secrets.token_urlsafe(32)
        checkout_response = client.post(
            "/api/events/stripe-show/orders",
            json={
                "zone_id": "floor",
                "names": ["Ada Lovelace"],
                "accepted_rules": True,
                "payment_method": "card",
                "customer_email": "ada@example.com",
            },
            headers={"Idempotency-Key": access_token},
        )
        self.assertEqual(checkout_response.status_code, 201, checkout_response.text)
        checkout = checkout_response.json()
        paid_event = {
            "id": "evt_paid_before_failed_refund",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": checkout["session_id"],
                    "mode": "payment",
                    "currency": "thb",
                    "amount_total": 250000,
                    "payment_status": "paid",
                    "payment_intent": "pi_test_failed_refund",
                    "metadata": {"checkout_id": checkout["checkout_id"]},
                }
            },
        }
        self.assertEqual(self.stripe_webhook(client, paid_event).status_code, 200)

        order = client.get(
            "/api/orders/{}".format(checkout["checkout_id"]),
            headers={"Authorization": "Bearer " + access_token},
        ).json()
        ticket_id = order["tickets"][0]["id"]
        returned = client.post(
            "/api/orders/{}/tickets/{}/return".format(
                checkout["checkout_id"], ticket_id
            ),
            headers={"Authorization": "Bearer " + access_token},
        )
        self.assertEqual(returned.status_code, 200, returned.text)
        self.assertEqual(returned.json()["status"], "refund_pending")

        refund = gateway.refund_calls[0]
        failed_refund_event = {
            "id": "evt_refund_failed",
            "type": "refund.failed",
            "data": {
                "object": {
                    "id": "re_test_failed",
                    "status": "failed",
                    "amount": refund["amount_cents"],
                    "payment_intent": refund["payment_intent_id"],
                    "metadata": {"return_id": refund["return_id"]},
                }
            },
        }
        webhook = self.stripe_webhook(client, failed_refund_event)
        self.assertEqual(webhook.status_code, 200, webhook.text)

        current_order = client.get(
            "/api/orders/{}".format(checkout["checkout_id"]),
            headers={"Authorization": "Bearer " + access_token},
        ).json()
        self.assertEqual(current_order["status"], "paid")
        self.assertEqual(current_order["tickets"][0]["status"], "active")
        self.assertEqual(
            client.get("/api/events/stripe-show").json()["zones"][0]["available"],
            1,
        )

    def test_invalid_stripe_signature_is_rejected(self):
        client, _ = self.make_stripe_client("invalid-signature.sqlite3")
        self.addCleanup(client.__exit__, None, None, None)
        response = client.post(
            "/api/payments/stripe/webhook",
            content=b'{"id":"evt_forged","type":"checkout.session.completed","data":{"object":{}}}',
            headers={"Stripe-Signature": "t=1,v1=invalid"},
        )
        self.assertEqual(response.status_code, 400)

    def test_production_stripe_mode_is_blocked_until_release_gates_are_complete(self):
        with self.assertRaises(RuntimeError):
            create_app(
                database_path=str(Path(self.temp_dir.name) / "live.sqlite3"),
                payment_mode="stripe",
                environment="production",
                stripe_gateway=FakeStripeGateway(),
                stripe_webhook_secret="whsec_test",
                stripe_success_url="https://tickets.example.test/?session_id={CHECKOUT_SESSION_ID}",
                stripe_publishable_key="pk_test_example",
            )

    def test_stripe_gateway_creates_embedded_checkout_and_idempotent_refunds(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/checkout/sessions"):
                return httpx.Response(
                    200,
                    json={
                        "id": "cs_test_123",
                        "client_secret": "cs_test_123_secret_test",
                    },
                )
            if request.method == "GET" and "/checkout/sessions/" in request.url.path:
                return httpx.Response(
                    200,
                    json={"id": "cs_test_123", "client_secret": "cs_test_123_secret_test"},
                )
            return httpx.Response(
                200,
                json={
                    "id": "re_test_123",
                    "status": "pending",
                    "amount": 150000,
                    "payment_intent": "pi_test_123",
                    "metadata": {"return_id": "return-123"},
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        gateway = StripeGateway("sk_test_example", client, "https://stripe.test/v1")
        session = gateway.create_checkout_session(
            checkout_id="checkout-123",
            event_name="Show",
            zone_name="Floor",
            quantity=1,
            amount_cents=250000,
            payment_method="promptpay",
            customer_email="buyer@example.com",
            return_url="https://tickets.example.test/?payment=success&session_id={CHECKOUT_SESSION_ID}",
            expires_at=1_900_000_000,
        )
        self.assertEqual(session["session_id"], "cs_test_123")
        self.assertEqual(session["client_secret"], "cs_test_123_secret_test")
        self.assertEqual(
            gateway.retrieve_checkout_session("cs_test_123")["client_secret"],
            "cs_test_123_secret_test",
        )
        checkout_fields = parse_qs(requests[0].content.decode("ascii"))
        self.assertEqual(checkout_fields["ui_mode"], ["embedded_page"])
        self.assertEqual(checkout_fields["redirect_on_completion"], ["if_required"])
        self.assertEqual(
            checkout_fields["return_url"],
            ["https://tickets.example.test/?payment=success&session_id={CHECKOUT_SESSION_ID}"],
        )
        self.assertEqual(checkout_fields["payment_method_types[0]"], ["promptpay"])
        self.assertEqual(checkout_fields["line_items[0][price_data][currency]"], ["thb"])
        self.assertEqual(checkout_fields["line_items[0][price_data][unit_amount]"], ["250000"])
        self.assertEqual(checkout_fields["customer_email"], ["buyer@example.com"])
        self.assertTrue(requests[0].headers["Idempotency-Key"].startswith("checkout-"))
        self.assertEqual(requests[1].method, "GET")

        gateway.create_refund("pi_test_123", 150000, "return-123")
        refund_fields = parse_qs(requests[2].content.decode("ascii"))
        self.assertEqual(refund_fields["payment_intent"], ["pi_test_123"])
        self.assertEqual(refund_fields["amount"], ["150000"])
        self.assertEqual(refund_fields["metadata[return_id]"], ["return-123"])
        self.assertEqual(requests[2].headers["Idempotency-Key"], "refund-return-123")
        client.close()

    def test_stripe_webhook_signature_rejects_stale_and_modified_payloads(self):
        payload = b'{"id":"evt_valid","type":"test.event","data":{"object":{}}}'
        timestamp = 2_000_000_000
        signature = hmac.new(
            b"whsec_test",
            str(timestamp).encode("ascii") + b"." + payload,
            hashlib.sha256,
        ).hexdigest()
        header = "t={},v1={}".format(timestamp, signature)
        event = verify_stripe_webhook(
            payload, header, "whsec_test", now=timestamp, tolerance_seconds=300
        )
        self.assertEqual(event["id"], "evt_valid")
        with self.assertRaises(ValueError):
            verify_stripe_webhook(
                payload, header, "whsec_test", now=timestamp + 301, tolerance_seconds=300
            )
        with self.assertRaises(ValueError):
            verify_stripe_webhook(
                payload + b" ", header, "whsec_test", now=timestamp, tolerance_seconds=300
            )


if __name__ == "__main__":
    unittest.main()
