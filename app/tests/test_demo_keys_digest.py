import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from demo_keys_digest import demo_keys_digest_line


class DemoKeysDigestTests(unittest.TestCase):
    now = datetime(2026, 11, 23, 12, tzinfo=timezone.utc)

    def row(self, identifier, hours=0, text='Сигнал', seconds=0):
        date = self.now + timedelta(hours=hours, seconds=seconds)
        return [str(identifier), date.strftime('%Y-%m-%d %H:%M:%S'), 'prefix [demo-keys] ' + text]

    def test_inclusive_boundaries_and_outside(self):
        self.assertEqual(demo_keys_digest_line([self.row(1, hours=-24)], now=self.now), '🔑 [demo-keys] Сигнал')
        self.assertEqual(demo_keys_digest_line([self.row(1, hours=-24, seconds=-1), self.row(2, seconds=1)], now=self.now), '')
        self.assertEqual(demo_keys_digest_line([self.row(1)], now=self.now), '🔑 [demo-keys] Сигнал')

    def test_latest_date_then_numeric_id(self):
        rows = [self.row(100, hours=-1, text='old'), self.row(9, text='nine'), self.row(10, text='ten')]
        self.assertEqual(demo_keys_digest_line(rows, now=self.now), '🔑 [demo-keys] ten')

    def test_multiline_prose_kept_trailing_json_removed(self):
        text = 'Новый формат\nКлюч обновлён полностью.\nЕщё строка!'
        self.assertEqual(demo_keys_digest_line([self.row(1, text=text+' {"status":"ok","nested":{"x":1}}')], now=self.now), '🔑 [demo-keys] '+text)

    def test_unknown_and_malformed_json_preserved(self):
        for text in ('Незнакомый формат', 'Текст {не JSON}', 'Текст {"broken":', 'Текст {"a":1} и продолжение'):
            self.assertEqual(demo_keys_digest_line([self.row(1, text=text)], now=self.now), '🔑 [demo-keys] '+text)

    def test_invalid_and_empty_messages_do_not_hide_valid(self):
        rows = [self.row(1, hours=-1), self.row(2, text=''), ['bad', 'bad', '[demo-keys] bad'], [], ['2', 'bad', '[demo-keys] bad'], ['2', '2026-11-23 12:00:00', 'unrelated']]
        self.assertEqual(demo_keys_digest_line(rows, now=self.now), '🔑 [demo-keys] Сигнал')

    def test_json_only_signal_is_not_lost(self):
        self.assertEqual(demo_keys_digest_line([self.row(3, text='{"status":"ok"}')], now=self.now),
                         '🔑 [demo-keys] {"status":"ok"}')

    def test_aware_timezone_equivalence_and_naive_rejected(self):
        rows = [self.row(1)]
        self.assertEqual(demo_keys_digest_line(rows, now=self.now), demo_keys_digest_line(rows, now=self.now.astimezone(timezone(timedelta(hours=3)))))
        with self.assertRaises(ValueError):
            demo_keys_digest_line(rows, now=self.now.replace(tzinfo=None))


if __name__ == '__main__':
    unittest.main()
