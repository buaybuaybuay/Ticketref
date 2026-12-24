import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright


BACKEND_DIR = Path(__file__).parent
EVENT_ID = "automation-test-show"
EVENT_NAME = "TicketR Automation Test Concert"


class TicketUiAutomationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.base_url = None
        cls.server = None
        cls.playwright = None
        cls.browser = None

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.base_url = "http://127.0.0.1:{}".format(port)

        env = os.environ.copy()
        env.update(
            {
                "APP_ENV": "test",
                "TICKET_ADMIN_TOKEN": "automation-test-admin-token",
                "TICKET_DB_PATH": str(Path(cls.temp_dir.name) / "automation.sqlite3"),
                "TICKET_PAYMENT_MODE": "demo",
            }
        )
        cls.server = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=str(BACKEND_DIR),
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        try:
            cls._wait_for_server()
            cls._create_event()
            cls.playwright = sync_playwright().start()
            cls.browser = cls.playwright.chromium.launch(headless=True)
        except Exception:
            cls._stop_server()
            cls.temp_dir.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        if cls.browser:
            cls.browser.close()
        if cls.playwright:
            cls.playwright.stop()
        cls._stop_server()
        cls.temp_dir.cleanup()

    @classmethod
    def _wait_for_server(cls):
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if cls.server.poll() is not None:
                raise RuntimeError("The test API server exited before becoming ready.")
            try:
                response = httpx.get(cls.base_url + "/health", timeout=1)
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                time.sleep(0.1)
        raise RuntimeError("The test API server did not become ready within 20 seconds.")

    @classmethod
    def _create_event(cls):
        response = httpx.post(
            cls.base_url + "/api/admin/events",
            headers={"X-Admin-Token": "automation-test-admin-token"},
            json={
                "id": EVENT_ID,
                "name": EVENT_NAME,
                "artists": ["Automation Test Artist"],
                "venue_name": "Test Arena",
                "venue_model": "arena",
                "category": "Test",
                "starts_at": (
                    datetime.now(timezone.utc) + timedelta(days=180)
                ).isoformat(),
                "return_cutoff_days": 5,
                "refund_basis_points": 8000,
                "zones": [
                    {
                        "id": "floor",
                        "name": "Standing Floor",
                        "price_cents": 150000,
                        "capacity": 5,
                    }
                ],
            },
            timeout=5,
        )
        if response.status_code != 201:
            raise RuntimeError("Could not create the UI automation event: " + response.text)

    @classmethod
    def _stop_server(cls):
        if cls.server and cls.server.poll() is None:
            cls.server.terminate()
            try:
                cls.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                cls.server.kill()
                cls.server.wait(timeout=5)

    def setUp(self):
        self.context = self.browser.new_context()
        self.page = self.context.new_page()
        self.page_errors = []
        self.page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        self.page.goto(
            "{}/#/events/{}".format(self.base_url, EVENT_ID),
            wait_until="domcontentloaded",
        )
        expect(self.page.get_by_role("heading", name=EVENT_NAME)).to_be_visible()

    def tearDown(self):
        try:
            artifacts_dir = os.environ.get("TICKET_TEST_ARTIFACTS_DIR")
            if artifacts_dir:
                self._capture_screenshot(self._testMethodName)
        finally:
            self.context.close()

    def _capture_screenshot(self, name):
        artifacts_dir = os.environ.get("TICKET_TEST_ARTIFACTS_DIR")
        if not artifacts_dir:
            return
        screenshot_dir = Path(artifacts_dir) / "ui"
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        self.page.screenshot(
            path=str(screenshot_dir / "{}.png".format(name)),
            full_page=True,
        )

    def test_policy_popup_keeps_user_on_the_event_page(self):
        detail_url = self.page.url
        self.page.locator('[data-zone="floor"]').click()
        self.page.get_by_role("button", name="รายละเอียดนโยบาย").click()

        dialog = self.page.get_by_role("dialog", name="นโยบายบัตร")
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text(EVENT_NAME)
        expect(dialog).to_contain_text("คืนเงิน 80%")
        expect(dialog).to_contain_text("5 วันก่อนวันแสดง")
        expect(dialog).to_contain_text("เงินอีก 20%")
        self.assertEqual(self.page.url, detail_url)
        self._capture_screenshot("ticket-policy-dialog")

        self.page.get_by_role("button", name="ปิดนโยบายบัตร").click()
        expect(dialog).not_to_be_visible()
        expect(self.page.get_by_role("heading", name=EVENT_NAME)).to_be_visible()
        self.assertEqual(self.page.url, detail_url)

        self.page.get_by_role("button", name="รายละเอียดนโยบาย").click()
        expect(dialog).to_be_visible()
        self.page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()
        expect(self.page.get_by_role("heading", name=EVENT_NAME)).to_be_visible()
        self.assertEqual(self.page.url, detail_url)

    def test_valid_ticket_selection_opens_payment_popup(self):
        self.page.locator('[data-zone="floor"]').click()
        self.page.get_by_label("ชื่อ-นามสกุลผู้เข้างาน 1").fill("Ada Lovelace")
        self.page.get_by_role("checkbox").check()
        self.page.get_by_role("button", name="ซื้อบัตร").click()

        dialog = self.page.get_by_role("dialog", name="ชำระเงิน")
        expect(dialog).to_be_visible()
        expect(self.page.locator("#paymentEvent")).to_contain_text(EVENT_NAME)
        expect(self.page.locator("#paymentEvent")).to_contain_text("Standing Floor")
        self.assertIn("/#/events/{}".format(EVENT_ID), self.page.url)

    def test_purchase_requires_full_attendee_name_and_policy_acceptance(self):
        self.page.locator('[data-zone="floor"]').click()
        self.page.get_by_role("button", name="ซื้อบัตร").click()
        expect(self.page.locator("#buy-message")).to_contain_text(
            "กรอกชื่อและนามสกุลให้ครบ"
        )
        expect(self.page.get_by_role("dialog", name="ชำระเงิน")).not_to_be_visible()

        attendee_name = self.page.get_by_label("ชื่อ-นามสกุลผู้เข้างาน 1")
        attendee_name.fill("Ada")
        self.page.get_by_role("button", name="ซื้อบัตร").click()
        expect(self.page.locator("#buy-message")).to_contain_text(
            "กรอกชื่อและนามสกุลให้ครบ"
        )

        attendee_name.fill("Ada Lovelace")
        self.page.get_by_role("button", name="ซื้อบัตร").click()
        expect(self.page.locator("#buy-message")).to_contain_text(
            "กรุณายอมรับข้อกำหนดของผู้จัดก่อน"
        )
        expect(self.page.get_by_role("dialog", name="ชำระเงิน")).not_to_be_visible()

        self.page.get_by_role("checkbox").check()
        self.page.get_by_role("button", name="ซื้อบัตร").click()
        dialog = self.page.get_by_role("dialog", name="ชำระเงิน")
        expect(dialog).to_be_visible()
        self._capture_screenshot("purchase-validation-dialog")

    def test_quantity_controls_update_attendees_total_and_maximum(self):
        self.page.locator('[data-zone="floor"]').click()
        increase = self.page.get_by_role("button", name="เพิ่มจำนวนบัตร")
        for _ in range(3):
            increase.click()

        expect(self.page.locator("#quantity-value")).to_have_text("4")
        self.assertEqual(
            self.page.locator("#attendee-fields input").count(),
            4,
        )
        expect(self.page.locator("#checkout-total")).to_contain_text("6,000")
        expect(increase).to_be_disabled()

        self.page.get_by_role("button", name="ลดจำนวนบัตร").click()
        expect(self.page.locator("#quantity-value")).to_have_text("3")
        self.assertEqual(
            self.page.locator("#attendee-fields input").count(),
            3,
        )
        expect(self.page.locator("#checkout-total")).to_contain_text("4,500")

    def test_mobile_event_page_keeps_purchase_controls_visible_without_horizontal_overflow(self):
        self.page.set_viewport_size({"width": 390, "height": 844})
        self.page.locator('[data-zone="floor"]').click()
        expect(self.page.get_by_label("ชื่อ-นามสกุลผู้เข้างาน 1")).to_be_visible()
        expect(self.page.get_by_role("button", name="ซื้อบัตร")).to_be_visible()
        document_width = self.page.evaluate(
            "document.documentElement.scrollWidth"
        )
        viewport_width = self.page.evaluate("window.innerWidth")
        self.assertLessEqual(document_width, viewport_width)

    def test_demo_checkout_completes_and_displays_ticket_without_charging(self):
        self.page.locator('[data-zone="floor"]').click()
        self.page.get_by_label("ชื่อ-นามสกุลผู้เข้างาน 1").fill("Ada Lovelace")
        self.page.get_by_role("checkbox").check()
        self.page.get_by_role("button", name="ซื้อบัตร").click()

        dialog = self.page.get_by_role("dialog", name="ชำระเงิน")
        expect(dialog).to_be_visible()
        self.page.get_by_label("อีเมลสำหรับใบเสร็จและแจ้งสถานะ").fill(
            "ada@example.com"
        )
        self.page.get_by_role("radio", name="บัตรเครดิต/เดบิต").check()
        self.page.get_by_role("button", name="ดำเนินการชำระเงิน").click()

        expect(self.page.locator("#paymentResultTitle")).to_have_text(
            "สร้างรายการเดโมแล้ว"
        )
        expect(self.page.locator("#paymentResultText")).to_contain_text(
            "ไม่มีการตัดเงินจริง"
        )
        expect(self.page.locator("#paymentTicketList")).to_contain_text(
            "Ada Lovelace"
        )
        self.assertEqual(self.page_errors, [])
        self._capture_screenshot("demo-checkout-success")

    def test_invalid_receipt_email_blocks_demo_order_submission(self):
        order_requests = []
        self.page.on(
            "request",
            lambda request: order_requests.append(request.url)
            if request.method == "POST" and "/orders" in request.url
            else None,
        )
        self.page.locator('[data-zone="floor"]').click()
        self.page.get_by_label("ชื่อ-นามสกุลผู้เข้างาน 1").fill("Ada Lovelace")
        self.page.get_by_role("checkbox").check()
        self.page.get_by_role("button", name="ซื้อบัตร").click()
        self.page.get_by_label("อีเมลสำหรับใบเสร็จและแจ้งสถานะ").fill("not-an-email")
        self.page.get_by_role("button", name="ดำเนินการชำระเงิน").click()

        email_input = self.page.get_by_label("อีเมลสำหรับใบเสร็จและแจ้งสถานะ")
        self.assertFalse(email_input.evaluate("(input) => input.checkValidity()"))
        expect(self.page.locator("#paymentResult")).to_be_hidden()
        self.assertEqual(order_requests, [])


if __name__ == "__main__":
    unittest.main()
