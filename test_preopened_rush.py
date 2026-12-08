import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from test_login import monitor


class PreopenedRushTests(unittest.TestCase):
    key = "Учебная дисциплина|10.12.2030|09:00 – 10:00"
    section = "https://portal.fixture/?tab=otrabotki"

    def setUp(self):
        self.opening = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        self.wall = self.opening - timedelta(minutes=5)
        self.page = Mock(url=monitor.URL)
        self.armed = [self.key]
        self.events = []
        self.cards = {
            self.key: {
                "key": self.key,
                "name": "Учебная дисциплина",
                "text": "Записано 2 из 5",
                "free": 3,
                "date": "10.12.2030",
                "time": "09:00 – 10:00",
                "room": "1",
                "session_id": "expected-session",
            },
        }
        self.prepare = Mock(side_effect=self.prepare_section)
        self.refresh_opening = Mock(side_effect=self.refresh_preopened_section)
        self.click_menu = Mock(side_effect=self.open_from_menu)
        self.open_dashboard = Mock(side_effect=self.open_via_dashboard)
        self.reload = Mock(side_effect=self.reload_section)
        self.in_place = Mock(return_value=None)
        self.wait_cards = Mock(side_effect=self.wait_for_fresh_cards)
        self.recheck = Mock(side_effect=AssertionError("Unverified cards cannot be collected."))
        self.booking = Mock(side_effect=self.book)
        fixture = patch.multiple(
            monitor,
            PREOPEN_SECTION=True, LISTENER=False, now=lambda: self.wall,
            prepare_opening_section=self.prepare, refresh_opening_cards=self.refresh_opening,
            prepare_menu=Mock(return_value=True), dismiss=Mock(), wait_until=self.reach_opening,
            click_otrabotki=self.click_menu, open_otrabotki=self.open_dashboard, refresh_otrabotki=self.reload,
            refresh_cards_in_place=self.in_place, wait_cards=self.wait_cards,
            collect_after_pause=self.recheck, log_first_load_timing=Mock(),
            sync_armed=Mock(), try_register=self.booking,
        )
        fixture.start()
        self.addCleanup(fixture.stop)

    def prepare_section(self, page):
        self.assertLess(self.wall, self.opening)
        self.events.append("prepare")
        page.url = self.section
        return self.section

    def mark_unprepared(self, _page):
        self.events.append("prepare")
        return None

    def reach_opening(self, opening):
        prepare_time = self.opening.replace(hour=7, minute=59, second=35)
        self.assertIn(opening, (prepare_time, self.opening))
        self.events.append("opening" if opening == self.opening else "prepare-time")
        self.wall = opening

    def refresh_preopened_section(self, _page):
        self.assertGreaterEqual(self.wall, self.opening)
        self.events.append("opening-refresh")
        return self.cards, 0.02

    def open_from_menu(self, page, _timeout):
        self.assertGreaterEqual(self.wall, self.opening)
        self.events.append("normal-open")
        page.url = self.section

    def open_via_dashboard(self, page):
        self.assertGreaterEqual(self.wall, self.opening)
        self.events.append("dashboard-open")
        page.url = self.section

    def reload_section(self, page, _section):
        self.assertGreaterEqual(self.wall, self.opening)
        self.events.append("reload")
        page.url = self.section

    def wait_for_fresh_cards(self, _page):
        self.assertIn(self.events[-1], ("normal-open", "dashboard-open", "reload"))
        self.events.append("fresh-cards")
        return self.cards

    def book(self, _page, card, _rule, live, **_kwargs):
        self.assertGreaterEqual(self.wall, self.opening)
        self.assertIs(card, self.cards[self.key])
        self.assertTrue(live)
        self.events.append("book")
        return True, "confirmed"

    def run_rush(self):
        monitor._rush(self.page, [], True, self.armed, Mock())

    def test_preopens_before_release_and_only_books_fresh_cards_after_it(self):
        self.run_rush()

        self.assertEqual(self.events, ["prepare-time", "prepare", "opening", "opening-refresh", "book"])
        self.booking.assert_called_once()
        self.click_menu.assert_not_called()
        self.wait_cards.assert_not_called()
        self.reload.assert_not_called()
        self.recheck.assert_not_called()

    def test_uses_normal_menu_if_preparation_is_unavailable(self):
        self.prepare.side_effect = self.mark_unprepared

        self.run_rush()

        self.assertEqual(
            self.events, ["prepare-time", "prepare", "opening", "normal-open", "fresh-cards", "book"],
        )
        self.refresh_opening.assert_not_called()
        self.booking.assert_called_once()

    def test_partial_preparation_uses_safe_dashboard_route_at_release(self):
        def partial_preparation(page):
            self.prepare_section(page)
            return None

        self.prepare.side_effect = partial_preparation

        self.run_rush()

        self.assertEqual(
            self.events, ["prepare-time", "prepare", "opening", "dashboard-open", "fresh-cards", "book"],
        )
        self.click_menu.assert_not_called()
        self.refresh_opening.assert_not_called()
        self.booking.assert_called_once()

    def test_feature_disabled_keeps_the_normal_first_opening(self):
        with patch.object(monitor, "PREOPEN_SECTION", False):
            self.run_rush()

        self.assertEqual(self.events, ["opening", "normal-open", "fresh-cards", "book"])
        self.prepare.assert_not_called()
        self.refresh_opening.assert_not_called()

    def test_unverified_first_refresh_is_followed_by_a_paced_reload(self):
        def inconclusive(_page):
            self.events.append("opening-refresh")
            return {}, 0.02

        def sleep(delay):
            self.assertGreater(delay, 0)
            self.events.append("paced-wait")

        self.refresh_opening.side_effect = inconclusive
        with patch.object(monitor.time, "sleep", side_effect=sleep):
            self.run_rush()

        self.assertEqual(
            self.events, [
                "prepare-time", "prepare", "opening", "opening-refresh", "paced-wait", "reload", "fresh-cards", "book",
            ],
        )
        self.reload.assert_called_once_with(self.page, self.section)
        self.click_menu.assert_not_called()
        self.in_place.assert_not_called()
        self.recheck.assert_not_called()
        self.booking.assert_called_once()

    def test_redirect_after_first_refresh_retries_from_the_dashboard(self):
        def redirect(page):
            self.events.append("opening-refresh")
            page.url = monitor.URL
            return {}, 0.02

        self.refresh_opening.side_effect = redirect
        with patch.object(monitor.time, "sleep"):
            self.run_rush()

        self.reload.assert_called_once_with(self.page, None)
        self.recheck.assert_not_called()
        self.booking.assert_called_once()


if __name__ == "__main__":
    unittest.main()
