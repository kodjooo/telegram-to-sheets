"""Digest signals must never be directly forwarded or trigger urgent alerts."""
import ast
import asyncio
from datetime import datetime, timedelta
import json
import logging
import os
from pathlib import Path
import random
import shutil
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


class DigestOnlyRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        source = Path(__file__).resolve().parents[1] / 'alert_watcher.py'
        tree = ast.parse(source.read_text())
        names = {'main', 'find_matches', 'build_alert_text', 'can_send',
                 'read_last_id', 'save_last_id', 'read_state', 'save_state'}
        functions = [node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
        self.assertEqual({node.name for node in functions}, names)
        self.client = AsyncMock()
        self.client.is_user_authorized.return_value = True
        self.factory = MagicMock(return_value=self.client)
        self.ns = dict(os=os, json=json, logging=logging, shutil=shutil, sqlite3=sqlite3,
                       random=random, asyncio=asyncio, datetime=datetime, timedelta=timedelta,
                       BASE_DIR=str(root), CONFIG_PATH=str(root / 'config.json'), TMP_DIR=str(root),
                       ALERT_LAST_ID_FILE=str(root / 'cursor'), ALERT_STATE_FILE=str(root / 'state'),
                       TELEGRAM_CONNECT_RETRIES=1, TELEGRAM_RETRY_DELAYS_SEC=[0], FETCH_LIMIT=300,
                       MAX_PENDING=500, ALERT_INTERVAL_MIN=30, MAX_LINES_PER_MESSAGE=25,
                       WB_BALANCE_MARKER='[wb-balance]', DEMO_KEYS_MARKER='[demo-keys]',
                       TelegramClient=self.factory, get_telegram_proxy=lambda config: None,
                       load_alert_triggers=lambda config: [('production.error', 'Обычная критичная ошибка')],
                       prepare_session_paths=lambda name: (str(root / 'source.session'), 'session', str(root / 'session.session')),
                       ForwardMessagesRequest=MagicMock(side_effect=AssertionError('forward forbidden')))
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), self.ns)
        (root / 'source.session').write_bytes(b'fake sqlite session')
        (root / 'config.json').write_text(json.dumps(dict(chat_id=-100, alert_chat_id=-200,
                                                          report_channel_id=-300, api_id=1, api_hash='fake')))

    async def run_watcher(self, messages):
        async def iterate(*args, **kwargs):
            for message in messages:
                if message.id > kwargs['min_id']:
                    yield message
        self.client.iter_messages = MagicMock(side_effect=iterate)
        # Avoid changing the process cwd, while using actual temporary cursor/state IO.
        with patch.object(os, 'chdir'):
            await self.ns['main']()
        self.factory.assert_called()
        self.client.connect.assert_awaited()
        self.client.disconnect.assert_awaited()
        self.client.assert_not_awaited()
        self.ns['ForwardMessagesRequest'].assert_not_called()

    def signals(self):
        return [SimpleNamespace(id=11, message='production.ERROR: [wb-balance] raw JSON'),
                SimpleNamespace(id=12, message='production.ERROR: [demo-keys] raw JSON')]

    async def test_signals_only_advance_cursor_without_direct_send_even_broad_trigger(self):
        await self.run_watcher(self.signals())
        self.assertEqual(self.ns['read_last_id'](), 12)
        self.assertEqual(self.ns['read_state']()['pending'], [])
        self.client.send_message.assert_not_awaited()
        await self.run_watcher(self.signals())
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.client.iter_messages.call_args.kwargs['min_id'], 12)

    async def test_mixed_batch_sends_only_normal_critical_alert(self):
        messages = self.signals() + [SimpleNamespace(id=13, message='production.ERROR: database unavailable')]
        await self.run_watcher(messages)
        self.client.send_message.assert_awaited_once()
        destination, text = self.client.send_message.await_args.args
        self.assertEqual(destination, -200)
        self.assertIn('Обычная критичная ошибка', text)
        self.assertNotIn('[wb-balance]', text)
        self.assertNotIn('[demo-keys]', text)
        self.assertEqual(self.ns['read_last_id'](), 13)
        self.assertEqual(self.ns['read_state']()['pending'], [])
        self.assertIsNotNone(self.ns['read_state']()['last_sent'])

    async def test_normal_alert_rate_limit_retains_pending_without_signals(self):
        self.ns['save_state']({'last_sent': datetime.now().isoformat(), 'pending': []})
        await self.run_watcher(self.signals() + [SimpleNamespace(id=13, message='production.ERROR: database unavailable')])
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.ns['read_state']()['pending'], [{'category': 'Обычная критичная ошибка'}])
        self.assertEqual(self.ns['read_last_id'](), 13)

    def test_find_matches_excludes_both_signals_with_marker_specific_triggers(self):
        triggers = [('[wb-balance]', 'WB'), ('[demo-keys]', 'Demo'), ('production.error', 'Normal')]
        self.assertEqual(self.ns['find_matches'](self.signals(), triggers), [])
        self.assertEqual(self.ns['find_matches']([SimpleNamespace(message='production.ERROR: real failure')], triggers), [{'category': 'Normal'}])


if __name__ == '__main__':
    unittest.main()
