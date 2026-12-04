import os
import unittest
from datetime import datetime, timedelta
from itertools import chain, repeat
from threading import Event
from unittest.mock import Mock, patch

with patch.dict(os.environ, {
    "PORTFOLIO_LOGIN": "fixture-login",
    "PORTFOLIO_PASSWORD": "fixture-password",
    "TG_TOKEN": "fixture-token",
    "TG_CHAT_ID": "0",
}):
    import monitor


class RushFlowTests(unittest.TestCase):
    def test_slow_telegram_notification_does_not_block_second_booking(self):
        first = {
            "idx": 0, "name": "Первая карточка", "text": "",
            "date": "10.12.2030", "time": "09:00", "room": "1", "free": 1,
        }
        second = {
            "idx": 1, "name": "Вторая карточка", "text": "",
            "date": "10.12.2030", "time": "10:00", "room": "2", "free": 1,
        }
        cards = {card["name"]: card for card in (first, second)}
        page = Mock()
        page.locator.return_value.locator.return_value.count.return_value = 0
        second_booked = Event()
        first_notification_saw_second_booking = []

        def book(_page, card, _rule, _live):
            if card is second:
                second_booked.set()
            return True, "Запись подтверждена"

        def send(message):
            if message.startswith(first["name"]):
                first_notification_saw_second_booking.append(second_booked.wait(timeout=1))

        opened_at = datetime(2030, 12, 10, 8, tzinfo=monitor.MSK)
        clock = chain(repeat(opened_at, 10), repeat(opened_at + timedelta(minutes=5)))
        with patch.multiple(
            monitor,
            now=Mock(side_effect=clock),
            prepare_menu=Mock(return_value=True),
            dismiss=Mock(),
            wait_until=Mock(),
            click_otrabotki=Mock(),
            wait_cards=Mock(return_value=cards),
            sync_armed=Mock(),
            try_register=Mock(side_effect=book),
            tg=Mock(side_effect=send),
            report=Mock(),
        ):
            monitor.rush(page, [], True, list(cards))

        self.assertEqual(first_notification_saw_second_booking, [True])


if __name__ == "__main__":
    unittest.main()
