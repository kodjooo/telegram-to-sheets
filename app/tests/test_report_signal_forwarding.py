"""Exercise production forwarding functions without importing external clients."""
import ast
import hashlib
import logging
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock


class DuplicateError(Exception):
    pass


class ForwardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.wb = str(Path(self.directory.name, 'wb'))
        self.demo = str(Path(self.directory.name, 'demo'))
        source = Path(__file__).resolve().parents[1] / 'alert_watcher.py'
        names = {'forward_report_signal', 'forward_wb_balance', 'forward_demo_keys'}
        tree = ast.parse(source.read_text())
        functions = [node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name in names]
        self.assertEqual({node.name for node in functions}, names)
        self.ns = dict(hashlib=hashlib, logging=logging, os=os,
                       ForwardMessagesRequest=lambda **kwargs: SimpleNamespace(**kwargs),
                       RandomIdDuplicateError=DuplicateError,
                       WB_BALANCE_LAST_ID_FILE=self.wb, DEMO_KEYS_LAST_ID_FILE=self.demo)
        exec(compile(ast.Module(body=functions, type_ignores=[]), str(source), 'exec'), self.ns)
        self.client = AsyncMock()
        self.client.get_input_entity.side_effect = lambda identity: f'peer:{identity}'

    async def send(self, kind, ids, destination=-200):
        await self.ns['forward_' + kind](self.client, -100, destination,
                                         [SimpleNamespace(id=identity) for identity in ids])

    async def test_independent_cursors_sorted_and_repeated_message_skipped(self):
        await self.send('wb_balance', [9, 3, 5])
        self.assertEqual([call.args[0].id for call in self.client.await_args_list], [[3], [5], [9]])
        self.assertEqual(Path(self.wb).read_text(), '9')
        self.assertFalse(Path(self.demo).exists())
        self.client.reset_mock()
        await self.send('wb_balance', [3, 5, 9])
        self.client.assert_not_awaited()
        await self.send('demo_keys', [5])
        self.client.assert_awaited_once()
        self.assertEqual(Path(self.demo).read_text(), '5')
        self.assertEqual(Path(self.wb).read_text(), '9')
        request = self.client.await_args.args[0]
        self.assertEqual(request.from_peer, 'peer:-100')
        self.assertEqual(request.to_peer, 'peer:-200')

    async def test_lost_response_retry_reuses_exact_legacy_wb_identity(self):
        self.client.side_effect = TimeoutError('delivered, response lost')
        with self.assertRaises(TimeoutError):
            await self.send('wb_balance', [7])
        first = self.client.await_args.args[0]
        self.assertFalse(Path(self.wb).exists())
        self.client.side_effect = DuplicateError('Telegram already accepted request')
        await self.send('wb_balance', [7])
        retry = self.client.await_args.args[0]
        expected = int.from_bytes(hashlib.sha256(b'wb-balance:-100:-200:7').digest()[:8], 'big', signed=True)
        self.assertEqual(first.random_id, [expected])
        self.assertEqual(retry.random_id, first.random_id)
        self.assertEqual(Path(self.wb).read_text(), '7')
        self.client.reset_mock()
        await self.send('wb_balance', [7])
        self.client.assert_not_awaited()

    async def test_failure_retains_last_success_and_demo_has_own_identity(self):
        await self.send('demo_keys', [4])
        first_id = self.client.await_args.args[0].random_id
        expected = int.from_bytes(hashlib.sha256(b'demo-keys:-100:-200:4').digest()[:8], 'big', signed=True)
        self.assertEqual(first_id, [expected])
        self.client.side_effect = ConnectionError('network down')
        with self.assertRaises(ConnectionError):
            await self.send('demo_keys', [6])
        self.assertEqual(Path(self.demo).read_text(), '4')
        self.assertFalse(Path(self.wb).exists())

    async def test_missing_and_same_destination_refused_before_network(self):
        for kind in ('wb_balance', 'demo_keys'):
            for destination in (None, '', 0, -100, '-100'):
                with self.subTest(kind=kind, destination=destination):
                    with self.assertRaises(ValueError):
                        await self.send(kind, [1], destination)
        self.client.assert_not_awaited()
        self.client.get_input_entity.assert_not_awaited()
        self.assertFalse(Path(self.wb).exists())
        self.assertFalse(Path(self.demo).exists())


if __name__ == '__main__':
    unittest.main()
