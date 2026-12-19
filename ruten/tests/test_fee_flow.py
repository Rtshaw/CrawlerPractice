import configparser
import unittest
import fee
from decimal import Decimal
from unittest.mock import patch

from selenium.common.exceptions import NoSuchElementException, TimeoutException

from fee import PaymentFlowError, Ruten
from otp_client import OTPEvent


class FakeElement:
    def __init__(
        self,
        on_click=None,
        *,
        text="",
        attributes=None,
        selected=False,
        displayed=True,
        enabled=True,
    ):
        self.value = ""
        self.clicked = False
        self.on_click = on_click
        self.text = text
        self.attributes = dict(attributes or {})
        self.selected = selected
        self.displayed = displayed
        self.enabled = enabled

    def is_displayed(self):
        return self.displayed

    def is_enabled(self):
        return self.enabled

    def clear(self):
        self.value = ""

    def send_keys(self, value):
        self.value += str(value)

    def get_attribute(self, name):
        if name == "value" and name not in self.attributes:
            return self.value
        return self.attributes.get(name)

    def is_selected(self):
        return self.selected

    def click(self):
        self.clicked = True
        if self.attributes.get("type") == "radio":
            self.selected = True
        if self.on_click:
            self.on_click()


class SwitchTo:
    def __init__(self, driver):
        self.driver = driver

    def window(self, handle):
        self.driver.current_window_handle = handle
        self.default_content()

    def default_content(self):
        self.driver.stack = []
        self.driver.node = self.driver.windows[self.driver.current_window_handle]

    def frame(self, frame):
        self.driver.stack.append(self.driver.node)
        self.driver.node = frame

    def parent_frame(self):
        self.driver.node = self.driver.stack.pop()


class FakeChallengeDriver:
    def __init__(self):
        self.otp = FakeElement()
        self.submit = FakeElement(on_click=self.finish)
        nested = {"frames": [], "otp": self.otp, "submit": self.submit}
        outer = {"frames": [nested]}
        self.windows = {
            "main": {"frames": []},
            "challenge": {"frames": [outer]},
        }
        self.current_window_handle = "main"
        self.window_handles = ["main", "challenge"]
        self.node = self.windows["main"]
        self.stack = []
        self.switch_to = SwitchTo(self)
        self.current_url = "https://bank.example/3ds"
        self.page_source = "3-D Secure"

    def find_elements(self, by, value):
        if value == "iframe,frame":
            return self.node.get("frames", [])
        if value == "input[autocomplete='one-time-code']" and "otp" in self.node:
            return [self.node["otp"]]
        if value == "button[id*='verify' i]" and "submit" in self.node:
            return [self.node["submit"]]
        return []

    def find_element(self, by, value):
        if value == "body":
            return FakeElement(text=self.page_source)
        elements = self.find_elements(by, value)
        if len(elements) != 1:
            raise AssertionError(f"expected one element for {value}, got {len(elements)}")
        return elements[0]

    def finish(self):
        self.current_url = "https://point.ruten.com.tw/payment/result"
        self.page_source = "付款成功"
        self.windows["challenge"] = {"frames": []}
        self.node = self.windows["challenge"]
        self.stack = []


class FakeOTPClient:
    calls = []

    def __init__(self, server_url, token):
        self.server_url = server_url
        self.token = token

    def get_server_time(self):
        return 12000.0

    def wait_for_code(self, *, not_before, timeout_seconds):
        self.calls.append((self.server_url, self.token, not_before, timeout_seconds))
        return "864209"


class FakeEsunDriver:
    def __init__(self):
        self.stage = "method"
        self.current_url = "https://acs.esunbank.com.tw/3ds/challenge"
        self.body = FakeElement(text="交易金額 TWD 1,234")
        self.method_container = FakeElement(text="傳送OTP驗證密碼")
        self.method_radio = FakeElement(
            attributes={
                "id": "challengeValue1",
                "name": "challengeValue",
                "type": "radio",
            },
            displayed=False,
        )
        self.method_label = FakeElement(
            on_click=lambda: setattr(self.method_radio, "selected", True),
            text="傳送OTP驗證密碼",
            attributes={"for": "challengeValue1"},
        )
        self.wallet_radio = FakeElement(
            attributes={
                "id": "challengeValue2",
                "name": "challengeValue",
                "type": "radio",
            }
        )
        self.next_button = FakeElement(on_click=self.show_entry, text="下一步")
        self.transaction = FakeElement(attributes={"value": "transaction-123"})
        self.challenge = FakeElement()
        self.radios = [
            FakeElement(attributes={"type": "radio", "value": "TEST"}),
            FakeElement(attributes={"type": "radio", "value": "ABCD"}),
        ]
        self.submit = FakeElement(on_click=self.finish)

    @property
    def page_source(self):
        return self.body.text

    def show_entry(self):
        self.stage = "entry"

    def finish(self):
        self.stage = "success"
        self.current_url = "https://point.ruten.com.tw/account/paybillok.php"
        self.body.text = "信用卡授權成功 您已經繳費成功"

    def find_elements(self, by, value):
        if value == "form#acs_challenge":
            return [] if self.stage == "success" else [FakeElement()]
        if value == "//*[normalize-space(.)='傳送OTP驗證密碼']":
            return (
                [self.method_container, self.method_label]
                if self.stage == "method"
                else []
            )
        if value == "//label[normalize-space(.)='傳送OTP驗證密碼']":
            return [self.method_label] if self.stage == "method" else []
        if value == 'input[type="radio"][name="challengeValue"]':
            return (
                [self.method_radio, self.wallet_radio]
                if self.stage == "method"
                else []
            )
        if value == "//button[normalize-space(.)='下一步']":
            return [self.next_button] if self.stage == "method" else []
        if self.stage != "entry":
            return []
        if value == "#acsTransID":
            return [self.transaction]
        if value == "#challengeValue":
            return [self.challenge]
        if value == 'input[type="radio"][name="identifier"]':
            return self.radios
        if value == "button#btnSubmit[type=button]":
            return [self.submit]
        return []

    def find_element(self, by, value):
        if value == "body":
            return self.body
        elements = self.find_elements(by, value)
        if len(elements) != 1:
            raise AssertionError(f"expected one element for {value}, got {len(elements)}")
        return elements[0]


class FakeEsunOTPClient:
    def __init__(self, event):
        self.event = event
        self.calls = []

    def wait_for_event(
        self,
        *,
        not_before,
        timeout_seconds,
        require_correlation=False,
    ):
        self.calls.append((not_before, timeout_seconds, require_correlation))
        return self.event


class FakePaymentPageDriver:
    def __init__(self, events):
        self.events = events

    @property
    def current_url(self):
        self.events.append("wait_for_payment_form")
        return "https://point.ruten.com.tw/account/paymybill.php"


class FeeThreeDSTests(unittest.TestCase):
    def make_ruten(self):
        ruten = Ruten.__new__(Ruten)
        ruten.driver = FakeChallengeDriver()
        ruten.otp_server_url = "https://otp.example.com"
        ruten.otp_consumer_token = "consumer-token"
        ruten.otp_wait_seconds = 30
        ruten.otp_page_wait_seconds = 1
        ruten.otp_result_wait_seconds = 1
        return ruten

    def test_finds_nested_otp_in_second_window(self):
        ruten = self.make_ruten()
        self.assertIs(ruten.find_otp_input(), ruten.driver.otp)
        self.assertEqual(ruten.driver.current_window_handle, "challenge")
        self.assertEqual(len(ruten.driver.stack), 2)

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_completes_3ds_without_logging_or_reusing_old_code(self):
        FakeOTPClient.calls.clear()
        ruten = self.make_ruten()
        ruten.complete_3ds(not_before=12345.0)
        self.assertEqual(ruten.driver.otp.value, "864209")
        self.assertTrue(ruten.driver.submit.clicked)
        self.assertEqual(FakeOTPClient.calls[0][2], 12345.0)

    def test_completes_esun_by_clicking_label_for_hidden_method_radio(self):
        ruten = self.make_ruten()
        ruten.driver = FakeEsunDriver()
        client = FakeEsunOTPClient(
            OTPEvent(
                code="864209",
                identifier="TEST",
                amount=Decimal("1234"),
                sender="BANK",
                received_at=1700000000.25,
            )
        )

        try:
            ruten.complete_3ds(not_before=12345.0, client=client)
        except PaymentFlowError as exc:
            self.fail(f"同一 OTP 選項的容器與 label 不應造成流程中止: {exc}")

        self.assertTrue(ruten.driver.method_radio.is_selected())
        self.assertTrue(ruten.driver.method_label.clicked)
        self.assertFalse(ruten.driver.wallet_radio.is_selected())
        self.assertTrue(ruten.driver.next_button.clicked)
        self.assertTrue(ruten.driver.radios[0].is_selected())
        self.assertFalse(ruten.driver.radios[1].is_selected())
        self.assertEqual(ruten.driver.challenge.value, "864209")
        self.assertTrue(ruten.driver.submit.clicked)
        self.assertEqual(client.calls, [(12345.0, 30, True)])

    def test_stops_before_otp_submit_when_esun_amount_does_not_match(self):
        ruten = self.make_ruten()
        ruten.driver = FakeEsunDriver()
        client = FakeEsunOTPClient(
            OTPEvent(
                code="864209",
                identifier="TEST",
                amount=Decimal("999"),
                sender="BANK",
                received_at=1700000000.25,
            )
        )

        with self.assertRaises(PaymentFlowError):
            ruten.complete_3ds(not_before=12345.0, client=client)

        self.assertFalse(ruten.driver.submit.clicked)


class FeeFormFlowTests(unittest.TestCase):
    def make_ruten(self):
        ruten = Ruten.__new__(Ruten)
        config = configparser.ConfigParser()
        config.read_dict(
            {
                "Ruten": {
                    "userid": "ID",
                    "birth_year": "80",
                    "birth_month": "1",
                    "birth_day": "2",
                    "city": "City",
                    "district": "District",
                    "zipcode": "100",
                    "zipcode_accurate": "1",
                },
                "JCB": {
                    "card_n1": "1111",
                    "card_n2": "2222",
                    "card_n3": "3333",
                    "card_n4": "4444",
                    "card_safe": "999",
                    "card_dlm": "12",
                    "card_dly": "2030",
                },
            }
        )
        ruten.config = config
        ruten.card_type = "JCB"
        ruten.otp_server_url = "https://otp.example.com"
        ruten.otp_consumer_token = "consumer-token"
        ruten.sent = []
        ruten.clicked = []
        ruten.selected = []
        ruten.events = []
        ruten.driver = FakePaymentPageDriver(ruten.events)
        ruten._read_accumulated_fee = lambda: Decimal("20")
        ruten.not_before = None

        def record_click(locator):
            ruten.clicked.append(locator)
            ruten.events.append(locator[1])

        ruten._click = record_click
        ruten._send_keys = lambda locator, value: ruten.sent.append((locator, value))
        ruten._select_by_value = lambda locator, value: ruten.selected.append((locator, value))
        ruten._select_by_value_with_diagnostics = (
            lambda locator, value, label: ruten.selected.append((locator, value))
        )
        ruten.complete_3ds = (
            lambda not_before, client=None: setattr(ruten, "not_before", not_before)
        )
        return ruten

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_payfee_uses_configured_card_and_invokes_3ds(self):
        ruten = self.make_ruten()
        self.assertEqual(ruten.payfee(), "paid")
        sent_values = [value for _, value in ruten.sent]
        self.assertIn("1111", sent_values)
        self.assertIn("4444", sent_values)
        self.assertEqual(ruten.not_before, 12000.0)

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_payfee_normalizes_card_month_without_leading_zero(self):
        # 露天 crd_dlm 的 option value 沒有前導零，"04" 與 "4" 都應選到 "4"
        for configured in ("04", "4"):
            with self.subTest(configured=configured):
                ruten = self.make_ruten()
                ruten.config["JCB"]["card_dlm"] = configured
                self.assertEqual(ruten.payfee(), "paid")
                selected = dict((locator[1], value) for locator, value in ruten.selected)
                self.assertEqual(selected['//select[@id="crd_dlm"]'], "4")

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_payfee_leaves_readonly_zipcode_to_page(self):
        ruten = self.make_ruten()

        self.assertEqual(ruten.payfee(), "paid")

        sent_locators = [locator[1] for locator, _ in ruten.sent]
        self.assertNotIn('//input[@id="zipcode"]', sent_locators)
        self.assertIn('//input[@id="zipcode_accurate"]', sent_locators)

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_payfee_waits_for_payment_form_before_accept(self):
        ruten = self.make_ruten()

        self.assertEqual(ruten.payfee(), "paid")

        accept = '//input[@id="accept"]'
        self.assertIn("wait_for_payment_form", ruten.events)
        self.assertLess(
            ruten.events.index("wait_for_payment_form"), ruten.events.index(accept)
        )

    def test_payfee_click_timeout_is_failure_when_fee_is_positive(self):
        ruten = self.make_ruten()
        ruten._click = lambda locator: (_ for _ in ()).throw(TimeoutException())
        with self.assertRaises(TimeoutException):
            ruten.payfee()

    @patch("fee.OTPRelayClient", FakeOTPClient)
    def test_unconfirmed_success_is_reported(self):
        ruten = self.make_ruten()
        ruten.complete_3ds = lambda not_before, client=None: setattr(ruten, "_unconfirmed", True)
        self.assertEqual(ruten.payfee(), "paid_unconfirmed")

    def test_zero_fee_returns_no_fee_without_clicking(self):
        ruten = self.make_ruten()
        ruten._read_accumulated_fee = lambda: Decimal("0")
        self.assertEqual(ruten.payfee(), "no_fee")
        self.assertEqual(ruten.clicked, [])
        self.assertEqual(ruten.sent, [])


class FakeFeeDriver:
    def __init__(self, *, text="0 元", url=None, cookies=("login",), button=None):
        self.text = text
        self.current_url = url or fee.FEE_CENTER_URL
        self.cookies = [{"name": name} for name in cookies]
        self.button = button
        self.screenshots = []
        self.on_read = None

    def get_cookies(self):
        return self.cookies

    def find_elements(self, by, value):
        return [self.button] if self.button is not None and "pay_credit_card" in value else []

    def find_element(self, by, value):
        if "pay_credit_card" in value:
            if self.button is None:
                raise NoSuchElementException()
            return self.button
        if value != "unpaid_dollar":
            raise AssertionError(value)
        if self.on_read:
            self.on_read()
        return FakeElement(text=self.text)

    def save_screenshot(self, path):
        self.screenshots.append(path)


class AccumulatedFeeTests(unittest.TestCase):
    def make_ruten(self, **driver_kwargs):
        ruten = Ruten.__new__(Ruten)
        ruten.driver = FakeFeeDriver(**driver_kwargs)
        ruten.clicked = []
        ruten._click = lambda locator: ruten.clicked.append(locator)
        return ruten

    def test_zero_fee_with_hidden_button_is_no_fee(self):
        ruten = self.make_ruten(text="0 元", button=FakeElement(displayed=False))
        self.assertEqual(ruten.payfee(), "no_fee")
        self.assertEqual(ruten.clicked, [])

    def test_zero_fee_with_present_button_is_no_fee_without_click(self):
        button = FakeElement()
        ruten = self.make_ruten(text=" 0 元 ", button=button)
        self.assertEqual(ruten.payfee(), "no_fee")
        self.assertFalse(button.clicked)
        self.assertEqual(ruten.clicked, [])

    def make_real_click_ruten(self, button, text="1,032 元"):
        ruten = Ruten.__new__(Ruten)
        ruten.driver = FakeFeeDriver(text=text, button=button)
        ruten._wait_for_payment_form = lambda: (_ for _ in ()).throw(RuntimeError("entered"))
        return ruten

    def test_positive_fee_with_clickable_button_clicks_once_and_enters_payment(self):
        clicks = []
        button = FakeElement(on_click=lambda: clicks.append(1))
        ruten = self.make_real_click_ruten(button)
        self.assertEqual(ruten._read_accumulated_fee(), Decimal("1032"))
        with self.assertRaisesRegex(RuntimeError, "entered"):
            ruten.payfee()
        self.assertEqual(clicks, [1])
        self.assertEqual(ruten.stage, "payment_form")

    @patch("fee.WAIT_POLL_SECONDS", 0.01)
    @patch("fee.WAIT_TIMEOUT_SECONDS", 0.02)
    def test_positive_fee_with_hidden_or_disabled_button_fails_without_click(self):
        for button in (FakeElement(displayed=False), FakeElement(enabled=False), None):
            with self.subTest(button=button):
                clicks = []
                if button is not None:
                    button.on_click = lambda: clicks.append(1)
                ruten = self.make_real_click_ruten(button, text="20 元")
                with self.assertRaises(TimeoutException):
                    ruten.payfee()
                self.assertEqual(clicks, [])

    def test_fee_page_path_suffix_or_foreign_port_is_failure_even_with_zero_text(self):
        for url in (
            fee.FEE_CENTER_URL + "/other",
            fee.FEE_CENTER_URL.replace(".tw/", ".tw:444/"),
            "http://point.ruten.com.tw/account/fee.php",
        ):
            with self.subTest(url=url):
                ruten = self.make_ruten(text="0 元", url=url)
                with self.assertRaises(PaymentFlowError):
                    ruten.payfee()

    def test_fee_page_query_and_default_port_are_accepted(self):
        for url in (fee.FEE_CENTER_URL + "?a=1#x", fee.FEE_CENTER_URL.replace(".tw/", ".tw:443/")):
            with self.subTest(url=url):
                self.assertEqual(self.make_ruten(text="0 元", url=url).payfee(), "no_fee")

    def test_login_lost_while_waiting_is_failure_not_no_fee(self):
        ruten = self.make_ruten(text="0 元")
        ruten.driver.on_read = lambda: ruten.driver.cookies.clear()
        with self.assertRaises(PaymentFlowError):
            ruten.payfee()
        self.assertFalse(ruten.fee_state["login"])
        self.assertEqual(ruten.clicked, [])

    @patch("fee.WAIT_POLL_SECONDS", 0.01)
    @patch("fee.WAIT_TIMEOUT_SECONDS", 0.02)
    def test_unloaded_fee_summary_is_failure_not_no_fee(self):
        ruten = self.make_ruten(text="")
        with self.assertRaises(PaymentFlowError):
            ruten.payfee()
        self.assertEqual(ruten.fee_state["fee"], "unloaded")
        self.assertEqual(ruten.clicked, [])

    def test_unparsable_fee_is_failure(self):
        for text in ("N/A", "-", "元", "12 dollars", "0 元 x", "0, 元", "0,,0 元", "1,23 元", ",5 元", "1,2345 元"):
            with self.subTest(text=text):
                ruten = self.make_ruten(text=text)
                with self.assertRaises(PaymentFlowError):
                    ruten.payfee()
                self.assertEqual(ruten.fee_state["fee"], "unparsed")

    def test_grouped_and_decimal_amounts_parse(self):
        for text, expected in (("1,234 元", "1234"), ("12,345,678 元", "12345678"), ("20.5 元", "20.5"), ("0.00 元", "0.00")):
            with self.subTest(text=text):
                self.assertEqual(self.make_ruten(text=text)._read_accumulated_fee(), Decimal(expected))

    def test_missing_fee_element_is_failure(self):
        ruten = self.make_ruten()
        ruten.driver.find_element = lambda by, value: (_ for _ in ()).throw(NoSuchElementException())
        with patch("fee.WAIT_POLL_SECONDS", 0.01), patch("fee.WAIT_TIMEOUT_SECONDS", 0.02):
            with self.assertRaises(PaymentFlowError):
                ruten.payfee()

    def test_logged_out_is_failure_even_with_zero_text(self):
        for kwargs in (
            {"url": "https://member.ruten.com.tw/user/login.htm"},
            {"cookies": ()},
        ):
            with self.subTest(kwargs=kwargs):
                ruten = self.make_ruten(text="0 元", **kwargs)
                with self.assertRaises(PaymentFlowError):
                    ruten.payfee()
                self.assertFalse(ruten.fee_state["login"])



if __name__ == "__main__":
    unittest.main()
