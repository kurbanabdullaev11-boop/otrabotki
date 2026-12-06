import io
import os
import re
import unittest
from contextlib import redirect_stdout

from playwright.sync_api import sync_playwright

from test_login import monitor


class FirstLoadTimingTests(unittest.TestCase):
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

        def serve(route):
            route.fulfill(status=200, content_type="text/html", body="<p>fixture</p>")

        self.page.route("https://portal.fixture/**", serve)
        self.page.route("**/*", lambda route: route.fallback() if
                        route.request.url.startswith("https://portal.fixture/") else route.abort())
        self.page.goto("https://portal.fixture/")

    def test_summarizes_only_requests_during_first_load_without_leaking_url(self):
        started_at, cards_at = self.page.evaluate("""async () => {
            const timestamp = () => (performance.timeOrigin + performance.now()) / 1000;
            const pause = () => new Promise(resolve => setTimeout(resolve, 25));
            const read = url => fetch(url).then(response => response.text());
            await read('/earlier-secret?account=someone');
            await pause();
            const startedAt = timestamp();
            await pause();
            await read('/current-secret?account=someone');
            await pause();
            const cardsAt = timestamp();
            await pause();
            await read('/later-secret?account=someone');
            return [startedAt, cardsAt];
        }""")
        output = io.StringIO()
        with redirect_stdout(output):
            monitor.log_first_load_timing(self.page, started_at, cards_at)

        line = output.getvalue()
        self.assertIn("fetch/xhr=1", line)
        self.assertNotIn("secret", line)
        self.assertNotIn("someone", line)
        offsets = [
            float(re.search(fr"{label}=(\d+\.\d+)с", line).group(1))
            for label in ("старт", "первый байт", "полный ответ", "карточки")
        ]
        self.assertGreater(offsets[0], 0)
        self.assertEqual(offsets, sorted(offsets))

    def test_lists_up_to_six_requests_in_start_order_with_browser_timing_fields(self):
        started_at, cards_at = self.page.evaluate("""async () => {
            const timestamp = () => (performance.timeOrigin + performance.now()) / 1000;
            const startedAt = timestamp();
            for (let index = 0; index < 8; index++) {
                await new Promise(resolve => setTimeout(resolve, 15));
                await fetch('/private-request?account=someone&index=' + index).then(response => response.text());
            }
            await new Promise(resolve => setTimeout(resolve, 20));
            return [startedAt, timestamp()];
        }""")
        output = io.StringIO()
        with redirect_stdout(output):
            monitor.log_first_load_timing(self.page, started_at, cards_at)

        line = output.getvalue()
        self.assertIn("fetch/xhr=8", line)
        self.assertNotIn("private-request", line)
        self.assertNotIn("someone", line)
        entries = re.findall(r"\[#(\d+) startTime=(\d+\.\d+)с, ([^\]]+)\]", line)
        self.assertEqual([int(number) for number, _, _ in entries], list(range(1, 7)))
        starts = [float(start) for _, start, _ in entries]
        self.assertEqual(starts, sorted(set(starts)))
        for _, _, fields in entries:
            self.assertRegex(fields, r"^requestStart=(?:\d+\.\d+с|н/д), responseStart=")
            self.assertRegex(fields, r", responseEnd=\d+\.\d+с, соединение=(?:\d+\.\d+с|н/д)$")

    def test_reports_page_navigation_that_started_during_first_load(self):
        started_at = self.page.evaluate("(performance.timeOrigin + performance.now()) / 1000")
        self.page.goto("https://portal.fixture/another-secret")
        cards_at = self.page.evaluate("(performance.timeOrigin + performance.now()) / 1000")
        output = io.StringIO()
        with redirect_stdout(output):
            monitor.log_first_load_timing(self.page, started_at, cards_at)

        line = output.getvalue()
        self.assertIn("fetch/xhr=0", line)
        self.assertIn("навигация=1", line)
        self.assertIn("полный ответ=", line)
        self.assertNotIn("another-secret", line)


if __name__ == "__main__":
    unittest.main()
