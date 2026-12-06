import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from test_login import monitor


class OpeningDebtTests(unittest.TestCase):
    key = "Учебная дисциплина|10.12.2030|09:00 – 10:00"

    @classmethod
    def setUpClass(cls):
        playwright = sync_playwright().start()
        cls.addClassCleanup(playwright.stop)
        cls.browser = playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH"),
        )
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page()
        self.addCleanup(self.page.close)
        self.page.route(
            "**/*",
            lambda route: route.fulfill(status=200, body="<main></main>")
            if route.request.url == "https://portal.fixture/dashboard" else route.abort(),
        )
        self.opening = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        self.wall = self.opening
        self.armed = [self.key]
        self.refresh = Mock(side_effect=self.expire)
        self.notify = Mock()
        self.before_pause = lambda: None
        self.initialize = ""
        self.form_reads = 0
        self.on_first_form_read = ""
        read_form = monitor.read_booking_form

        def finish_form_read(card):
            form = read_form(card)
            self.form_reads += 1
            if self.form_reads == 1 and self.on_first_form_read:
                self.page.evaluate(self.on_first_form_read)
            return form

        def wait(milliseconds):
            self.before_pause()
            wait_in_browser(milliseconds)

        wait_in_browser = self.page.wait_for_timeout
        wait_patch = patch.object(self.page, "wait_for_timeout", wait)
        wait_patch.start()
        self.addCleanup(wait_patch.stop)
        settings = patch.multiple(
            monitor, URL="https://portal.fixture/dashboard", LISTENER=False, MODE="rush",
            now=lambda: self.wall, prepare_menu=Mock(return_value=True), dismiss=Mock(),
            wait_until=Mock(), click_otrabotki=self.install_page,
            refresh_otrabotki=self.refresh, log_first_load_timing=Mock(),
            read_booking_form=finish_form_read,
        )
        settings.start()
        self.addCleanup(settings.stop)

    def expire(self, *_):
        self.wall = self.opening + timedelta(minutes=4)

    def install_page(self, *_):
        self.page.set_content("""
            <article data-session-id="target">
                Учебная дисциплина<br>10.12.2030<br>09:00 – 10:00<br>
                <p>Записано 2 из 5</p>
                <button>Записаться</button>
            </article>
            <article data-session-id="other">
                Другая дисциплина<br>10.12.2030<br>10:00 – 11:00<br>
                <p>Записано 3 из 5</p>
                <button>Записаться</button>
            </article>
            <script>
                const target = document.querySelector('[data-session-id="target"]');
                const clicks = [];
                const installDebt = () => {
                    target.querySelector('select')?.remove();
                    target.insertAdjacentHTML('beforeend', '<select>' +
                        '<option>Выберите задолженность</option>' +
                        '<option value="expected">Учебная дисциплина</option></select>');
                };
                document.addEventListener('click', event => {
                    if (event.target.tagName !== 'BUTTON') return;
                    const card = event.target.closest('article');
                    clicks.push([card.dataset.sessionId, card.querySelector('select')?.value, event.isTrusted]);
                    event.target.textContent = 'Отменить запись';
                    card.querySelector('p').textContent = 'Записано 3 из 5';
                });
            </script>
        """)
        if self.initialize:
            self.page.evaluate(self.initialize)

    def run_rush(self):
        monitor._rush(self.page, [], True, self.armed, self.notify)

    def test_books_when_debt_arrives_during_the_first_retry_pause(self):
        self.on_first_form_read = "() => setTimeout(installDebt, 20)"

        self.run_rush()

        self.assertEqual(self.page.evaluate("clicks"), [["target", "expected", True]])
        self.assertEqual(self.form_reads, 2)
        self.assertEqual(self.armed, [])
        self.refresh.assert_not_called()

    def test_immediate_form_makes_no_extra_form_read(self):
        self.initialize = "() => installDebt()"

        self.run_rush()

        self.assertEqual(self.page.evaluate("clicks"), [["target", "expected", True]])
        self.assertEqual(self.form_reads, 1)
        self.refresh.assert_not_called()

    def test_checks_cancellation_before_selecting_a_late_debt(self):
        self.on_first_form_read = "() => setTimeout(installDebt, 20)"
        self.before_pause = self.armed.clear

        self.run_rush()

        self.assertEqual(self.page.evaluate("clicks"), [])
        self.assertEqual(self.form_reads, 1)
        self.refresh.assert_not_called()

    def test_does_not_click_if_target_fills_during_the_pause(self):
        self.on_first_form_read = """() => setTimeout(() => {
            installDebt();
            target.querySelector('p').textContent = 'Записано 5 из 5';
        }, 20)"""

        self.run_rush()

        self.assertEqual(self.page.evaluate("clicks"), [])
        self.assertEqual(self.armed, [self.key])
        self.refresh.assert_called_once()

    def test_reserved_target_does_not_get_a_second_debt_lookup(self):
        self.initialize = """() => {
            target.querySelector('button').textContent = 'Отменить ожидание';
        }"""

        self.run_rush()

        self.assertEqual(self.page.evaluate("clicks"), [])
        self.assertEqual(self.form_reads, 1)
        self.refresh.assert_called_once()


if __name__ == "__main__":
    unittest.main()
