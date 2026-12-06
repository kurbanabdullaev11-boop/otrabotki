import os
import unittest
from datetime import datetime, timedelta
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from test_login import monitor


def card(name, free):
    return {"name": name, "text": name, "free": free, "date": "10.12.2030",
            "time": "09:00", "room": "1"}


class OpeningRecheckTests(unittest.TestCase):
    def setUp(self):
        self.opening = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        self.wall = self.opening
        self.page = Mock(url=monitor.URL)
        self.initial = {}
        self.late = {}
        self.refresh = Mock(side_effect=self.expire)
        self.book = Mock(return_value=(True, "confirmed"))
        self.recheck = Mock(side_effect=lambda *_: self.late)
        config = patch.multiple(
            monitor, LISTENER=False, now=lambda: self.wall, prepare_menu=Mock(),
            wait_until=Mock(), dismiss=Mock(), click_otrabotki=Mock(),
            wait_cards=lambda *_: self.initial, collect_after_pause=self.recheck,
            refresh_otrabotki=self.refresh, log_first_load_timing=Mock(),
            try_register=self.book,
        )
        config.start()
        self.addCleanup(config.stop)

    def expire(self, *_):
        self.wall = self.opening + timedelta(minutes=4)

    def run_rush(self, choices, rules=None):
        monitor._rush(self.page, rules or [], True, choices, Mock())

    def test_book_ready_first_choice_without_waiting(self):
        self.initial["target"] = card("target", 1)
        self.run_rush(["target"])
        self.recheck.assert_not_called()
        self.refresh.assert_not_called()
        self.assertEqual(self.book.call_count, 1)

    def test_honors_manual_addition_and_cancellation_during_pause(self):
        self.initial["rule"] = card("rule", 0)
        self.late = {key: card(key, 1) for key in ("rule", "cancelled", "selected")}
        choices = ["cancelled"]

        def sync(armed, _watched):
            if self.recheck.called:
                armed[:] = ["selected"]

        with patch.object(monitor, "sync_armed", sync):
            self.run_rush(choices, [{"teacher": "rule"}])
        self.assertEqual(self.book.call_args.args[1]["name"], "selected")
        self.assertEqual(self.book.call_count, 1)
        self.refresh.assert_not_called()

    def test_new_capacity_on_existing_card_is_seen_in_same_visit(self):
        self.initial["target"] = card("target", 0)
        self.late["target"] = card("target", 1)
        self.run_rush(["target"])
        self.recheck.assert_called_once()
        self.assertEqual(self.book.call_args.args[1]["name"], "target")
        self.refresh.assert_not_called()

    def test_unchanged_snapshot_resumes_refresh_without_another_pause(self):
        self.initial = self.late = {"closed": card("closed", 0)}
        pauses = []
        self.page.wait_for_timeout.side_effect = lambda _: pauses.append("sleep")

        def refresh(*args):
            pauses.append("refresh")
            self.expire()

        self.refresh.side_effect = refresh
        self.run_rush(["closed"])
        self.recheck.assert_called_once()
        self.assertEqual(pauses[0], "refresh")
        self.book.assert_not_called()

    def test_no_extra_check_after_an_attempt(self):
        self.initial["target"] = card("target", 1)
        self.book.return_value = (False, "awaiting confirmation")
        self.run_rush(["target"])
        self.recheck.assert_not_called()
        self.assertEqual(self.book.call_count, 1)

    def test_obeys_deadline_after_pause(self):
        self.initial["target"] = card("target", 0)

        def late(*_):
            self.expire()
            return {"target": card("target", 1)}

        self.recheck.side_effect = late
        self.run_rush(["target"])
        self.book.assert_not_called()
        self.refresh.assert_not_called()

    def set_up_in_place_retry(self):
        self.initial = self.late = {"target": card("target", 0)}
        section = monitor.URL + "#section"
        monitor.click_otrabotki.side_effect = lambda page, _: setattr(page, "url", section)
        return section

    def test_books_fresh_card_on_first_retry_without_reloading(self):
        self.set_up_in_place_retry()
        with patch.object(monitor, "refresh_cards_in_place", return_value={"target": card("target", 1)}) as fast:
            self.run_rush(["target"])
        fast.assert_called_once_with(self.page)
        self.book.assert_called_once()
        self.refresh.assert_not_called()

    def test_waits_until_next_visit_before_reloading_after_unverified_attempt(self):
        section = self.set_up_in_place_retry()
        events = []
        self.refresh.side_effect = lambda *_: (events.append("reload"), self.expire())

        def inconclusive(_):
            events.append("in-place")
            return {}

        with patch.object(monitor, "refresh_cards_in_place", side_effect=inconclusive), \
                patch.object(monitor.time, "sleep", side_effect=lambda delay: events.append(delay)):
            self.run_rush(["target"])
        self.assertEqual(events[0], "in-place")
        self.assertGreater(events[1], 0)
        self.assertEqual(events[2:], ["reload"])
        self.refresh.assert_called_once_with(self.page, section)
        self.book.assert_not_called()


class OpeningRecheckBrowserTest(unittest.TestCase):
    def test_reads_cards_rendered_after_the_initial_snapshot(self):
        with sync_playwright() as driver:
            browser = driver.chromium.launch(executable_path=os.environ.get("PLAYWRIGHT_EXECUTABLE_PATH"))
            page = browser.new_page()
            page.set_content("""<article data-session-id="other">Другая<br>10.12.2030<br>
                09:00–10:00<br>Записано 5 из 5</article>""")
            self.assertEqual(len(monitor.wait_cards(page)), 1)
            page.evaluate("""() => {
                setTimeout(() => document.body.insertAdjacentHTML('beforeend',
                    '<article data-session-id="target">Цель<br>10.12.2030<br>' +
                    '10:00–11:00<br>Записано 0 из 5</article>'), 15);
            }""")
            fresh = monitor.collect_after_pause(page, monitor.RETRY_PAUSE_MS)
            self.assertEqual(fresh["Цель|10.12.2030|10:00–11:00"]["session_id"], "target")
            browser.close()
