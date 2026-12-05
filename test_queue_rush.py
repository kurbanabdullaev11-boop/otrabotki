import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import MagicMock, Mock, patch

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture-login",
    "PORTFOLIO_PASSWORD": "fixture-password",
    "TG_TOKEN": "fixture-token",
    "TG_CHAT_ID": "0",
}):
    import monitor


def card(name):
    return {
        "key": name, "name": name, "text": name, "idx": 0, "room": "1",
        "date": "10.12.2030", "time": "10:00", "free": 1, "total": 1,
    }


class RushQueueTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(directory.name)
        self.opening = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        self.clock = self.opening
        self.page = Mock(url=monitor.URL)
        self.cards = {}
        self.bookings = []
        settings = patch.multiple(
            monitor, LISTENER=True, MODE="rush", now=self.tick,
            prepare_menu=Mock(return_value=True), dismiss=Mock(), wait_until=Mock(),
            click_otrabotki=Mock(), refresh_otrabotki=Mock(),
            wait_cards=lambda *_: self.cards, try_register=self.record_booking,
            tg=Mock(), report=Mock(),
        )
        settings.start()
        self.addCleanup(settings.stop)
        sleeper = patch.object(monitor.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)

    def tick(self):
        self.clock += timedelta(seconds=1)
        return self.clock

    def record_booking(self, page, chosen, rule, live):
        self.bookings.append(chosen["name"])
        return True, "confirmed"

    def test_queue_snapshot_includes_new_choices_and_respects_cancellation(self):
        armed = ["removed", "kept"]
        monitor.queue_update(lambda data: data.update(armed=["kept", "new"]))
        monitor.sync_armed(armed)
        self.assertEqual(armed, ["kept", "new"])

    def test_opens_at_release_before_reading_queue_and_honors_cancellation(self):
        events = []
        choices = ["cancelled"]
        self.cards.update({"cancelled": card("cancelled"), "new": card("new")})
        monitor.queue_update(lambda data: data.update(armed=choices.copy()))
        real_sync = monitor.sync_armed

        def wait_until_opening(target):
            self.assertEqual(target, self.opening)
            events.append("wait")

        def open_section(page, timeout):
            events.append("open")
            monitor.queue_update(lambda data: data.update(armed=["new"]))

        def sync_queue(armed, watched=None):
            events.append("queue")
            real_sync(armed, watched)

        def book(*args):
            events.append("book")
            return self.record_booking(*args)

        with patch.multiple(
            monitor, wait_until=wait_until_opening, click_otrabotki=open_section, sync_armed=sync_queue,
            try_register=book, log_first_load_timing=lambda *args: events.append("timing"),
        ):
            monitor._rush(self.page, [], True, choices, Mock())

        self.assertEqual(events[:5], ["wait", "open", "queue", "book", "timing"])
        self.assertEqual(self.bookings, ["new"])

    def test_manual_choices_lead_in_telegram_order_when_rule_card_is_first_on_site(self):
        for name in ("rule-only", "second-choice", "first-choice"):
            self.cards[name] = card(name)
        choices = ["first-choice", "second-choice"]
        monitor.queue_update(lambda data: data.update(armed=choices.copy()))
        monitor._rush(self.page, [{"discipline": "rule-only"}], True, choices, Mock())
        self.assertEqual(self.bookings[:2], ["first-choice", "second-choice"])

    def test_cancellation_and_new_choice_during_first_booking_apply_to_next_attempt(self):
        for name in ("first", "cancelled", "new"):
            self.cards[name] = card(name)
        choices = ["first", "cancelled"]
        monitor.queue_update(lambda data: data.update(armed=choices.copy()))

        def change_queue_during_booking(page, chosen, rule, live):
            if chosen["name"] == "first":
                def replace_choice(data):
                    data["armed"].remove("cancelled")
                    data["armed"].append("new")
                monitor.queue_update(replace_choice)
            return self.record_booking(page, chosen, rule, live)

        with patch.object(monitor, "try_register", change_queue_during_booking):
            monitor._rush(self.page, [], True, choices, Mock())
        self.assertEqual(self.bookings, ["first", "new"])

    def test_idle_rush_accepts_first_request_arriving_after_opening(self):
        self.cards["new"] = card("new")
        requested_at = self.opening + timedelta(seconds=10)

        def tick():
            self.clock += timedelta(seconds=1)
            if self.clock == requested_at:
                monitor.queue_update(lambda data: data["armed"].append("new"))
            return self.clock

        with patch.object(monitor, "now", tick):
            monitor._rush(self.page, [], True, [], Mock())

        self.assertEqual(self.bookings, ["new"])

    def test_late_selection_after_empty_start_is_booked_and_pending_choice_is_kept(self):
        self.clock = self.opening - timedelta(minutes=3)
        self.cards["late"] = card("late")
        portal = MagicMock()
        browser = portal.return_value.__enter__.return_value.chromium.launch.return_value
        browser.new_page.return_value = self.page

        def finish_login(_page):
            monitor.queue_update(lambda data: data.update(armed=["late", "still-waiting"]))
            self.clock = self.opening

        confirmed = dict(self.cards["late"], text="Отменить запись", free=0)
        with patch.multiple(monitor, sync_playwright=portal, login=finish_login,
                            collect=lambda _: {"late": confirmed}):
            monitor.main()

        self.assertEqual(self.bookings, ["late"])
        self.assertEqual(monitor.load_json(monitor.QUEUE_FILE, {})["armed"], ["still-waiting"])


if __name__ == "__main__":
    unittest.main()
