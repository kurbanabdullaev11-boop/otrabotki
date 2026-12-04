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
            <article data-session-id="fixture-1">
                Учебная дисциплина<br>10.12.2030<br>09:00 – 10:00<br>
                <p>Записано 2 из 10</p>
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
                        card.querySelector('p').textContent = 'Записано 3 из 10';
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

        card = monitor.collect(self.page)["Учебная дисциплина|10.12.2030|09:00 – 10:00"]
        registered, _ = monitor.try_register(self.page, card, {}, live=True)

        self.assertTrue(registered)
        self.assertEqual(self.page.evaluate("clicks"), ["Записаться"])

    def book_fixture_card(
        self, booked_after, other_card_confirms_first=False, booked_after_selection=None,
        rule=None, live=True,
    ):
        self.page.set_content("""
            <article data-session-id="fixture-1">
                Учебная дисциплина<br>10.12.2030<br>09:00 – 10:00<br>
                <p>Записано 2 из 10</p>
                <select>
                    <option>Выберите задолженность</option>
                    <option value="recent">Учебная дисциплина 09.12.2030</option>
                    <option value="oldest">Учебная дисциплина 02.12.2030</option>
                </select>
                <button>Записаться</button>
            </article>
            <article data-session-id="fixture-2">
                Другая дисциплина<br>10.12.2030<br>11:00 – 12:00<br>
                <p>Записано 1 из 10</p>
                <button>Записаться</button>
            </article>
        """)
        self.page.evaluate("""([bookedAfter, otherCardConfirmsFirst, bookedAfterSelection]) => {
            const card = document.querySelector('[data-session-id="fixture-1"]');
            card.querySelector('select').addEventListener('change', () => {
                if (bookedAfterSelection !== null) {
                    card.querySelector('p').textContent = `Записано ${bookedAfterSelection} из 10`;
                }
            });
            card.querySelector('button').addEventListener('click', () => {
                window.submittedDebt = card.querySelector('select').value;
                if (otherCardConfirmsFirst) {
                    document.querySelector('[data-session-id="fixture-2"] button')
                        .textContent = 'Отменить запись';
                }
                setTimeout(() => {
                    const replacement = card.cloneNode(true);
                    replacement.removeAttribute('data-cardidx');
                    replacement.querySelector('p').textContent = `Записано ${bookedAfter} из 10`;
                    replacement.querySelector('button').textContent = 'Отменить запись';
                    replacement.querySelector('select').remove();
                    card.replaceWith(replacement);
                }, otherCardConfirmsFirst ? 180 : 0);
            });
        }""", [booked_after, other_card_confirms_first, booked_after_selection])
        card = monitor.collect(self.page)["Учебная дисциплина|10.12.2030|09:00 – 10:00"]
        return monitor.try_register(self.page, card, rule or {}, live=live)

    def test_trial_reports_the_chosen_debt_without_submitting(self):
        registered, note = self.book_fixture_card(3, rule={"debt": "oldest"}, live=False)

        self.assertFalse(registered)
        self.assertIn("02.12.2030", note)
        self.assertIsNone(self.page.evaluate("window.submittedDebt ?? null"))

    def test_registration_submits_the_oldest_debt_when_requested(self):
        registered, _ = self.book_fixture_card(3, rule={"debt": "oldest"})

        self.assertTrue(registered)
        self.assertEqual(self.page.evaluate("window.submittedDebt"), "oldest")

    def test_registration_does_not_click_when_the_configured_debt_is_absent(self):
        registered, note = self.book_fixture_card(3, rule={"debt": "Не найденная дисциплина"})

        self.assertFalse(registered)
        self.assertIn("не нашёл задолженность по правилу", note.lower())
        self.assertIsNone(self.page.evaluate("window.submittedDebt ?? null"))

    def test_registration_reports_one_new_position_after_card_rerender(self):
        registered, note = self.book_fixture_card(3)

        self.assertTrue(registered)
        self.assertIn("№3", note)
        self.assertIn("3 из 10", note)

    def test_registration_reports_capacity_without_position_after_count_jump(self):
        registered, note = self.book_fixture_card(4)

        self.assertTrue(registered)
        self.assertIn("4 из 10", note)
        self.assertNotIn("№", note)

    def test_registration_uses_count_after_selecting_the_debt(self):
        registered, note = self.book_fixture_card(4, booked_after_selection=3)

        self.assertTrue(registered)
        self.assertIn("№4", note)
        self.assertIn("4 из 10", note)

    def test_registration_waits_for_confirmation_on_the_target_card(self):
        registered, _ = self.book_fixture_card(3, other_card_confirms_first=True)

        self.assertTrue(registered)
        target = self.page.locator('[data-session-id="fixture-1"]')
        self.assertEqual(target.get_by_text("Отменить запись").count(), 1)


if __name__ == "__main__":
    unittest.main()
