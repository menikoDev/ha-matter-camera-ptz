"""Tests for quick PTZ presses and Busy answers. Runs without Home Assistant."""
import asyncio
import importlib.util
from pathlib import Path
import sys
import types
import unittest


class HAError(RuntimeError):
    pass


def load_api():
    """Load api.py with stubs and leave sys.modules as it was."""
    stubs = {
        "aiohttp": {"ClientError": OSError, "WSMsgType": types.SimpleNamespace(TEXT=1)},
        "homeassistant": {},
        "homeassistant.core": {"HomeAssistant": object},
        "homeassistant.exceptions": {"HomeAssistantError": HAError},
        "homeassistant.helpers": {},
        "homeassistant.helpers.aiohttp_client": {"async_get_clientsession": lambda hass: None},
    }
    saved = {name: sys.modules.get(name) for name in stubs}
    root = Path(__file__).resolve().parents[1] / "custom_components/matter_camera_ptz"
    package = types.ModuleType("ptz_under_test")
    package.__path__ = [str(root)]
    sys.modules["ptz_under_test"] = package
    try:
        for name, names in stubs.items():
            stub = types.ModuleType(name)
            stub.__dict__.update(names)
            sys.modules[name] = stub
        spec = importlib.util.spec_from_file_location("ptz_under_test.api", root / "api.py")
        api = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(api)
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old
    return api


api = load_api()
api.BUSY_RETRY_DELAY = 0.01


class PTZQueueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.sent = []
        self.answers = []

        async def request(hass, url, command, args):
            await asyncio.sleep(0.005)
            answer = self.answers.pop(0) if self.answers else None
            if answer:
                raise answer
            self.sent.append(args["payload"])

        api.async_matter_request = request
        self.ptz = api.MatterCameraPTZ(None, "ws://x", 1, 2, 0.02)

    async def test_quick_presses_become_one_more_move(self):
        await asyncio.gather(*(self.ptz.async_move("right", 30) for _ in range(4)))
        self.assertEqual(self.sent, [{"panDelta": 30}, {"panDelta": 90}])

    async def test_opposite_presses_cancel_out(self):
        await asyncio.gather(
            self.ptz.async_move("up", 12),
            self.ptz.async_move("left", 30),
            self.ptz.async_move("right", 30),
        )
        self.assertEqual(self.sent, [{"tiltDelta": 12}])

    async def test_queue_is_limited(self):
        await asyncio.gather(*(self.ptz.async_move("left", 60) for _ in range(9)))
        self.assertEqual(self.sent, [{"panDelta": -60}, {"panDelta": -180}])

    async def test_busy_is_retried(self):
        self.answers = [api.MatterBusyError("Busy"), api.MatterBusyError("Busy")]
        await self.ptz.async_move("right", 30)
        self.assertEqual(self.sent, [{"panDelta": 30}])

    async def test_endless_busy_is_reported_and_does_not_block(self):
        self.answers = [api.MatterBusyError("Busy")] * (api.BUSY_RETRIES + 1)
        with self.assertRaises(HAError):
            await self.ptz.async_move("right", 30)
        await self.ptz.async_move("left", 30)
        self.assertEqual(self.sent, [{"panDelta": -30}])

    async def test_saved_position_replaces_waiting_presses(self):
        self.ptz.cooldown = 0.05
        await self.ptz.async_move("right", 30)
        waiting = asyncio.create_task(self.ptz.async_move("right", 30))
        await asyncio.sleep(0.01)
        await self.ptz.async_move_to_preset(3)
        await waiting
        self.assertEqual(self.sent, [{"panDelta": 30}, {"presetId": 3}])

    async def test_presses_after_a_saved_position_are_kept(self):
        self.ptz.cooldown = 0.05
        turn = asyncio.create_task(self.ptz.async_move_to_preset(3))
        await asyncio.sleep(0.02)
        await self.ptz.async_move("up", 12)
        await turn
        self.assertEqual(self.sent, [{"presetId": 3}, {"tiltDelta": 12}])

    async def test_failed_position_does_not_block(self):
        self.answers = [HAError("offline")]
        with self.assertRaises(HAError):
            await self.ptz.async_move_to_preset(3)
        await self.ptz.async_move("left", 30)
        self.assertEqual(self.sent, [{"panDelta": -30}])

    async def test_other_errors_are_not_retried(self):
        self.answers = [HAError("offline")]
        with self.assertRaises(HAError):
            await self.ptz.async_move("right", 30)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
