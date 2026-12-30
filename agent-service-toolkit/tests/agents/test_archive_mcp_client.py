"""Failure contracts for request-scoped MCP reads; no business credentials."""
import asyncio
import json
import unittest
from types import SimpleNamespace
from datetime import timedelta
from unittest.mock import AsyncMock

import anyio
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

from agents.archive_mcp_client import _invoke


class McpFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_failures_do_not_leak_or_retry(self):
        for error in (OSError('sensitive transport detail'), TimeoutError(),
                      anyio.EndOfStream(), anyio.BrokenResourceError(),
                      anyio.ClosedResourceError(),
                      McpError(ErrorData(code=-32000, message='sensitive detail'))):
            client = SimpleNamespace(call_tool=AsyncMock(side_effect=error))
            self.assertEqual(json.loads(await _invoke(client, 'get_employee', {})),
                             {'status': 'unavailable'})
            client.call_tool.assert_awaited_once()
            self.assertEqual(client.call_tool.await_args.kwargs['read_timeout_seconds'],
                             timedelta(seconds=15))

    async def test_bad_results_are_safe_and_next_call_recovers(self):
        for response in (
            SimpleNamespace(isError=True),
            SimpleNamespace(isError=False, structuredContent=None, content=[]),
            SimpleNamespace(isError=False, structuredContent=None,
                            content=[SimpleNamespace(text='private invalid json')]),
            SimpleNamespace(isError=False, structuredContent=['invalid']),
            SimpleNamespace(isError=False, structuredContent={'data': 'missing status'}),
        ):
            client = SimpleNamespace(call_tool=AsyncMock(return_value=response))
            self.assertEqual(json.loads(await _invoke(client, 'get_employee', {})),
                             {'status': 'upstream_error'})
            client.call_tool.return_value = SimpleNamespace(
                isError=False, structuredContent={'status': 'ok', 'data': {'id': 1}})
            self.assertEqual(json.loads(await _invoke(client, 'get_employee', {}))['status'], 'ok')

    async def test_authentication_and_authorization_are_preserved(self):
        for state in ('unauthenticated', 'forbidden', 'unavailable'):
            client = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
                isError=False, structuredContent=None,
                content=[SimpleNamespace(text=json.dumps({'status': state}))])))
            self.assertEqual(json.loads(await _invoke(client, 'get_employee', {}))['status'], state)

    async def test_cancellation_propagates(self):
        client = SimpleNamespace(call_tool=AsyncMock(side_effect=asyncio.CancelledError()))
        with self.assertRaises(asyncio.CancelledError):
            await _invoke(client, 'get_employee', {})


if __name__ == '__main__':
    unittest.main()
