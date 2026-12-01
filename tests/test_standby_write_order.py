from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import unittest


APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "Zendure-zenSDK-proxy"
sys.path.insert(0, str(APP_DIR))

from zendure_proxy_standby import _delayed_standby
from zendure_proxy_state import DeviceState, ProxyState


class StandbyWriteOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_standby_rechecks_active_device_after_waiting_for_write(self):
        state = ProxyState(
            devices=[DeviceState(smart_mode=1)],
            devices_active_idx=[],
            standby_write_lock=asyncio.Lock(),
        )
        posts = []

        class Client:
            async def post(self, payload, *, reason="ha_call"):
                posts.append(payload)
                return {"ack": "pong"}

        device = state.devices[0]
        async with state.standby_write_lock:
            task = asyncio.create_task(
                _delayed_standby(0, state, [Client()], 0, lambda *args: None)
            )
            device.standby_task = task
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(posts, [])
            state.devices_active_idx = [0]
        await task

        self.assertEqual(posts, [])
        self.assertIsNone(device.standby_task)

    async def test_old_standby_task_keeps_replacement_registered(self):
        device = DeviceState(smart_mode=1)
        state = ProxyState(devices=[device])
        task = asyncio.create_task(
            _delayed_standby(0, state, [], 0, lambda *args: None)
        )
        device.standby_task = task
        await asyncio.sleep(0)

        task.cancel()
        replacement = asyncio.create_task(asyncio.sleep(0))
        device.standby_task = replacement
        await task
        await replacement

        self.assertIs(device.standby_task, replacement)
