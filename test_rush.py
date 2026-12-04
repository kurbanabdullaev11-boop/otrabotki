import os
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture-login",
    "PORTFOLIO_PASSWORD": "fixture-password",
    "TG_TOKEN": "fixture-token",
    "TG_CHAT_ID": "0",
}):
    import monitor


class RushBrowserTests(unittest.TestCase):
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
        self.page.route("**/*", lambda route: route.abort())

    def test_waits_until_a_card_has_its_date_and_capacity(self):
        self.page.set_content(
            "<article>Учебная дисциплина<br>10.12.2030<br>09:00 – 10:00</article>"
        )
        self.page.evaluate("""() => {
            setTimeout(() => {
                document.querySelector('article').insertAdjacentHTML(
                    'beforeend', '<br>Записано 1 из 5'
                );
            }, 120);
        }""")

        cards = monitor.wait_cards(self.page, limit=1.5)

        key = "Учебная дисциплина|10.12.2030|09:00 – 10:00"
        self.assertEqual(list(cards), [key])
        self.assertEqual(cards[key]["free"], 4)
        self.assertEqual(cards[key]["total"], 5)
        self.assertEqual(self.page.locator("article").get_attribute("data-cardidx"), "0")

    def test_times_out_without_repeatedly_collecting_cards_on_an_idle_page(self):
        self.page.set_content("<article>Учебная дисциплина<br>10.12.2030</article>")

        with patch.object(monitor, "collect", wraps=monitor.collect) as collect:
            cards = monitor.wait_cards(self.page, limit=0.25)

        self.assertEqual(cards, {})
        self.assertLessEqual(collect.call_count, 1)

    def test_registration_waits_for_the_register_button_before_clicking(self):
        self.page.set_content("""
            <article data-cardidx="0">
                <select>
                    <option>Выберите задолженность</option>
                    <option>Учебная дисциплина</option>
                </select>
                <button>Подробнее</button>
            </article>
            <script>
                const card = document.querySelector('article');
                const clicks = [];
                function handleClick(button) {
                    button.addEventListener('click', () => {
                        clicks.push(button.textContent);
                        button.textContent = 'Отменить запись';
                    });
                }
                handleClick(card.querySelector('button'));
                card.querySelector('select').addEventListener('change', () => {
                    setTimeout(() => {
                        const button = document.createElement('button');
                        button.textContent = 'Записаться';
                        handleClick(button);
                        card.append(button);
                    }, 300);
                });
            </script>
        """)

        registered, _ = monitor.try_register(self.page, {"idx": 0}, {}, live=True)

        self.assertTrue(registered)
        self.assertEqual(self.page.evaluate("clicks"), ["Записаться"])


if __name__ == "__main__":
    unittest.main()
