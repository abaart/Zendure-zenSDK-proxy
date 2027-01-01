from __future__ import annotations

import asyncio
import contextlib
from copy import deepcopy
import json
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "apps" / "Zendure-zenSDK-proxy"
sys.path.insert(0, str(APP_DIR))


def _install_fake_appdaemon() -> None:
    appdaemon = types.ModuleType("appdaemon")
    plugins = types.ModuleType("appdaemon.plugins")
    hass = types.ModuleType("appdaemon.plugins.hass")
    hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")

    class Hass:
        pass

    hassapi.Hass = Hass
    sys.modules.setdefault("appdaemon", appdaemon)
    sys.modules.setdefault("appdaemon.plugins", plugins)
    sys.modules.setdefault("appdaemon.plugins.hass", hass)
    sys.modules.setdefault("appdaemon.plugins.hass.hassapi", hassapi)


def _install_fake_aiohttp() -> None:
    aiohttp = types.ModuleType("aiohttp")
    web = types.ModuleType("aiohttp.web")

    class Request:
        pass

    class Response:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class Application:
        def __init__(self):
            self.router = types.SimpleNamespace(add_get=lambda *args, **kwargs: None,
                                                add_post=lambda *args, **kwargs: None)

    class AppRunner:
        def __init__(self, app):
            self.app = app

        async def setup(self):
            return None

        async def cleanup(self):
            return None

    class TCPSite:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        async def start(self):
            return None

    class ClientTimeout:
        def __init__(self, total=None):
            self.total = total

    class TCPConnector:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    class ClientSession:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs
            self.closed = False

        async def close(self):
            self.closed = True
            return None

    def json_response(data, status=200):
        return Response(data=data, status=status)

    web.Request = Request
    web.Response = Response
    web.Application = Application
    web.AppRunner = AppRunner
    web.TCPSite = TCPSite
    web.json_response = json_response
    aiohttp.web = web
    aiohttp.ClientTimeout = ClientTimeout
    aiohttp.TCPConnector = TCPConnector
    aiohttp.ClientSession = ClientSession
    sys.modules.setdefault("aiohttp", aiohttp)
    sys.modules.setdefault("aiohttp.web", web)


_install_fake_appdaemon()
_install_fake_aiohttp()

from zendure_proxy import ZendureProxy  # noqa: E402
from zendure_proxy_config import Config  # noqa: E402
from zendure_proxy_device_client import DeviceClient  # noqa: E402
from zendure_proxy_get_handler import build_combined_response, execute_get  # noqa: E402
from zendure_proxy_ha_sensors import build_proxy_ha_sensors  # noqa: E402
from zendure_proxy_health import (  # noqa: E402
    degraded_power_by_index,
    eligible_device_indices,
    health_summary,
    post_failure_response,
    post_response_error,
    post_response_failed,
    public_post_response,
    record_get_results,
    response_with_proxy_health,
)
from zendure_proxy_metrics import MetricsRegistry, render_metrics_dashboard  # noqa: E402
from zendure_proxy_mqtt_discovery import mqtt_sensor_config  # noqa: E402
from zendure_proxy_post_handler import execute_post  # noqa: E402
from zendure_proxy_power import now  # noqa: E402
from zendure_proxy_state import DeviceState, ProxyState  # noqa: E402


class AppDaemonAsyncBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolve_appdaemon_result_accepts_task_and_direct_value(self) -> None:
        task = asyncio.create_task(asyncio.sleep(0, result="1;2;3"))

        self.assertEqual(
            await ZendureProxy._resolve_appdaemon_result(task),
            "1;2;3",
        )
        self.assertEqual(
            await ZendureProxy._resolve_appdaemon_result("direct-value"),
            "direct-value",
        )

    async def test_publish_proxy_ha_sensors_accepts_async_get_state(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(
            proxy_ha_sensors_enabled=True,
            proxy_ha_sensors_skip_existing=False,
            proxy_ha_sensors_mqtt_discovery_enabled=False,
        )
        proxy._mqtt_api = None
        proxy._mqtt_sensor_error_logged = False
        proxy._proxy_ha_sensor_owned_entities = set()
        written_states: dict[str, tuple[str, dict]] = {}

        def get_state(entity_id: str, attribute=None):
            if entity_id == "input_text.zendure_2400_ac_batterij_volgorde":
                return asyncio.create_task(asyncio.sleep(0, result="1;2;3"))
            return asyncio.create_task(asyncio.sleep(0, result=None))

        def set_state(entity_id: str, state, attributes, replace, check_existence):
            written_states[entity_id] = (state, attributes)
            return asyncio.create_task(asyncio.sleep(0))

        proxy.get_state = get_state
        proxy.set_state = set_state
        proxy._proxy_log = lambda *args, **kwargs: None

        await proxy._publish_proxy_ha_sensors({"properties": {}, "packData": []})

        self.assertIn("sensor.zendure_proxy_versie", written_states)
        self.assertEqual(written_states["sensor.zendure_proxy_versie"][0], "unknown")
        self.assertTrue(
            written_states["sensor.zendure_proxy_versie"][1]["zendure_proxy_managed"]
        )

    async def test_publish_proxy_ha_sensors_continues_after_set_state_error(
        self,
    ) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(
            proxy_ha_sensors_enabled=True,
            proxy_ha_sensors_skip_existing=False,
            proxy_ha_sensors_mqtt_discovery_enabled=False,
        )
        proxy._mqtt_api = None
        proxy._mqtt_sensor_error_logged = False
        proxy._proxy_ha_sensor_owned_entities = set()
        written_entities: set[str] = set()
        log_lines: list[tuple[str, str]] = []

        def get_state(entity_id: str, attribute=None):
            if entity_id == "input_text.zendure_2400_ac_batterij_volgorde":
                return None
            return None

        def set_state(entity_id: str, state, attributes, replace, check_existence):
            if entity_id == "sensor.zendure_1_health":
                raise RuntimeError("set_state failed")
            written_entities.add(entity_id)
            return None

        proxy.get_state = get_state
        proxy.set_state = set_state
        proxy._proxy_log = lambda message, level="INFO", **_kwargs: log_lines.append(
            (message, level)
        )

        await proxy._publish_proxy_ha_sensors({"properties": {}, "packData": []})

        self.assertNotIn("sensor.zendure_1_health", written_entities)
        self.assertIn("sensor.zendure_proxy_versie", written_entities)
        self.assertEqual(len(log_lines), 1)
        self.assertEqual(log_lines[0][1], "WARNING")
        self.assertIn(
            "Proxy sensor publish failed: entity_id=sensor.zendure_1_health",
            log_lines[0][0],
        )

    async def test_first_health_sync_updates_existing_healthy_sensors(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(
            proxy_ha_sensors_enabled=True,
            proxy_ha_sensors_skip_existing=True,
            proxy_ha_sensors_mqtt_discovery_enabled=False,
        )
        proxy._mqtt_api = None
        proxy._mqtt_sensor_error_logged = False
        proxy._proxy_ha_sensor_owned_entities = set()
        written_states: dict[str, tuple[str, dict, bool]] = {}
        log_lines: list[tuple[str, str]] = []

        def get_state(entity_id: str, attribute=None):
            if entity_id == "input_text.zendure_2400_ac_batterij_volgorde":
                return None
            return {
                "state": "Degraded",
                "attributes": {"friendly_name": "Existing REST sensor"},
            }

        def set_state(entity_id: str, state, attributes, replace, check_existence):
            written_states[entity_id] = (state, attributes, replace)
            return None

        proxy.get_state = get_state
        proxy.set_state = set_state
        proxy._proxy_log = lambda message, level="INFO", **_kwargs: log_lines.append(
            (message, level)
        )
        response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "sn_2": "SN2",
                "ipAddress_1": "ip1",
                "ipAddress_2": "ip2",
                "electricLevel_1": 54,
                "electricLevel_2": 55,
            },
            "proxyHealth": {
                "configuredCount": 2,
                "healthyCount": 2,
                "unhealthyCount": 0,
                "excludedCount": 0,
                "recoveringCount": 0,
                "degradedCount": 0,
                "deadCount": 0,
                "unhealthyDevices": [],
                "excludedDevices": [],
                "recoveringDevices": [],
                "degradedDevices": [],
                "deadDevices": [],
            },
        }

        await proxy._publish_health_transition_sensors(response)

        self.assertEqual(
            written_states["sensor.proxy_zendure_pool_healthy"][0],
            "Healthy",
        )
        self.assertEqual(written_states["sensor.zendure_1_health"][0], "Healthy")
        self.assertEqual(written_states["sensor.zendure_2_health"][0], "Healthy")
        self.assertFalse(written_states["sensor.proxy_zendure_pool_healthy"][2])
        self.assertNotIn(
            "zendure_proxy_managed",
            written_states["sensor.proxy_zendure_pool_healthy"][1],
        )
        self.assertEqual(log_lines, [])

    async def test_health_transition_updates_existing_health_sensors_until_recovered(
        self,
    ) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(
            proxy_ha_sensors_enabled=True,
            proxy_ha_sensors_skip_existing=True,
            proxy_ha_sensors_mqtt_discovery_enabled=False,
        )
        proxy._mqtt_api = None
        proxy._mqtt_sensor_error_logged = False
        proxy._proxy_ha_sensor_owned_entities = set()
        written_states: dict[str, tuple[str, dict]] = {}
        log_lines: list[tuple[str, str]] = []

        def get_state(entity_id: str, attribute=None):
            if entity_id == "input_text.zendure_2400_ac_batterij_volgorde":
                return None
            return {
                "state": "old",
                "attributes": {"friendly_name": "Existing REST sensor"},
            }

        def set_state(entity_id: str, state, attributes, replace, check_existence):
            written_states[entity_id] = (state, attributes)
            return None

        proxy.get_state = get_state
        proxy.set_state = set_state
        proxy._proxy_log = lambda message, level="INFO", **_kwargs: log_lines.append(
            (message, level)
        )
        health_item = {
            "slot": 2,
            "serialNumber": "SN2",
            "ipAddress": "ip2",
            "lastSuccessfulGetAgeSeconds": 301.0,
            "lastGetError": "GET returned no response",
            "recoverySecondsRemaining": 0.0,
        }
        response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "sn_2": "SN2",
                "ipAddress_1": "ip1",
                "ipAddress_2": "ip2",
                "electricLevel_2": "unavailable",
                "latestPowerCmd_2": "unavailable",
            },
            "proxyHealth": {
                "configuredCount": 2,
                "healthyCount": 1,
                "unhealthyCount": 1,
                "excludedCount": 1,
                "recoveringCount": 0,
                "degradedCount": 1,
                "deadCount": 0,
                "unhealthyDevices": [health_item],
                "excludedDevices": [health_item],
                "recoveringDevices": [],
                "degradedDevices": [health_item],
                "deadDevices": [],
            },
        }

        await proxy._publish_health_transition_sensors(response)

        self.assertEqual(
            written_states["sensor.proxy_zendure_pool_healthy"][0],
            "Degraded",
        )
        self.assertEqual(written_states["sensor.zendure_2_health"][0], "Degraded")
        self.assertEqual(
            written_states["sensor.zendure_2_laadpercentage"][0],
            "unavailable",
        )
        self.assertEqual(written_states["sensor.zendure_1_health"][0], "Healthy")
        self.assertNotIn(
            "zendure_proxy_managed",
            written_states["sensor.proxy_zendure_pool_healthy"][1],
        )
        self.assertEqual(proxy._proxy_ha_sensor_owned_entities, set())
        self.assertEqual(len(log_lines), 1)
        self.assertEqual(log_lines[0][1], "WARNING")
        self.assertIn("Zendure pool degraded: slot=2", log_lines[0][0])
        self.assertIn("serial=SN2", log_lines[0][0])
        self.assertIn("previous_health_state=Healthy", log_lines[0][0])
        self.assertIn("last_get_error=GET returned no response", log_lines[0][0])

        written_states.clear()
        await proxy._publish_health_transition_sensors(response)

        self.assertEqual(written_states, {})
        self.assertEqual(len(log_lines), 1)

        await proxy._publish_health_transition_sensors(response, force_all=True)

        self.assertEqual(written_states, {})
        self.assertEqual(len(log_lines), 1)
        written_states.clear()

        dead_health_item = {
            **health_item,
            "lastSuccessfulGetAgeSeconds": 2000.0,
            "dead": True,
        }
        dead_response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "sn_2": "SN2",
                "ipAddress_1": "ip1",
                "ipAddress_2": "ip2",
                "electricLevel_2": "unavailable",
                "latestPowerCmd_2": "unavailable",
            },
            "proxyHealth": {
                "configuredCount": 2,
                "healthyCount": 1,
                "unhealthyCount": 1,
                "excludedCount": 1,
                "recoveringCount": 0,
                "degradedCount": 0,
                "deadCount": 1,
                "unhealthyDevices": [dead_health_item],
                "excludedDevices": [dead_health_item],
                "recoveringDevices": [],
                "degradedDevices": [],
                "deadDevices": [dead_health_item],
            },
        }

        await proxy._publish_health_transition_sensors(dead_response)

        self.assertNotIn("sensor.proxy_zendure_pool_healthy", written_states)
        self.assertEqual(written_states["sensor.zendure_2_health"][0], "Dead")
        self.assertNotIn("sensor.zendure_2_laadpercentage", written_states)
        self.assertEqual(len(log_lines), 2)
        self.assertEqual(log_lines[1][1], "WARNING")
        self.assertIn("Zendure pool dead: slot=2", log_lines[1][0])
        self.assertIn("previous_health_state=Degraded", log_lines[1][0])
        written_states.clear()

        healthy_response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "sn_2": "SN2",
                "ipAddress_1": "ip1",
                "ipAddress_2": "ip2",
                "electricLevel_2": 55,
                "latestPowerCmd_2": 0,
            },
            "proxyHealth": {
                "configuredCount": 2,
                "healthyCount": 2,
                "unhealthyCount": 0,
                "excludedCount": 0,
                "recoveringCount": 0,
                "degradedCount": 0,
                "deadCount": 0,
                "unhealthyDevices": [],
                "excludedDevices": [],
                "recoveringDevices": [],
                "degradedDevices": [],
                "deadDevices": [],
            },
        }

        await proxy._publish_health_transition_sensors(healthy_response)

        self.assertEqual(
            written_states["sensor.proxy_zendure_pool_healthy"][0],
            "Healthy",
        )
        self.assertEqual(written_states["sensor.zendure_2_health"][0], "Healthy")
        self.assertEqual(written_states["sensor.zendure_2_laadpercentage"][0], "55")
        self.assertEqual(len(log_lines), 3)
        self.assertEqual(log_lines[2][1], "INFO")
        self.assertIn("Zendure pool recovered: slot=2", log_lines[2][0])
        self.assertIn("previous_health_state=Dead", log_lines[2][0])

        written_states.clear()
        await proxy._publish_health_transition_sensors(dead_response)

        self.assertEqual(written_states["sensor.zendure_2_health"][0], "Dead")
        self.assertEqual(len(log_lines), 4)
        self.assertIn("Zendure pool dead: slot=2", log_lines[3][0])
        self.assertIn("previous_health_state=Healthy", log_lines[3][0])

    async def test_publish_proxy_mqtt_sensor_accepts_async_mqtt_publish(self) -> None:
        published: list[tuple[str, str, bool]] = []

        class FakeMqtt:
            def mqtt_publish(self, topic: str, payload: str, retain: bool):
                published.append((topic, payload, retain))
                return asyncio.create_task(asyncio.sleep(0))

        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(
            proxy_ha_sensors_mqtt_discovery_prefix="homeassistant",
            proxy_ha_sensors_mqtt_state_prefix="zendure_proxy",
            proxy_ha_sensors_mqtt_retain=True,
        )
        proxy._mqtt_api = FakeMqtt()

        await proxy._publish_proxy_mqtt_sensor(
            "sensor.zendure_2_serienummer",
            "SN2",
            {"friendly_name": "Zendure 2 Serienummer"},
            {"proxyVersion": "test-version"},
            "123",
        )

        self.assertEqual(len(published), 3)
        self.assertEqual(
            published[0][0],
            "homeassistant/sensor/zendure_proxy/zendure_2_serienummer/config",
        )
        self.assertEqual(
            published[1][0],
            "zendure_proxy/sensor/zendure_2_serienummer/state",
        )
        self.assertEqual(
            published[2][0],
            "zendure_proxy/sensor/zendure_2_serienummer/attributes",
        )

    async def test_refresh_proxy_ha_sensors_fetches_devices_and_publishes_report(
        self,
    ) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1"])
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1")],
            startup_ts=100.0,
        )
        proxy._clients = [_MutableGetClient(_device(1, "SN1"))]
        proxy._metrics = _FakeMetrics()
        proxy._proxy_ha_sensor_refresh_in_progress = False
        published_responses: list[tuple[dict, bool]] = []
        standby_checks = 0

        async def publish_report_sensors(
            response: dict,
            *,
            force_health_sensor_refresh: bool = False,
        ) -> None:
            published_responses.append((response, force_health_sensor_refresh))

        async def standby_check(_kwargs=None) -> None:
            nonlocal standby_checks
            standby_checks += 1

        proxy._publish_report_sensors = publish_report_sensors
        proxy._standby_check = standby_check
        proxy._mark_passive_zero_timestamps = lambda: None
        proxy._proxy_log = lambda *args, **kwargs: None

        await proxy._refresh_proxy_ha_sensors()

        self.assertEqual(len(published_responses), 1)
        self.assertEqual(published_responses[0][0]["proxyHealth"]["reason"], "fresh")
        self.assertFalse(published_responses[0][1])
        self.assertEqual(proxy._state.devices[0].sn, "SN1")
        self.assertGreater(proxy._state.last_upstream_get_ts, 0)
        self.assertFalse(proxy._state.get_refresh_in_progress)
        self.assertFalse(proxy._proxy_ha_sensor_refresh_in_progress)
        self.assertEqual(standby_checks, 1)

    async def test_refresh_proxy_ha_sensors_keeps_getting_proxy_standby_device(
        self,
    ) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1", "ip2"])
        proxy._state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(ip="ip1", sn="SN1", smart_mode=1),
                DeviceState(
                    ip="ip2",
                    sn="SN2",
                    smart_mode=0,
                    standby_device=True,
                ),
            ],
            startup_ts=100.0,
            devices_active_idx=[0],
        )
        proxy._clients = [
            _MutableGetClient(_device(1, "SN1")),
            _MutableGetClient(_device(2, "SN2")),
        ]
        proxy._metrics = _FakeMetrics()
        proxy._proxy_ha_sensor_refresh_in_progress = False
        published_responses: list[dict] = []

        async def publish_report_sensors(
            response: dict,
            *,
            force_health_sensor_refresh: bool = False,
        ) -> None:
            published_responses.append(response)

        proxy._publish_report_sensors = publish_report_sensors
        proxy._standby_check = _noop_record_depths
        proxy._mark_passive_zero_timestamps = lambda: None
        proxy._proxy_log = lambda *args, **kwargs: None

        await proxy._refresh_proxy_ha_sensors()

        self.assertEqual(proxy._clients[0].get_calls, 1)
        self.assertEqual(proxy._clients[1].get_calls, 1)
        self.assertEqual(
            published_responses[0]["proxyHealth"]["reason"],
            "fresh",
        )
        self.assertEqual(
            published_responses[0]["proxyHealth"]["healthyCount"],
            2,
        )
        self.assertEqual(
            published_responses[0]["proxyHealth"]["unhealthyDevices"],
            [],
        )
        self.assertEqual(published_responses[0]["proxyHealth"]["deadDevices"], [])
        self.assertEqual(
            published_responses[0]["properties"]["smartMode_2"],
            1,
        )

    async def test_refresh_proxy_ha_sensors_skips_overlap(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1"])
        proxy._proxy_ha_sensor_refresh_in_progress = True
        proxy._publish_report_sensors = lambda *_args, **_kwargs: self.fail(
            "_publish_report_sensors should not be called"
        )

        await proxy._refresh_proxy_ha_sensors()

    async def test_initialize_schedules_proxy_sensor_refresh_every_300_seconds(
        self,
    ) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy.args = {
            "ip_zendure_1": "ip1",
            "proxy_ha_sensors_enabled": True,
        }
        proxy._create_file_logger = lambda: None
        proxy._get_mqtt_api = lambda: None
        proxy._restore_metrics_counters_from_ha = _noop_record_depths
        proxy._start_server = _noop_record_depths
        proxy.log = lambda *args, **kwargs: None
        run_every_calls: list[tuple[object, str, int]] = []

        async def register_endpoint(*args, **kwargs):
            return f"endpoint-{len(args)}"

        async def register_route(*args, **kwargs):
            return f"route-{len(args)}"

        async def run_every(callback, start, interval):
            run_every_calls.append((callback, start, interval))
            return f"timer-{interval}"

        proxy.register_endpoint = register_endpoint
        proxy.register_route = register_route
        proxy.run_every = run_every

        class FakeDeviceClient:
            def __init__(self, *args, **kwargs):
                return None

            async def close(self):
                return None

        with patch("zendure_proxy.DeviceClient", FakeDeviceClient):
            await proxy.initialize()

        proxy._processor_task.cancel()
        try:
            await proxy._processor_task
        except asyncio.CancelledError:
            pass

        self.assertIn(
            (proxy._refresh_proxy_ha_sensors, "now", 300),
            run_every_calls,
        )
        self.assertIn((proxy._publish_metrics_sensors, "now", 10), run_every_calls)
        self.assertFalse(hasattr(proxy, "_proxy_ha_degraded_slots"))

    async def test_gielz_compat_endpoint_routes_report_path_to_get(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        calls: list[str] = []

        async def execute_report():
            calls.append("report")
            return {"ok": "report"}, 200

        proxy._execute_report_request = execute_report
        request = types.SimpleNamespace(
            method="GET",
            query={"path": "/properties/report"},
        )

        data, status = await proxy._api_gielz_compat({}, {"request": request})

        self.assertEqual((data, status), ({"ok": "report"}, 200))
        self.assertEqual(calls, ["report"])

    async def test_gielz_compat_endpoint_routes_write_path_to_post(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        calls: list[dict] = []

        async def execute_write(payload):
            calls.append(payload)
            return {"ack": "pong"}, 200

        payload = {"sn": "SN1", "properties": {"inputLimit": 1000}}
        proxy._execute_write_request = execute_write
        request = types.SimpleNamespace(
            method="POST",
            query={"path": "/properties/write"},
        )

        data, status = await proxy._api_gielz_compat(
            payload,
            {"request": request},
        )

        self.assertEqual((data, status), ({"ack": "pong"}, 200))
        self.assertEqual(calls, [payload])

    async def test_gielz_compat_endpoint_rejects_unknown_path(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        request = types.SimpleNamespace(
            method="GET",
            query={"path": "/api/v1/data"},
        )

        data, status = await proxy._api_gielz_compat({}, {"request": request})

        self.assertEqual(status, 404)
        self.assertEqual(data, {"error": "Unsupported Zendure API path: api/v1/data"})

    async def test_report_request_returns_cache_after_ha_get_timeout(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1"],
            ha_get_response_timeout=0.01,
            get_cache_max_age=999999999.0,
        )
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1", sn="SN1")],
            startup_ts=100.0,
            latest_get_ts=100.0,
            last_get_response={
                "proxyVersion": "test",
                "packData": [],
                "properties": {"sn_1": "SN1", "ipAddress_1": "ip1"},
            },
        )
        proxy._queue = _NeverResolvingQueue()
        proxy._metrics = _FakeMetrics()
        proxy._publish_proxy_ha_sensors = _noop_publish
        proxy._record_incoming_depths = _noop_record_depths
        proxy._debug_capture_payload = lambda *args, **kwargs: None

        data, status = await proxy._execute_report_request()

        self.assertEqual(status, 200)
        self.assertEqual(data["proxyHealth"]["reason"], "ha_get_timeout")
        self.assertTrue(data["proxyHealth"]["servedFromCache"])

    async def test_report_rate_limit_uses_last_upstream_get_timestamp(self) -> None:
        current_ts = now()
        response = {
            "proxyHealth": {"servedFromCache": False, "reason": "fresh"},
            "packData": [],
            "properties": {"sn_1": "SN1", "ipAddress_1": "ip1"},
        }
        queue = _ImmediateGetQueue(response)
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1"],
            ha_get_response_timeout=0.1,
            get_cache_max_age=300.0,
            get_rate_limit_window=1.0,
        )
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1", sn="SN1")],
            startup_ts=current_ts - 10.0,
            last_ha_get_ts=current_ts,
            last_upstream_get_ts=current_ts - 2.0,
            latest_get_ts=current_ts,
            last_get_response={
                "proxyVersion": "test",
                "packData": [],
                "properties": {"sn_1": "SN1", "ipAddress_1": "ip1"},
            },
        )
        proxy._queue = queue
        proxy._metrics = _FakeMetrics()
        proxy._publish_proxy_ha_sensors = _noop_publish
        proxy._record_incoming_depths = _noop_record_depths
        proxy._debug_capture_payload = lambda *args, **kwargs: None
        proxy._standby_check = _noop_record_depths
        proxy._mark_passive_zero_timestamps = lambda: None

        data, status = await proxy._execute_report_request()

        self.assertEqual(status, 200)
        self.assertEqual(queue.enqueue_get_calls, 1)
        self.assertNotEqual(data["proxyHealth"]["reason"], "rate_limited")

    async def test_report_rate_limit_returns_cache_for_recent_upstream_get(self) -> None:
        current_ts = now()
        queue = _ImmediateGetQueue(
            {
                "proxyHealth": {"servedFromCache": False, "reason": "fresh"},
                "packData": [],
                "properties": {"sn_1": "SN1", "ipAddress_1": "ip1"},
            }
        )
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1"],
            ha_get_response_timeout=0.1,
            get_cache_max_age=300.0,
            get_rate_limit_window=1.0,
        )
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1", sn="SN1")],
            startup_ts=current_ts - 10.0,
            last_ha_get_ts=0.0,
            last_upstream_get_ts=current_ts,
            latest_get_ts=current_ts,
            last_get_response={
                "proxyVersion": "test",
                "packData": [],
                "properties": {"sn_1": "SN1", "ipAddress_1": "ip1"},
            },
        )
        proxy._queue = queue
        proxy._metrics = _FakeMetrics()
        published_reasons: list[str] = []

        async def publish_report_sensors(response: dict) -> None:
            published_reasons.append(response["proxyHealth"]["reason"])

        proxy._publish_report_sensors = publish_report_sensors
        proxy._record_incoming_depths = _noop_record_depths
        proxy._debug_capture_payload = lambda *args, **kwargs: None

        data, status = await proxy._execute_report_request()

        self.assertEqual(status, 200)
        self.assertEqual(queue.enqueue_get_calls, 0)
        self.assertEqual(data["proxyHealth"]["reason"], "rate_limited")
        self.assertTrue(data["proxyHealth"]["servedFromCache"])
        self.assertEqual(published_reasons, [])

    async def test_rapid_report_requests_use_one_upstream_get_per_window(self) -> None:
        clock = _FakeClock(base=1000.0, step=0.1)
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1"],
            ha_get_response_timeout=0.1,
            get_cache_max_age=300.0,
            get_rate_limit_window=1.0,
        )
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1", sn="SN1")],
            startup_ts=clock.now() - 10.0,
        )
        queue = _ClockedGetQueue(proxy._state, proxy._cfg, clock)
        proxy._queue = queue
        proxy._metrics = _FakeMetrics()
        proxy._publish_proxy_ha_sensors = _noop_publish
        proxy._record_incoming_depths = _noop_record_depths
        proxy._debug_capture_payload = lambda *args, **kwargs: None
        proxy._standby_check = _noop_record_depths
        proxy._mark_passive_zero_timestamps = lambda: None

        responses = []
        with patch("zendure_proxy.now", clock.now):
            for tick in range(25):
                clock.tick = tick
                data, status = await proxy._execute_report_request()

                self.assertEqual(status, 200)
                responses.append(data)

        reasons = [data["proxyHealth"]["reason"] for data in responses]
        fresh_indices = [
            idx for idx, reason in enumerate(reasons) if reason == "fresh"
        ]

        self.assertEqual(queue.enqueue_get_calls, 3)
        self.assertEqual(fresh_indices, [0, 11, 22])
        self.assertEqual(reasons.count("rate_limited"), 22)
        self.assertEqual(responses[10]["properties"]["freshCounter"], 1)
        self.assertEqual(responses[11]["properties"]["freshCounter"], 2)
        self.assertEqual(responses[21]["properties"]["freshCounter"], 2)
        self.assertEqual(responses[22]["properties"]["freshCounter"], 3)

    async def test_processor_updates_cache_and_answers_pending_gets(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1"], get_cache_max_age=300.0)
        proxy._state = ProxyState(
            device_count=1,
            devices=[DeviceState(ip="ip1", sn="SN1")],
            startup_ts=100.0,
        )
        client = _DelayedGetClient(_device(1, "SN1"))
        proxy._clients = [client]
        proxy._queue = __import__("zendure_proxy_queue").RequestQueue()
        proxy._metrics = _FakeMetrics()
        proxy._proxy_log = lambda *args, **kwargs: None
        proxy._record_incoming_depths = _noop_record_depths
        proxy._publish_proxy_ha_sensors = _noop_publish
        proxy._standby_check = _noop_record_depths
        proxy._mark_passive_zero_timestamps = lambda: None

        processor = asyncio.create_task(proxy._processor())
        first = await proxy._queue.enqueue_get()
        await asyncio.sleep(0)
        second = await proxy._queue.enqueue_get()
        client.release()

        first_data = await asyncio.wait_for(first, timeout=1)
        second_data = await asyncio.wait_for(second, timeout=1)
        processor.cancel()
        await processor

        self.assertEqual(first_data["properties"]["sn_1"], "SN1")
        self.assertEqual(second_data["properties"]["sn_1"], "SN1")
        self.assertGreater(proxy._state.last_upstream_get_ts, 0)
        self.assertEqual(proxy._state.last_get_response["properties"]["sn_1"], "SN1")

    async def test_restarted_proxy_resumes_the_command_the_batteries_still_execute(self) -> None:
        from zendure_proxy_queue import RequestQueue

        class Battery:
            def __init__(self, idx, soc, input_limit):
                self.report = _device(idx, f"SN{idx}")
                self.report["properties"].update(
                    acMode=1, inputLimit=input_limit, outputLimit=0,
                    gridInputPower=input_limit, outputHomePower=0,
                    electricLevel=soc, socLimit=0, chargeMaxLimit=1000, smartMode=1,
                )
                self.posts = []

            async def get(self):
                return deepcopy(self.report)

            async def post(self, payload, *, reason="ha_call"):
                self.posts.append(payload["properties"])
                self.report["properties"].update(payload["properties"])
                return {"ack": "pong"}

        batteries = [Battery(1, 83, 237), Battery(2, 14, 0), Battery(3, 99, 293)]
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1", "ip2", "ip3"], get_rate_limit_window=0)
        proxy._state = ProxyState(
            device_count=3, startup_ts=now(),
            devices=[DeviceState(ip=f"ip{idx}") for idx in (1, 2, 3)],
        )
        proxy._clients = batteries
        proxy._queue = RequestQueue()
        proxy._metrics = MetricsRegistry(3)
        proxy._proxy_log = lambda *args, **kwargs: None
        proxy._publish_report_sensors = _noop_publish
        processor = asyncio.create_task(proxy._processor())

        async def report():
            response = await asyncio.wait_for(await proxy._queue.enqueue_get(), timeout=1)
            await asyncio.sleep(0)
            if getattr(proxy, "_repeat_task", None):
                await asyncio.wait_for(proxy._repeat_task, timeout=1)
            return response

        try:
            first = await report()
            self.assertEqual(first["properties"]["inputLimit"], 530)
            self.assertEqual([battery.posts for battery in batteries], [[], [], []])

            batteries[2].report["properties"].update(
                electricLevel=100, socLimit=1, gridInputPower=0,
            )
            proxy._state.latest_power_message_ts -= 31
            await report()

            limits = [battery.report["properties"]["inputLimit"] for battery in batteries]
            self.assertGreater(limits[1], 0)
            self.assertEqual(limits[2], 0)
            self.assertAlmostEqual(sum(limits), 530, delta=len(limits))
        finally:
            processor.cancel()
            await processor

    def test_restarted_proxy_only_resumes_an_unambiguous_command(self) -> None:
        from zendure_proxy_post_handler import resume_power_command

        def report(mode, watts):
            limit = {1: "inputLimit", 2: "outputLimit"}.get(mode, "inputLimit")
            return {"properties": {
                "acMode": mode, "inputLimit": 0, "outputLimit": 0, limit: watts,
            }}

        cases = {
            "discharging": ([report(2, 300), report(2, 200)], -500),
            "idle": ([report(1, 0), report(2, 0)], 0),
            "opposite directions": ([report(1, 300), report(2, 200)], 0),
            "one battery has not answered yet": ([report(1, 300), None], 0),
        }
        for name, (reports, expected) in cases.items():
            with self.subTest(name):
                state = ProxyState(device_count=2, devices=[
                    DeviceState(ip=f"ip{idx}", last_response=data)
                    for idx, data in enumerate(reports, 1)
                ])
                resume_power_command(state, Config(device_ips=["ip1", "ip2"]), lambda *_a, **_k: None)
                self.assertEqual(state.latest_power_cmd, expected)
                self.assertEqual(state.last_post_payload is not None, expected != 0)

        with self.subTest("a new command wins"):
            state = ProxyState(
                device_count=1, latest_power_message_ts=now(),
                devices=[DeviceState(ip="ip1", last_response=report(1, 300))],
            )
            resume_power_command(state, Config(device_ips=["ip1"]), lambda *_a, **_k: None)
            self.assertIsNone(state.last_post_payload)

    async def test_hanging_get_shares_upstream_and_does_not_block_healthy_writes(self) -> None:
        from zendure_proxy_queue import RequestQueue

        slow_started = asyncio.Event()
        slow_release = asyncio.Event()
        publication_started = asyncio.Event()
        publication_release = asyncio.Event()
        healthy_written = asyncio.Event()

        class SlowClient:
            get_calls = 0

            async def get(self):
                self.get_calls += 1
                slow_started.set()
                await slow_release.wait()
                return _device(1, "SN1", output_pack_power=71)

            async def post(self, payload, *, reason="ha_call"):
                return {"ack": "pong"}

        class HealthyClient:
            get_calls = 0

            async def get(self):
                self.get_calls += 1
                return _device(2, "SN2", output_pack_power=200 + self.get_calls)

            async def post(self, payload, *, reason="ha_call"):
                if payload["properties"].get("gridOffMode") == 1:
                    healthy_written.set()
                return {"ack": "pong"}

        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1", "ip2"], ha_get_response_timeout=0.2,
            get_rate_limit_window=0,
        )
        proxy._state = ProxyState(
            device_count=2, startup_ts=now(),
            devices=[DeviceState(ip="ip1", sn="SN1"), DeviceState(ip="ip2", sn="SN2")],
        )
        slow = SlowClient()
        healthy = HealthyClient()
        proxy._clients = [slow, healthy]
        proxy._queue = RequestQueue()
        proxy._metrics = MetricsRegistry(2)
        proxy._proxy_ha_sensor_refresh_in_progress = False
        proxy._proxy_log = lambda *args, **kwargs: None
        proxy._debug_capture_payload = lambda *args, **kwargs: None
        proxy._standby_check = _noop_record_depths

        async def publish(_response):
            publication_started.set()
            await publication_release.wait()

        proxy._publish_report_sensors = publish
        processor = asyncio.create_task(proxy._processor())
        requests = []
        try:
            first = asyncio.create_task(proxy._execute_report_request())
            requests.append(first)
            await asyncio.wait_for(slow_started.wait(), timeout=1)
            refresh = asyncio.create_task(proxy._refresh_proxy_ha_sensors())
            second = asyncio.create_task(proxy._execute_report_request())
            write = asyncio.create_task(proxy._execute_write_request(
                {"properties": {"gridOffMode": 1}}
            ))
            requests.extend((refresh, second, write))
            await asyncio.wait_for(healthy_written.wait(), timeout=1)
            self.assertFalse(slow_release.is_set())
            self.assertEqual((await write)[1], 200)

            for response, status in await asyncio.gather(first, second):
                self.assertEqual(status, 200)
                self.assertEqual(response["properties"]["outputPackPower_2"], 201)
                health = response["proxyHealth"]
                self.assertEqual(health["reason"], "upstream_partial")
                self.assertEqual(health["pendingGetSlots"], [1])
                self.assertEqual(health["deviceReportStateBySlot"], {
                    "1": "unavailable", "2": "fresh",
                })
                self.assertEqual(health["unhealthyCount"], 0)

            await asyncio.wait_for(publication_started.wait(), timeout=1)
            self.assertFalse(refresh.done())
            third, status = await proxy._execute_report_request()
            self.assertEqual(status, 200)
            self.assertEqual(third["properties"]["outputPackPower_2"], 202)
            self.assertEqual(healthy.get_calls, 2)
            self.assertEqual(slow.get_calls, 1)
            self.assertEqual(proxy._metrics.incoming["GET"].timeouts, 0)
            self.assertEqual(proxy._metrics.queue_get_coalesced_requests_total, 1)

            slow_release.set()
            await asyncio.wait_for(proxy._device_report_tasks[0], timeout=1)
            fourth, status = await proxy._execute_report_request()
            self.assertEqual(status, 200)
            self.assertEqual(fourth["proxyHealth"]["reason"], "fresh")
            self.assertEqual(fourth["properties"]["outputPackPower_1"], 71)
            self.assertEqual(fourth["proxyHealth"]["pendingGetSlots"], [])
            self.assertEqual(slow.get_calls, 1)
            publication_release.set()
            await asyncio.wait_for(refresh, timeout=1)
        finally:
            processor.cancel()
            await processor
            for request in requests:
                request.cancel()
            await asyncio.gather(*requests, return_exceptions=True)

    async def test_processor_shutdown_cancels_taken_report_and_hanging_slot(self) -> None:
        from zendure_proxy_queue import RequestQueue

        started = asyncio.Event()
        stopped = asyncio.Event()

        class SlowClient:
            async def get(self):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    stopped.set()

        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1"])
        proxy._state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
        proxy._clients = [SlowClient()]
        proxy._queue = RequestQueue()
        proxy._metrics = MetricsRegistry(1)
        proxy._proxy_log = lambda *args, **kwargs: None
        processor = asyncio.create_task(proxy._processor())
        response = await proxy._queue.enqueue_get()
        await asyncio.wait_for(started.wait(), timeout=1)
        processor.cancel()
        await asyncio.wait_for(processor, timeout=1)
        self.assertTrue(response.cancelled())
        self.assertTrue(stopped.is_set())

    async def test_cold_start_waits_past_partial_budget_for_first_live_sample(self) -> None:
        class SlowHealthyClient:
            async def get(self):
                await asyncio.sleep(0.075)
                return _device(1, "SN1")

        cfg = Config(device_ips=["ip1"], ha_get_response_timeout=0.12)
        state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
        response = await execute_get(
            [SlowHealthyClient()], state, cfg, lambda *args, **kwargs: None,
        )
        self.assertEqual(response["properties"]["sn_1"], "SN1")
        self.assertEqual(response["proxyHealth"]["reason"], "fresh")

    async def test_cache_ages_are_enforced_for_partial_whole_and_rate_limited_reports(self) -> None:
        from zendure_proxy_get_handler import cached_get_response

        clients = [
            _MutableGetClient(_device(1, "SN1", output_pack_power=99)),
            _MutableGetClient(_device(2, "SN2", output_pack_power=200)),
        ]
        cfg = Config(device_ips=["ip1", "ip2"], get_cache_max_age=10)
        state = ProxyState(
            device_count=2, startup_ts=90,
            devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
        )
        logs = lambda *args, **kwargs: None
        with patch("zendure_proxy_get_handler.now", return_value=100):
            await execute_get(clients, state, cfg, logs)
        clients[0].response = None
        with patch("zendure_proxy_get_handler.now", return_value=105):
            second = await execute_get(clients, state, cfg, logs)
        self.assertEqual(second["proxyHealth"]["deviceReportStateBySlot"], {
            "1": "cached", "2": "fresh",
        })
        cached = cached_get_response(state, cfg, reason="rate_limited", current_ts=112)
        self.assertIsNotNone(cached)
        self.assertEqual(cached["proxyHealth"]["deviceReportStateBySlot"], {
            "1": "unavailable", "2": "cached",
        })
        self.assertEqual(cached["proxyHealth"]["lastSuccessfulGetAgeSecondsBySlot"], {
            "1": 12, "2": 7,
        })
        self.assertNotIn(1, cached["packDeviceSlots"])
        self.assertEqual(cached["properties"]["outputPackPower_1"], "unavailable")
        self.assertEqual(cached["properties"]["outputPackPower"], 188)
        self.assertIsNone(cached_get_response(state, cfg, reason="rate_limited", current_ts=116))

    async def test_queue_dedup_preserves_surviving_order_and_skips_expired_writes(self) -> None:
        from zendure_proxy_queue import RequestQueue

        queue = RequestQueue()
        first = await queue.enqueue_post({"properties": {"outputLimit": 100}})
        middle = await queue.enqueue_post({"properties": {"acMode": 2, "outputLimit": 200}})
        last = await queue.enqueue_post({"properties": {"outputLimit": 300}})
        expired = await queue.enqueue_post({"properties": {"outputLimit": 400}})
        expired.cancel()
        posts = await queue.drain_posts()
        self.assertEqual([payload["properties"]["outputLimit"] for payload, _, _ in posts], [200, 300])
        self.assertEqual([(future, skipped) for _, future, skipped in posts], [
            (middle, []), (last, [first]),
        ])

    async def test_processor_adjusts_held_power_after_60_seconds_without_new_write(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(
            device_ips=["ip1", "ip2", "ip3"],
            manual_mode_repeat=False,
            standby_discharging=False,
        )
        proxy._state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(electric_level=soc, configured_discharge_max_watts=cap)
                for soc, cap in [(70, 800), (60, 300), (50, 200)]
            ],
        )
        clock = _FakeClock(base=now(), step=1)

        class OutputClient(_FakeClient):
            def __init__(self, idx, cap):
                super().__init__()
                self.idx = idx
                self.cap = cap
                self.output = 0

            async def post(self, payload, *, reason="ha_call"):
                self.output = payload["properties"].get("outputLimit", self.output)
                return await super().post(payload)

            async def get(self):
                response = _device(
                    self.idx, f"SN{self.idx}", ac_mode=2,
                    output_limit=self.output,
                    output_home_power=min(self.cap, self.output),
                    output_pack_power=self.output,
                    grid_input_power=0,
                )
                response["properties"].update(
                    electricLevel=70 - 10 * self.idx, socLimit=0
                )
                return response

        proxy._clients = [OutputClient(0, 150), OutputClient(1, 800), OutputClient(2, 800)]
        proxy._queue = __import__("zendure_proxy_queue").RequestQueue()
        proxy._metrics = _FakeMetrics()
        proxy._proxy_log = lambda *args, **kwargs: None
        proxy._record_incoming_depths = _noop_record_depths
        proxy._standby_check = _noop_record_depths
        proxy._mark_passive_zero_timestamps = lambda: None
        processed = asyncio.Event()

        async def publish(_response):
            processed.set()

        proxy._publish_report_sensors = publish

        async def write(watts):
            future = await proxy._queue.enqueue_post(
                {"properties": {"acMode": 2, "outputLimit": watts}}
            )
            await asyncio.wait_for(future, timeout=1)

        async def report(tick):
            clock.tick = tick
            future = await proxy._queue.enqueue_get()
            await asyncio.wait_for(future, timeout=1)

        with (
            patch("zendure_proxy.now", clock.now),
            patch("zendure_proxy.POWER_REPORT_POLL_SECONDS", 0.05, create=True),
            patch("zendure_proxy_get_handler.now", clock.now),
            patch("zendure_proxy_post_handler.now", clock.now),
        ):
            processor = asyncio.create_task(proxy._processor())
            try:
                await write(600)
                for tick in (1, 11, 21, 31):
                    await report(tick)
                await write(620)
                for tick in (41, 51, 60):
                    await report(tick)
                self.assertEqual([client.output for client in proxy._clients], [620, 0, 0])

                await write(600)
                processed.clear()
                clock.tick = 61
                # Exercise the idle poll. A manual-mode setpoint needs no new HA request.
                await asyncio.wait_for(processed.wait(), timeout=1)
                for _ in range(50):
                    if [client.output for client in proxy._clients] == [600, 300, 150]:
                        break
                    await asyncio.sleep(0)
                self.assertEqual([client.output for client in proxy._clients], [600, 300, 150])

                proxy._clients[0].cap = 800
                await report(62)
                for _ in range(50):
                    if sum(client.output for client in proxy._clients) <= 600:
                        break
                    await asyncio.sleep(0)
                self.assertGreaterEqual(sum(client.output for client in proxy._clients), 598)
                self.assertLessEqual(sum(client.output for client in proxy._clients), 600)

                await report(119)
                self.assertFalse(proxy._state.fixed_setpoint_active)
                self.assertGreater(sum(client.output > 0 for client in proxy._clients), 1)

                processed.clear()
                clock.tick = 120
                await asyncio.wait_for(processed.wait(), timeout=1)
                for _ in range(50):
                    if [client.output for client in proxy._clients] == [600, 0, 0]:
                        break
                    await asyncio.sleep(0)
                self.assertTrue(proxy._state.fixed_setpoint_active)
                self.assertEqual([client.output for client in proxy._clients], [600, 0, 0])
            finally:
                processor.cancel()
                await processor


class DeviceClientGetTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_http_200_reports_count_as_device_get_errors(self) -> None:
        cases = [
            ([], "HTTP 200 report must be an object, got list"),
            ({}, "HTTP 200 report properties must be an object"),
            (None, "HTTP 200 report must be an object, got NoneType"),
            ({"properties": []}, "HTTP 200 report properties must be an object"),
            ({"properties": {}, "packData": None}, "HTTP 200 report packData must be an array of objects"),
            ({"properties": {}, "packData": [0]}, "HTTP 200 report packData must be an array of objects"),
            ({"properties": {"electricLevel": None}}, "HTTP 200 report properties.electricLevel must be a finite number"),
            ({"properties": {"outputHomePower": "Infinity"}}, "HTTP 200 report properties.outputHomePower must be a finite number"),
            ({"properties": {"minSoc": "NaN"}}, "HTTP 200 report properties.minSoc must be a finite number"),
            ({"properties": {"hyperTmp": []}}, "HTTP 200 report properties.hyperTmp must be a finite number"),
            ({"properties": {"pass": {}}}, "HTTP 200 report properties.pass must be a scalar"),
        ]
        for payload, expected in cases:
            with self.subTest(payload=payload):
                logs = []
                metrics = MetricsRegistry(1)
                client = DeviceClient(
                    "192.168.99.15",
                    lambda msg, level="INFO": logs.append((msg, level)),
                    metrics=metrics,
                    idle_connection_close_seconds=0,
                )
                try:
                    session = client._sessions["GET"]

                    @contextlib.asynccontextmanager
                    async def report(_url):
                        async def read_json(**_kwargs):
                            return payload

                        yield types.SimpleNamespace(status=200, json=read_json)

                    with patch.object(session, "get", report, create=True):
                        self.assertIsNone(await client.get())
                    self.assertEqual(metrics.snapshot()["devices"][0]["GET"]["errors"], 1)
                    self.assertEqual(logs[0][1], "WARNING")
                    self.assertIn(f"GET failed: ValueError {expected}", logs[0][0])
                finally:
                    await client.close()

    async def test_malformed_slot_preserves_its_cache_and_does_not_block_healthy_peer(self) -> None:
        ips = ["192.168.99.15", "192.168.99.16"]
        cfg = Config(device_ips=ips)
        state = ProxyState(device_count=2, devices=[DeviceState(ip=ip) for ip in ips])
        metrics = MetricsRegistry(2)
        reports = [
            {"properties": {"electricLevel": 58}, "sn": "SN1"},
            {"properties": {"electricLevel": 73}, "sn": "SN2"},
        ]
        logger = lambda *args, **kwargs: None
        clients = [
            DeviceClient(ip, logger, metrics=metrics, device_idx=idx,
                         idle_connection_close_seconds=0)
            for idx, ip in enumerate(ips)
        ]

        def report_for(idx):
            @contextlib.asynccontextmanager
            async def report(_url):
                async def read_json(**_kwargs):
                    return reports[idx]

                yield types.SimpleNamespace(status=200, json=read_json)

            return report

        try:
            with contextlib.ExitStack() as stack:
                for idx, client in enumerate(clients):
                    stack.enter_context(patch.object(
                        client._sessions["GET"], "get", report_for(idx), create=True,
                    ))
                first = await execute_get(clients, state, cfg, logger, metrics)
                self.assertEqual(first["proxyHealth"]["reason"], "fresh")
                previous_sample = state.devices[0].last_successful_get_ts
                cached_report = state.devices[0].last_response
                reports[0] = {"properties": {"electricLevel": None}, "sn": "BAD"}
                reports[1] = {
                    "properties": {
                        "electricLevel": "76.5", "minSoc": "150",
                        "rssi": None, "vendorExtension": {"mode": "auto"},
                    },
                    "sn": "SN2",
                }
                report = await execute_get(clients, state, cfg, logger, metrics)
        finally:
            await asyncio.gather(*(client.close() for client in clients))

        self.assertEqual(report["proxyHealth"]["reason"], "upstream_partial")
        self.assertEqual(report["proxyHealth"]["deviceReportStateBySlot"], {
            "1": "cached", "2": "fresh",
        })
        self.assertEqual(report["properties"]["electricLevel_1"], "unavailable")
        self.assertEqual(report["properties"]["electricLevel_2"], 76.5)
        self.assertEqual(report["properties"]["minSoc"], 150)
        self.assertEqual(report["properties"]["vendorExtension"], {"mode": "auto"})
        self.assertNotIn("packData", state.devices[1].last_response)
        self.assertIs(state.devices[0].last_response, cached_report)
        self.assertEqual(state.devices[0].last_successful_get_ts, previous_sample)
        self.assertEqual(state.devices[0].electric_level, 58)
        self.assertEqual(state.devices[0].sn, "SN1")
        self.assertEqual(metrics.snapshot()["devices"][0]["GET"]["errors"], 1)
        self.assertEqual(metrics.snapshot()["devices"][1]["GET"]["errors"], 0)

    async def test_worker_skips_cancelled_request_and_drains_its_queue(self) -> None:
        client = DeviceClient(
            "192.168.99.15", lambda *args, **kwargs: None, idle_connection_close_seconds=0
        )
        started = asyncio.Event()
        release = asyncio.Event()
        calls = 0

        async def execute_get():
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()
            return {"properties": {}}

        try:
            with patch.object(client, "_execute_get", execute_get):
                first = asyncio.create_task(client.get())
                await asyncio.wait_for(started.wait(), timeout=1)
                cancelled = asyncio.create_task(client.get())
                await asyncio.sleep(0)
                self.assertEqual(client._queues["GET"].qsize(), 1)
                cancelled.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cancelled
                release.set()
                self.assertEqual(await asyncio.wait_for(first, timeout=1), {"properties": {}})
                await asyncio.wait_for(client._queues["GET"].join(), timeout=1)
                self.assertEqual(calls, 1)
        finally:
            await client.close()


class DeviceClientPostFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_post_handler_records_ha_repeat_and_proxy_only_requests(self) -> None:
        from zendure_proxy_post_handler import execute_post

        metrics = MetricsRegistry(1)
        configure = Config(device_ips=["ip1"])
        state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
        logger = lambda *args, **kwargs: None
        client = DeviceClient("ip1", logger, metrics=metrics, idle_connection_close_seconds=0)
        try:
            await client.close_post_connection()
            client._sessions["POST"] = _FakeAiohttpSession(data={"success": True, "code": 0})
            call = {"properties": {"minSoc": 100}}
            await execute_post(call, [client], state, configure, logger)
            await execute_post(call, [client], state, configure, logger, is_repeat=True)
            await execute_post(
                {"properties": {"equalMode": 1}}, [client], state, configure, logger,
                record_no_dispatch=metrics.record_incoming_post_unsent,
            )
            device = metrics.devices[0]
            self.assertEqual(device.post_reasons, {"ha_call": 1, "automatic_repeat": 1})
            self.assertEqual(device.post_identical_by_reason, {"automatic_repeat": 1})
            self.assertEqual(metrics.incoming_post_unsent["proxy_only"], 1)
        finally:
            await client.close()

    async def test_post_diagnostics_count_reasons_identical_payloads_and_outcomes(self) -> None:
        metrics = MetricsRegistry(1)
        client = DeviceClient(
            "192.168.99.15", lambda *args, **kwargs: None, metrics=metrics,
            idle_connection_close_seconds=0,
        )
        try:
            await client.close_post_connection()
            client._sessions["POST"] = _FakeAiohttpSession(data={"success": True, "code": 0})
            await client.post({"properties": {"acMode": 1, "inputLimit": 10}})
            await client.post(
                {"properties": {"inputLimit": 10, "acMode": 1}}, reason="automatic_repeat"
            )
            client._sessions["POST"] = _FakeAiohttpSession(status=503)
            await client.post({"properties": {"smartMode": 0}}, reason="standby")
            client._sessions["POST"] = _FakeAiohttpSession(exception=TimeoutError())
            await client.post({"properties": {"smartMode": 1}}, reason="wake")
            with patch.object(client, "_start_request", side_effect=OSError()):
                await client.post({"properties": {"smartMode": 1}}, reason="wake")
                await client.get()
            self.assertEqual(metrics.snapshot()["devices"][0]["active_request"], 0)
        finally:
            await client.close()

        sensor_id = "sensor.zendure_proxy_device_1_post_diagnostics"
        outcome, attrs = metrics.flat_ha_sensors()[sensor_id]
        self.assertEqual(outcome, "before_dispatch_error")
        self.assertEqual(attrs["identical_by_reason_totals"], {"automatic_repeat": 1})
        self.assertEqual(attrs["reason_totals"], {
            "ha_call": 1, "automatic_repeat": 1, "standby": 1, "wake": 1,
        })
        self.assertEqual(attrs["outcome_totals"], {
            "confirmed": 2, "http_error": 1, "timeout": 1, "before_dispatch_error": 1,
        })
        self.assertEqual(attrs["last_result"]["reason"], "wake")
        self.assertFalse(attrs["last_result"]["identical_payload"])
        restored = MetricsRegistry(1)
        restored.restore_device_post_diagnostics(0, attrs)
        self.assertEqual(restored.flat_ha_sensors()[sensor_id], (outcome, attrs))

    async def test_post_classifies_http_200_and_preserves_device_json(self) -> None:
        metrics = MetricsRegistry(1)
        client = DeviceClient(
            "192.168.99.15", lambda *args, **kwargs: None, metrics=metrics,
            idle_connection_close_seconds=0,
        )
        try:
            await client.close_post_connection()
            for data, expected in (
                ({"success": True, "code": 0}, "confirmed"),
                ({"success": False, "code": 7}, "rejected"),
                ({"success": True, "code": 7}, "unrecognized_reply"),
                ({"code": 7}, "unrecognized_reply"),
                ({"ack": "pong"}, "unrecognized_reply"),
            ):
                client._sessions["POST"] = _FakeAiohttpSession(data=data)
                response = await client.post({})
                self.assertEqual(post_response_failed(response), expected == "rejected")
                self.assertEqual(public_post_response(response), data)
                result = metrics.devices[0].last_post_result
                self.assertEqual(result["outcome"], expected)
                self.assertEqual(result["http_status"], 200)

            async def cannot_decode(self, content_type=None):
                raise json.JSONDecodeError("Invalid JSON", "", 0)

            with patch.object(_FakeAiohttpResponse, "json", cannot_decode):
                self.assertTrue(post_response_failed(await client.post({})))
            self.assertEqual(metrics.devices[0].last_post_result["outcome"], "decode_error")
            self.assertEqual(metrics.devices[0].last_post_result["http_status"], 200)
        finally:
            await client.close()

    async def test_device_rejection_leaves_standby_unconfirmed_and_records_failure(self) -> None:
        from zendure_proxy_standby import _delayed_standby, now

        stamp = now()
        cfg = Config(device_ips=["ip1", "ip2"], standby_charging=True, standby_timer=1)
        device = DeviceState(ip="ip1", smart_mode=1, latest_power_cmd_zero_ts=stamp - 2)
        state = ProxyState(
            device_count=2, devices=[device, DeviceState(ip="ip2")],
            devices_active_idx=[1], device_active_count=1,
            latest_power_cmd=600, latest_get_ts=stamp,
        )
        logger = lambda *args, **kwargs: None
        client = DeviceClient("ip1", logger, idle_connection_close_seconds=0)
        try:
            await client.close_post_connection()
            client._sessions["POST"] = _FakeAiohttpSession(data={"success": False, "code": 7})
            await _delayed_standby(0, state, [client], 0, logger, cfg=cfg)
            self.assertEqual(device.smart_mode, 1)
            self.assertFalse(device.standby_device)
            self.assertEqual(state.standby_last_sent_by_sn, {})
            self.assertEqual(device.last_successful_post_ts, 0)
            self.assertGreater(device.last_failed_post_ts, 0)
            self.assertEqual(device.last_post_error, "HTTP 200 device rejected the command")
            self.assertNotIn(0, eligible_device_indices(state, cfg))
        finally:
            await client.close()

    async def test_rejected_smart_mode_writes_keep_device_state_and_public_reply(self) -> None:
        cfg = Config(device_ips=["ip1"])
        logger = lambda *args, **kwargs: None
        rejection = {"success": False, "code": 7, "messageId": 4}
        client = DeviceClient("ip1", logger, idle_connection_close_seconds=0)
        try:
            await client.close_post_connection()
            client._sessions["POST"] = _FakeAiohttpSession(data=rejection)
            device = DeviceState(ip="ip1", smart_mode=1)
            state = ProxyState(device_count=1, devices=[device])
            self.assertEqual(await execute_post(
                {"properties": {"smartMode": 0}}, [client], state, cfg, logger,
            ), [rejection])
            self.assertEqual(device.smart_mode, 1)

            device = DeviceState(ip="ip1", smart_mode=0, standby_device=True)
            state = ProxyState(device_count=1, devices=[device])
            self.assertEqual(await execute_post(
                {"properties": {"acMode": 1, "inputLimit": 600}}, [client], state, cfg, logger,
            ), [rejection])
            payload = client._sessions["POST"].posts[-1][1]
            self.assertEqual(payload["properties"]["smartMode"], 1)
            self.assertEqual(device.smart_mode, 0)
            self.assertTrue(device.standby_device)
        finally:
            await client.close()

    async def test_post_queue_reports_expired_separately_from_deduplication(self) -> None:
        from zendure_proxy_queue import RequestQueue

        queue = RequestQueue()
        expired = await queue.enqueue_post({"properties": {"inputLimit": 1}})
        expired.cancel()
        older = await queue.enqueue_post({"properties": {"inputLimit": 2}})
        newest = await queue.enqueue_post({"properties": {"inputLimit": 3}})
        unprocessed_counts = []
        self.assertEqual(await queue.drain_posts(unprocessed_counts.append), [
            ({"properties": {"inputLimit": 3}}, newest, [older])
        ])
        self.assertEqual(unprocessed_counts, [1])

    async def test_post_records_power_only_after_body_write(self) -> None:
        import zendure_proxy_device_client as client_module

        class FakeJsonPayload:
            def __init__(self, value):
                self.value = value

            async def write(self, writer):
                await writer(self.value)

        state = DeviceState()
        client = DeviceClient("ip1", lambda *args, **kwargs: None,
                              on_power_command_sent=state.record_sent_power_command)
        body_written = False

        @contextlib.asynccontextmanager
        async def post(_url, *, data):
            if not body_written:
                raise ConnectionRefusedError()

            async def write_body(value):
                self.assertEqual(value, {"properties": {"inputLimit": 0}})
                self.assertIsNone(state.last_sent_power_cmd)

            await data.write(write_body)
            self.assertEqual(state.last_sent_power_cmd, 0)
            yield types.SimpleNamespace(status=500)

        try:
            with (
                patch.object(client_module.aiohttp, "payload",
                             types.SimpleNamespace(JsonPayload=FakeJsonPayload), create=True),
                patch.object(client._sessions["POST"], "post", post, create=True),
            ):
                payload = {"properties": {"inputLimit": 0}}
                self.assertTrue(post_response_failed(await client.post(payload)))
                self.assertIsNone(state.last_sent_power_cmd)
                body_written = True
                self.assertTrue(post_response_failed(await client.post(payload)))
                self.assertEqual(state.last_sent_power_cmd, 0)
        finally:
            client_module._power_command_body_type.cache_clear()
            await client.close()

    async def test_post_http_error_codes_return_failure_marker(self) -> None:
        scenarios = [
            ("invalid payload", 400, "POST HTTP 400"),
            ("not found", 404, "POST HTTP 404"),
            ("server error", 500, "POST HTTP 500"),
            ("bad gateway", 502, "POST HTTP 502"),
        ]

        for label, status, expected_error in scenarios:
            with self.subTest(label=label):
                logs: list[tuple[str, str]] = []
                client = DeviceClient(
                    "192.168.99.15",
                    lambda msg, level="INFO": logs.append((msg, level)),
                    idle_connection_close_seconds=0,
                )
                client._sessions["POST"] = _FakeAiohttpSession(status=status)

                response = await client._execute_post({"properties": {"bad": "payload"}})

                self.assertTrue(post_response_failed(response))
                self.assertEqual(post_response_error(response), expected_error)
                self.assertEqual(response["ack"], "pong")
                self.assertEqual(logs[0][1], "WARNING")
                self.assertIn(
                    f"Zendure slot 1 (192.168.99.15) POST failed: HTTP {status}",
                    logs[0][0],
                )
                self.assertIn("duration_ms=", logs[0][0])
                await client.close()

    async def test_post_tcp_errors_return_failure_marker(self) -> None:
        scenarios = [
            (
                "econnreset",
                ConnectionResetError(104, "Connection reset by peer"),
                "[Errno 104] Connection reset by peer",
            ),
            (
                "connection refused",
                OSError(111, "Connection refused"),
                "[Errno 111] Connection refused",
            ),
            (
                "network unreachable",
                OSError(101, "Network is unreachable"),
                "[Errno 101] Network is unreachable",
            ),
            (
                "timeout",
                TimeoutError(),
                "POST returned no response",
            ),
        ]

        for label, exc, expected_error in scenarios:
            with self.subTest(label=label):
                logs: list[tuple[str, str]] = []
                client = DeviceClient(
                    "192.168.99.15",
                    lambda msg, level="INFO": logs.append((msg, level)),
                    idle_connection_close_seconds=0,
                )
                client._sessions["POST"] = _FakeAiohttpSession(exception=exc)

                response = await client._execute_post({"properties": {"inputLimit": 800}})

                self.assertTrue(post_response_failed(response))
                self.assertEqual(post_response_error(response), expected_error)
                self.assertEqual(response["ack"], "pong")
                self.assertEqual(logs[0][1], "WARNING")
                self.assertIn(f"POST failed: {type(exc).__name__}", logs[0][0])
                await client.close()

    async def test_device_timeout_logs_summary_and_recovery(self) -> None:
        logs = []
        metrics = MetricsRegistry(2)
        client = DeviceClient(
            "192.168.99.11",
            lambda msg, level="INFO": logs.append((msg, level)),
            metrics=metrics,
            device_idx=1,
            idle_connection_close_seconds=0,
        )
        try:
            await client.close_post_connection()
            client._sessions["POST"] = _FakeAiohttpSession(exception=TimeoutError())
            with patch("zendure_proxy_device_client.time.monotonic") as clock:
                for tick in (10, 20, 310, 311):
                    clock.return_value = tick
                    await client._execute_post({})
                self.assertEqual([level for _, level in logs], ["WARNING", "WARNING"])
                self.assertIn("slot 2 (192.168.99.11) POST failed: TimeoutError", logs[0][0])
                self.assertIn("failures_since_last_log=2 failures_in_streak=3", logs[1][0])
                client._sessions["POST"] = _FakeAiohttpSession(status=200)
                await client._execute_post({})
                self.assertEqual(logs[2][1], "INFO")
                self.assertIn("POST recovered", logs[2][0])
                self.assertIn("failures_since_last_log=1 failures_in_streak=4", logs[2][0])
            self.assertEqual(metrics.snapshot()["devices"][1]["POST"]["timeouts"], 4)
        finally:
            await client.close()


class ProxySensorCompatibilityTests(unittest.TestCase):
    def test_rssi_is_per_device_and_invalid_or_excluded_readings_are_unavailable(self):
        response = _combined_three_device_response()
        for n in range(1, 4):
            self.assertEqual(response["properties"][f"rssi_{n}"], -40)
        response["properties"].update(rssi_1=-82, rssi_2=-61, rssi_3=-70)
        sensors = build_proxy_ha_sensors(response)
        self.assertEqual([sensors[f"sensor.zendure_{n}_wifi_rssi"][0] for n in range(1, 4)], [-82, -61, -70])
        self.assertEqual(sensors["sensor.zendure_1_wifi_rssi"][1]["unit_of_measurement"], "dBm")
        for invalid in [None, 0, "unknown", -121, float("nan")]:
            response["properties"]["rssi_1"] = invalid
            self.assertEqual(build_proxy_ha_sensors(response)["sensor.zendure_1_wifi_rssi"][0], "unavailable")
        response["properties"]["rssi_1"] = -82
        response["proxyHealth"]["excludedDevices"] = [{"slot": 1}]
        self.assertEqual(build_proxy_ha_sensors(response)["sensor.zendure_1_wifi_rssi"][0], "unavailable")

    def test_get_cache_config_defaults_and_overrides_are_loaded(self) -> None:
        default_cfg = Config(device_ips=[])
        self.assertEqual(default_cfg.zendure_request_timeout, 60.0)
        self.assertTrue(default_cfg.separate_get_post_connections)
        self.assertEqual(default_cfg.idle_connection_close_seconds, 600.0)
        self.assertEqual(default_cfg.ha_get_response_timeout, 8.0)
        self.assertEqual(default_cfg.get_cache_max_age, 300.0)
        self.assertEqual(default_cfg.get_rate_limit_window, 1.0)
        self.assertEqual(default_cfg.get_recovery_window, 30.0)
        self.assertEqual(default_cfg.degraded_power_hold_seconds, 1800.0)
        self.assertEqual(default_cfg.soc_boundary_min_device_power_watts, 100)
        self.assertEqual(default_cfg.soc_boundary_low_power_change_diff, 1)
        self.assertEqual(default_cfg.anti_pingpong_reserve_power_watts, 40)
        self.assertEqual(default_cfg.relay_saver_min_power_watts, 40)

    def test_proxy_sensor_builder_ignores_non_string_battery_order(self) -> None:
        class TaskLike:
            pass

        sensors = build_proxy_ha_sensors(
            {"properties": {}, "packData": []},
            battery_order_raw=TaskLike(),
        )

        self.assertIn("sensor.zendure_proxy_versie", sensors)

    def test_proxy_sensor_builder_keeps_node_red_rest_compatibility(self) -> None:
        response = _combined_three_device_response()
        sensors = build_proxy_ha_sensors(response)

        self.assertEqual(response["properties"]["socLimit_2"], 2)
        self.assertEqual(response["properties"]["acMode_2"], 1)
        self.assertEqual(response["properties"]["inputLimit_2"], 100)
        self.assertEqual(response["properties"]["outputLimit_2"], 0)
        self.assertEqual(response["sn_2"], "SN2")
        self.assertEqual(response["properties"]["dualModeDamper"], 1)
        self.assertEqual(response["properties"]["activeDevice"], 7)
        self.assertEqual(
            sensors["sensor.zendure_2_soc_limiet_status"][0],
            "Ontlaadlimiet bereikt",
        )
        self.assertEqual(sensors["sensor.zendure_2_serienummer"][0], "SN2")
        self.assertEqual(sensors["sensor.zendure_2_modus"][0], "Opladen")
        self.assertEqual(sensors["sensor.zendure_2_relais_stand"][0], "Oplaadstand")
        self.assertEqual(sensors["sensor.dual_mode_demper_status"][0], "Aan")
        self.assertIn("sensor.anti_pingpong_status", sensors)
        self.assertEqual(sensors["sensor.proxy_zendure_pool_healthy"][0], "Healthy")

    def test_proxy_sensor_builder_publishes_per_device_modes(self) -> None:
        results = [
            _device(1, "SN1", ac_mode=1, input_limit=500, grid_input_power=500),
            _device(2, "SN2", ac_mode=None, input_limit=0, grid_input_power=0),
            _device(
                3,
                "SN3",
                ac_mode=2,
                input_limit=0,
                output_limit=700,
                grid_input_power=0,
                output_home_power=700,
            ),
        ]
        state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(ip="ip1", sn="SN1"),
                DeviceState(ip="ip2", sn="SN2"),
                DeviceState(ip="ip3", sn="SN3"),
            ],
        )
        for idx, dev in enumerate(state.devices):
            props = results[idx]["properties"]
            dev.electric_level = props["electricLevel"]
            dev.smart_mode = props["smartMode"]
            dev.soc_limit = props["socLimit"]

        response = build_combined_response(
            results,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"]),
        )
        sensors = build_proxy_ha_sensors(response)

        self.assertEqual(sensors["sensor.zendure_1_modus"][0], "Opladen")
        self.assertEqual(sensors["sensor.zendure_1_relais_stand"][0], "Oplaadstand")
        self.assertEqual(sensors["sensor.zendure_2_modus"][0], "Geen vermogen")
        self.assertEqual(sensors["sensor.zendure_2_relais_stand"][0], "Standby")
        self.assertEqual(sensors["sensor.zendure_3_modus"][0], "Ontladen")
        self.assertEqual(sensors["sensor.zendure_3_relais_stand"][0], "Ontlaadstand")

    def test_proxy_sensor_builder_distinguishes_zero_power_from_deep_standby(
        self,
    ) -> None:
        response = _combined_three_device_response()
        response["properties"]["gridInputPower_2"] = 0
        response["properties"]["outputHomePower_2"] = 0
        response["properties"]["smartMode_2"] = 0

        sensors = build_proxy_ha_sensors(response)

        self.assertEqual(sensors["sensor.zendure_2_modus"][0], "Geen vermogen")
        self.assertEqual(
            sensors["sensor.zendure_2_opslagmodus"][0],
            "Opslaan in Flash",
        )
        self.assertEqual(sensors["sensor.zendure_2_deep_standby"][0], "Aan")

    def test_proxy_sensor_builder_marks_unknown_smart_mode_as_unknown(self) -> None:
        sensors = build_proxy_ha_sensors(
            {
                "properties": {
                    "gridInputPower_1": 0,
                    "outputHomePower_1": 0,
                },
                "packData": [],
                "proxyHealth": {"configuredCount": 1},
            }
        )

        self.assertEqual(sensors["sensor.zendure_1_modus"][0], "Geen vermogen")
        self.assertEqual(sensors["sensor.zendure_1_opslagmodus"][0], "Onbekend")
        self.assertEqual(sensors["sensor.zendure_1_deep_standby"][0], "Onbekend")

    def test_combined_response_recovers_power_command_after_restart(self) -> None:
        results = [
            _device(1, "SN1", input_limit=799, grid_input_power=799),
            _device(2, "SN2", input_limit=800, grid_input_power=800),
            _device(3, "SN3", input_limit=800, grid_input_power=800),
        ]
        state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(ip="ip1", sn="SN1"),
                DeviceState(ip="ip2", sn="SN2"),
                DeviceState(ip="ip3", sn="SN3"),
            ],
        )
        for idx, dev in enumerate(state.devices):
            dev.electric_level = results[idx]["properties"]["electricLevel"]
            dev.smart_mode = results[idx]["properties"]["smartMode"]
            dev.soc_limit = results[idx]["properties"]["socLimit"]

        response = build_combined_response(
            results,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"]),
        )
        sensors = build_proxy_ha_sensors(response)

        self.assertEqual(response["properties"]["latestPowerCmd"], 2399)
        self.assertEqual(response["properties"]["latestPowerCmd_1"], 799)
        self.assertEqual(response["properties"]["latestPowerCmd_2"], 800)
        self.assertEqual(response["properties"]["latestPowerCmd_3"], 800)
        self.assertEqual(response["properties"]["activeDevice"], 7)
        self.assertEqual(sensors["sensor.vermogensopdracht"][0], 2399)
        self.assertEqual(sensors["sensor.vermogensopdracht_zendure_2"][0], 800)
        self.assertEqual(sensors["sensor.zendure_actief_device"][0], "Alle")

    def test_post_uses_previous_charge_mode_for_input_limit_without_ac_mode(self) -> None:
        state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(ip="ip1", sn="SN1", electric_level=81),
                DeviceState(ip="ip2", sn="SN2", electric_level=89),
                DeviceState(ip="ip3", sn="SN3", electric_level=81),
            ],
            max_power_in=800,
            ac_mode=1,
        )
        clients = [_FakeClient() for _idx in range(3)]

        asyncio.run(
            execute_post(
                {"properties": {"inputLimit": 2400}},
                clients,
                state,
                Config(device_ips=["ip1", "ip2", "ip3"]),
                lambda *args, **kwargs: None,
            )
        )

        self.assertEqual(state.ac_mode, 1)
        self.assertEqual(state.latest_power_cmd, 2400)
        self.assertEqual([dev.latest_power_cmd for dev in state.devices], [800, 799, 800])
        self.assertEqual(["acMode" in client.posts[0]["properties"] for client in clients], [False, False, False])
        self.assertEqual(
            [client.posts[0]["properties"]["inputLimit"] for client in clients],
            [800, 799, 800],
        )

    def test_zero_power_post_does_not_send_unknown_ac_mode_zero(self) -> None:
        state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(ip="ip1", sn="SN1", electric_level=80),
                DeviceState(ip="ip2", sn="SN2", electric_level=80),
            ],
            max_power_in=800,
            max_power_out=800,
            ac_mode=0,
        )
        clients = [_FakeClient() for _idx in range(2)]

        asyncio.run(
            execute_post(
                {"properties": {"inputLimit": 0, "outputLimit": 0}},
                clients,
                state,
                Config(device_ips=["ip1", "ip2"]),
                lambda *args, **kwargs: None,
            )
        )

        self.assertEqual(
            [client.posts[0]["properties"] for client in clients],
            [
                {"inputLimit": 0, "outputLimit": 0},
                {"inputLimit": 0, "outputLimit": 0},
            ],
        )

    def test_failed_power_post_marks_device_degraded_and_skips_next_post(self) -> None:
        state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(ip="ip1", sn="SN1", electric_level=80, smart_mode=1),
                DeviceState(ip="ip2", sn="SN2", electric_level=80, smart_mode=1),
            ],
            max_power_in=800,
            ac_mode=1,
        )
        clients = [
            _FakeClient(post_response=post_failure_response(
                "POST connection reset by peer"
            )),
            _FakeClient(),
        ]
        cfg = Config(
            device_ips=["ip1", "ip2"],
            standby_charging=False,
            standby_discharging=False,
        )

        response = asyncio.run(
            execute_post(
                {"properties": {"inputLimit": 1600}},
                clients,
                state,
                cfg,
                lambda *args, **kwargs: None,
            )
        )

        summary = health_summary(state, cfg)
        self.assertEqual(summary["degradedCount"], 1)
        self.assertEqual(summary["degradedDevices"][0]["slot"], 1)
        self.assertEqual(
            summary["degradedDevices"][0]["lastPostError"],
            "POST connection reset by peer",
        )
        self.assertEqual(len(clients[0].posts), 1)
        self.assertEqual(len(clients[1].posts), 1)
        self.assertNotIn("_zendureProxyPostFailed", response[0])
        self.assertNotIn("_zendureProxyPostError", response[0])

        asyncio.run(
            execute_post(
                {"properties": {"inputLimit": 800}},
                clients,
                state,
                cfg,
                lambda *args, **kwargs: None,
            )
        )

        self.assertEqual(len(clients[0].posts), 1)
        self.assertEqual(len(clients[1].posts), 2)

    def test_failed_post_scenarios_mark_device_degraded_and_skip_next_post(self) -> None:
        scenarios = [
            ("invalid payload", "POST HTTP 400"),
            ("http server error", "POST HTTP 500"),
            ("econnreset", "[Errno 104] Connection reset by peer"),
            ("connection refused", "[Errno 111] Connection refused"),
            ("network unreachable", "[Errno 101] Network is unreachable"),
            ("timeout without message", "POST returned no response"),
        ]

        for label, expected_error in scenarios:
            with self.subTest(label=label):
                state = ProxyState(
                    device_count=2,
                    devices=[
                        DeviceState(
                            ip="ip1", sn="SN1", electric_level=80, smart_mode=1
                        ),
                        DeviceState(
                            ip="ip2", sn="SN2", electric_level=80, smart_mode=1
                        ),
                    ],
                    max_power_in=800,
                    ac_mode=1,
                )
                clients = [
                    _FakeClient(post_response=post_failure_response(expected_error)),
                    _FakeClient(),
                ]
                cfg = Config(
                    device_ips=["ip1", "ip2"],
                    standby_charging=False,
                    standby_discharging=False,
                )

                response = asyncio.run(
                    execute_post(
                        {"properties": {"inputLimit": 1600}},
                        clients,
                        state,
                        cfg,
                        lambda *args, **kwargs: None,
                    )
                )

                summary = health_summary(state, cfg)
                self.assertEqual(summary["degradedCount"], 1)
                self.assertEqual(summary["degradedDevices"][0]["slot"], 1)
                self.assertEqual(
                    summary["degradedDevices"][0]["lastPostError"],
                    expected_error,
                )
                self.assertNotIn("_zendureProxyPostFailed", response[0])
                self.assertNotIn("_zendureProxyPostError", response[0])

                asyncio.run(
                    execute_post(
                        {"properties": {"inputLimit": 800}},
                        clients,
                        state,
                        cfg,
                        lambda *args, **kwargs: None,
                    )
                )

                self.assertEqual(len(clients[0].posts), 1)
                self.assertEqual(len(clients[1].posts), 2)

    def test_mqtt_discovery_keeps_unique_id_and_default_entity_id(self) -> None:
        config = mqtt_sensor_config(
            "sensor.zendure_2_serienummer",
            {"friendly_name": "Zendure 2 Serienummer"},
            "homeassistant",
            "zendure_proxy",
        )

        self.assertEqual(config["unique_id"], "zendure_proxy_zendure_2_serienummer")
        self.assertEqual(
            config["default_entity_id"],
            "sensor.zendure_2_serienummer",
        )

    def test_metrics_restore_keeps_incremental_counters_after_restart(self) -> None:
        metrics = MetricsRegistry(1)

        restored = metrics.restore_counters_from_sensors(
            {
                "sensor.zendure_proxy_incoming_get_total": "5",
                "sensor.zendure_proxy_incoming_get_rate_limited_cache_total": "6",
                "sensor.zendure_proxy_queue_get_coalesced_total": "7",
                "sensor.zendure_proxy_device_1_get_total": "11",
                "sensor.zendure_proxy_device_1_get_last_known_fallback_total": "12",
                "sensor.zendure_proxy_device_1_relay_switches_total": "13",
            }
        )

        self.assertEqual(restored, 6)
        self.assertEqual(metrics.incoming["GET"].total, 5)
        self.assertEqual(metrics.incoming_get_rate_limited_cache_total, 6)
        self.assertEqual(metrics.queue_get_coalesced_requests_total, 7)
        self.assertEqual(metrics.devices[0].get.total, 11)
        self.assertEqual(metrics.devices[0].get_last_known_fallback_total, 12)
        self.assertEqual(metrics.devices[0].relay_switches_total, 13)

    def test_get_outcomes_publish_and_restore_separate_totals(self) -> None:
        metrics = MetricsRegistry(1)
        prefix = "sensor.zendure_proxy_incoming_get_"
        totals = {"partial_fresh": 9, "timeout_cache": 3, "no_usable_response": 2}
        restored = metrics.restore_counters_from_sensors(
            {f"{prefix}{outcome}_total": str(total) for outcome, total in totals.items()}
        )
        self.assertEqual(restored, 3)
        for outcome in totals:
            metrics.record_incoming_get_outcome(outcome)
        sensors = metrics.flat_ha_sensors()
        for outcome, total in totals.items():
            state, attrs = sensors[f"{prefix}{outcome}_total"]
            self.assertEqual(state, total + 1)
            self.assertEqual(attrs["state_class"], "total_increasing")
        self.assertEqual(sensors[f"{prefix}rate_limited_cache_total"][0], 0)

    def test_metrics_restore_preserves_large_integer_counters(self) -> None:
        metrics = MetricsRegistry(1)
        huge_counter = 1234567890123456789012345678901234567890

        restored = metrics.restore_counters_from_sensors(
            {
                "sensor.zendure_proxy_incoming_get_total": str(huge_counter),
                "sensor.zendure_proxy_queue_get_coalesced_total": f"{huge_counter}.0",
            }
        )

        self.assertEqual(restored, 2)
        self.assertEqual(metrics.incoming["GET"].total, huge_counter)
        self.assertEqual(metrics.queue_get_coalesced_requests_total, huge_counter)

    def test_metrics_relay_switch_counter_uses_measured_edges(self) -> None:
        metrics = MetricsRegistry(1)

        metrics.record_device_relay_measurement(0, False)
        metrics.record_device_relay_measurement(0, False)
        metrics.record_device_relay_measurement(0, True)
        metrics.record_device_relay_measurement(0, True)
        metrics.record_device_relay_measurement(0, False)
        metrics.record_device_relay_measurement(0, False)

        self.assertEqual(metrics.devices[0].relay_switches_total, 2)

    def test_metrics_exposes_cache_and_fallback_counters(self) -> None:
        metrics = MetricsRegistry(2)

        metrics.record_incoming_get_rate_limited_cache()
        metrics.record_device_get_last_known_fallback(1)
        metrics.record_queue_batch(
            get_count=3,
            post_group_count=2,
            coalesced_gets=2,
            deduplicated_posts=1,
            deduplicated_groups=1,
        )

        snap = metrics.snapshot()

        self.assertEqual(
            snap["queue"]["incoming_get_rate_limited_cache_total"],
            1,
        )
        self.assertEqual(
            snap["devices"][1]["get_last_known_fallback_total"],
            1,
        )
        self.assertEqual(
            snap["queue"]["incoming_get_rate_limited_cache_activity"]["delta"],
            1,
        )
        self.assertGreater(
            snap["queue"]["incoming_get_rate_limited_cache_activity"]["last_hit_ts"],
            0,
        )
        self.assertEqual(snap["queue"]["get_coalesced_requests_activity"]["delta"], 2)
        self.assertEqual(
            snap["queue"]["post_deduplicated_requests_activity"]["delta"],
            1,
        )
        self.assertEqual(
            snap["devices"][1]["get_last_known_fallback_activity"]["delta"],
            1,
        )
        self.assertGreater(
            snap["devices"][1]["get_last_known_fallback_activity"]["last_hit_ts"],
            0,
        )

        sensors = metrics.flat_ha_sensors()
        self.assertEqual(
            sensors["sensor.zendure_proxy_incoming_get_rate_limited_cache_total"][0],
            1,
        )
        self.assertEqual(
            sensors["sensor.zendure_proxy_device_2_get_last_known_fallback_total"][0],
            1,
        )

        prometheus = "\n".join(metrics.prometheus_lines())
        self.assertIn("zendure_proxy_incoming_get_rate_limited_cache_total 1", prometheus)
        self.assertIn(
            'zendure_proxy_device_get_last_known_fallback_total{device="2"} 1',
            prometheus,
        )

    def test_metrics_snapshot_exposes_five_minute_rates_and_samples(self) -> None:
        metrics = MetricsRegistry(1)

        for _ in range(2500):
            metrics.start_incoming("GET")
            metrics.finish_incoming("GET", 25.0, 200)

        snap = metrics.snapshot()

        self.assertEqual(snap["window_s"], 300)
        self.assertEqual(snap["incoming"]["GET"]["latency"]["count"], 2500)
        self.assertAlmostEqual(
            snap["incoming"]["GET"]["window"]["rate_per_s"],
            2500 / 300,
        )

        sensors = metrics.flat_ha_sensors()
        self.assertIn(
            "sensor.zendure_proxy_incoming_get_requests_per_second_5m",
            sensors,
        )
        self.assertIn(
            "sensor.zendure_proxy_incoming_get_latency_samples_5m",
            sensors,
        )

    def test_device_active_count_includes_overlapping_reads_and_writes(self) -> None:
        for first, last in (("GET", "POST"), ("POST", "GET")):
            with self.subTest(first=first):
                metrics = MetricsRegistry(1)
                metrics.start_outgoing(0, first)
                metrics.start_outgoing(0, last)
                self.assertEqual(metrics.snapshot()["devices"][0]["active_request"], 2)
                metrics.finish_outgoing(0, first, 20, success=False, timeout=True)
                self.assertEqual(metrics.snapshot()["devices"][0]["active_request"], 1)
                metrics.finish_outgoing(0, last, 45, success=True)
                self.assertEqual(metrics.snapshot()["devices"][0]["active_request"], 0)

    def test_metrics_dashboard_labels_five_minute_values(self) -> None:
        metrics = MetricsRegistry(1)
        metrics.start_incoming("GET")
        metrics.finish_incoming("GET", 25.0, 504, timeout=True)
        metrics.start_outgoing(0, "GET")
        metrics.finish_outgoing(0, "GET", 40.0, True)

        html = render_metrics_dashboard(
            "Zendure proxy metrics",
            metrics.snapshot(),
            10,
        )

        self.assertIn("Window metrics: last 5 min", html)
        self.assertIn("Req/s 5m", html)
        self.assertIn("Samples 5m", html)
        self.assertIn("Avg 5m ms", html)
        self.assertIn("P95 5m ms", html)
        self.assertIn("Timeouts", html)
        self.assertIn("Last success", html)
        self.assertIn("Last error", html)
        self.assertIn('class="help"', html)
        self.assertIn("POST older requests skipped", html)
        self.assertIn("two skipped old requests and one sent newest request", html)
        self.assertIn("POST key groups deduplicated", html)
        self.assertIn("count as one deduplicated key group", html)
        self.assertIn("GET responses served from rate-limit cache", html)
        self.assertIn("Zendure 1 GET last-known fallbacks", html)
        self.assertIn("+5m", html)
        self.assertIn("Last hit", html)
        self.assertIn("Queue-depth rows are gauges", html)
        self.assertNotIn('http-equiv="refresh"', html)
        self.assertIn('help.addEventListener("mouseenter", pauseRefresh)', html)
        self.assertIn('help.addEventListener("mouseleave", scheduleRefresh)', html)
        self.assertIn("Auto-refresh paused while this help is open.", html)

    def test_execute_get_records_relay_switches_from_fresh_measurements(self) -> None:
        cfg = Config(device_ips=["ip1", "ip2"])
        state = ProxyState(
            device_count=2,
            devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
            startup_ts=100.0,
        )
        metrics = MetricsRegistry(2)
        clients = [
            _MutableGetClient(
                _device(1, "SN1", output_pack_power=0, pack_input_power=0)
            ),
            _MutableGetClient(
                _device(2, "SN2", output_pack_power=0, pack_input_power=20)
            ),
        ]

        asyncio.run(
            execute_get(clients, state, cfg, lambda *args, **kwargs: None, metrics)
        )
        clients[0].response = _device(
            1, "SN1", output_pack_power=0, pack_input_power=15
        )
        clients[1].response = None
        asyncio.run(
            execute_get(clients, state, cfg, lambda *args, **kwargs: None, metrics)
        )
        clients[0].response = _device(
            1, "SN1", output_pack_power=0, pack_input_power=0
        )
        clients[1].response = _device(
            2, "SN2", output_pack_power=0, pack_input_power=20
        )
        asyncio.run(
            execute_get(clients, state, cfg, lambda *args, **kwargs: None, metrics)
        )

        self.assertEqual(metrics.devices[0].relay_switches_total, 2)
        self.assertEqual(metrics.devices[1].relay_switches_total, 0)

    def test_execute_get_records_last_known_fallback_per_device(self) -> None:
        cfg = Config(device_ips=["ip1", "ip2"])
        state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(
                    ip="ip1",
                    sn="SN1",
                    last_response=_device(1, "SN1", output_pack_power=0),
                    last_successful_get_ts=now(),
                ),
                DeviceState(ip="ip2", sn="SN2"),
            ],
            startup_ts=100.0,
            last_get_response={"proxyVersion": "test", "packData": []},
        )
        metrics = MetricsRegistry(2)
        clients = [_MutableGetClient(None), _MutableGetClient(_device(2, "SN2"))]

        response = asyncio.run(
            execute_get(clients, state, cfg, lambda *args, **kwargs: None, metrics)
        )

        self.assertEqual(response["proxyHealth"]["reason"], "upstream_partial")
        self.assertEqual(metrics.devices[0].get_last_known_fallback_total, 1)
        self.assertEqual(metrics.devices[1].get_last_known_fallback_total, 0)

    def test_diagnostics_reset_clears_node_red_counters(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._state = ProxyState(
            device_count=2,
            devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
            counter_get_received=3,
            counter_get_replies=2,
            counter_get_timeouts=1,
            counter_config_drop=4,
            counter_serial_missing_drop=5,
            counter_post_received=6,
            counter_post_replies=7,
            counter_missing=[8, 9, 10],
        )

        proxy._reset_node_red_counters()

        self.assertEqual(proxy._state.counter_get_received, 0)
        self.assertEqual(proxy._state.counter_get_replies, 0)
        self.assertEqual(proxy._state.counter_get_timeouts, 0)
        self.assertEqual(proxy._state.counter_config_drop, 0)
        self.assertEqual(proxy._state.counter_serial_missing_drop, 0)
        self.assertEqual(proxy._state.counter_post_received, 0)
        self.assertEqual(proxy._state.counter_post_replies, 0)
        self.assertEqual(proxy._state.counter_missing, [0, 0])

    def test_diagnostics_warnings_show_mismatched_limits_and_stale_get(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(
                    ip="ip1",
                    charge_max_limit=800,
                    inverse_max_power=700,
                    last_response={"properties": {"minSoc": 100, "socSet": 900}},
                ),
                DeviceState(
                    ip="ip2",
                    charge_max_limit=900,
                    inverse_max_power=800,
                    last_response={"properties": {"minSoc": 120, "socSet": 1000}},
                ),
            ],
            latest_get_ts=0,
        )

        warnings = proxy._diagnostics_warnings()

        self.assertIn("chargeMaxLimit differs between devices: [800, 900]", warnings)
        self.assertIn("inverseMaxPower differs between devices: [700, 800]", warnings)
        self.assertIn("minSoc differs between devices: [100, 120]", warnings)
        self.assertIn("socSet differs between devices: [900, 1000]", warnings)
        self.assertIn("No recent GET within 10 seconds", warnings)

    def test_debug_payload_capture_writes_to_existing_file_logger(self) -> None:
        class FakeFileLogger:
            def __init__(self):
                self.lines = []

            def log(self, message: str, level: str) -> None:
                self.lines.append((message, level))

        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = types.SimpleNamespace(debug_payload_capture_enabled=True)
        proxy._file_logger = FakeFileLogger()
        proxy.log = lambda *args, **kwargs: None

        proxy._debug_capture_payload("GET", "To Home Assistant", {"ok": True})

        self.assertEqual(proxy._file_logger.lines[0][1], "DEBUG")
        self.assertIn('"debug_message_type": "GET"', proxy._file_logger.lines[0][0])
        self.assertIn('"debug_direction": "To Home Assistant"', proxy._file_logger.lines[0][0])

    def test_passive_devices_get_zero_timestamp_after_get_success(self) -> None:
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(ip="ip1", latest_power_cmd=500),
                DeviceState(ip="ip2", latest_power_cmd=0),
            ],
            devices_active_idx=[0],
        )

        proxy._mark_passive_zero_timestamps()

        self.assertEqual(proxy._state.devices[0].latest_power_cmd_zero_ts, 0.0)
        self.assertGreater(proxy._state.devices[1].latest_power_cmd_zero_ts, 0)

    def test_health_recovery_window_controls_eligible_devices(self) -> None:
        cfg = Config(device_ips=["ip1", "ip2"], get_cache_max_age=300.0)
        state = ProxyState(
            device_count=2,
            devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
            startup_ts=100.0,
        )

        self.assertEqual(eligible_device_indices(state, cfg, current_ts=120.0), [0, 1])
        self.assertEqual(eligible_device_indices(state, cfg, current_ts=401.0), [0, 1])

        record_get_results(
            state,
            cfg,
            [_device(1, "SN1"), None],
            current_ts=402.0,
        )
        self.assertEqual(eligible_device_indices(state, cfg, current_ts=422.0), [0])
        self.assertEqual(eligible_device_indices(state, cfg, current_ts=432.0), [0])

        record_get_results(state, cfg, [_device(1, "SN1"), None], current_ts=433.0)
        self.assertEqual(state.devices[1].recovery_started_ts, 0.0)

    def test_degraded_device_becomes_dead_after_power_hold_window(self) -> None:
        cfg = Config(
            device_ips=["ip1"],
            degraded_power_hold_seconds=1800.0,
        )
        state = ProxyState(
            device_count=1,
            devices=[
                DeviceState(
                    ip="ip1",
                    sn="SN1",
                    last_response=_device(1, "SN1", input_limit=500),
                    last_successful_get_ts=100.0,
                    excluded_since_ts=200.0,
                )
            ],
            startup_ts=1.0,
        )

        self.assertEqual(degraded_power_by_index(state, cfg, current_ts=500.0), {0: 500})
        summary = health_summary(state, cfg, current_ts=2001.0)

        self.assertEqual(degraded_power_by_index(state, cfg, current_ts=2001.0), {})
        self.assertEqual(summary["deadCount"], 1)
        self.assertEqual(summary["deadDevices"][0]["serialNumber"], "SN1")

    def test_proxy_health_sensors_report_degraded_pool_and_unavailable_slot(self) -> None:
        response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "sn_2": "SN2",
                "ipAddress_1": "ip1",
                "ipAddress_2": "ip2",
                "electricLevel_2": "unavailable",
                "latestPowerCmd_2": "unavailable",
            },
            "proxyHealth": {
                "configuredCount": 2,
                "healthyCount": 1,
                "unhealthyCount": 1,
                "excludedCount": 1,
                "recoveringCount": 0,
                "unhealthyDevices": [
                    {
                        "slot": 2,
                        "serialNumber": "SN2",
                        "ipAddress": "ip2",
                        "lastSuccessfulGetAgeSeconds": 301.0,
                        "lastGetError": "GET returned no response",
                        "recoverySecondsRemaining": 0.0,
                    }
                ],
                "excludedDevices": [
                    {
                        "slot": 2,
                        "serialNumber": "SN2",
                        "ipAddress": "ip2",
                        "lastSuccessfulGetAgeSeconds": 301.0,
                        "lastGetError": "GET returned no response",
                        "recoverySecondsRemaining": 0.0,
                    }
                ],
                "recoveringDevices": [],
            },
        }

        sensors = build_proxy_ha_sensors(response)

        self.assertEqual(sensors["sensor.zendure_2_health"][0], "Degraded")
        self.assertEqual(sensors["sensor.zendure_2_laadpercentage"][0], "unavailable")
        self.assertEqual(sensors["sensor.zendure_2_serienummer"][0], "SN2")
        self.assertEqual(sensors["sensor.proxy_zendure_pool_healthy"][0], "Degraded")

    def test_post_skips_excluded_device_until_recovery_window_finishes(self) -> None:
        cfg = Config(
            device_ips=["ip1", "ip2", "ip3"],
            get_cache_max_age=300.0,
            get_recovery_window=30.0,
            degraded_power_hold_seconds=999999999.0,
        )
        state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(ip="ip1", sn="SN1", electric_level=50),
                DeviceState(
                    ip="ip2",
                    sn="SN2",
                    electric_level=50,
                    last_response=_device(2, "SN2", input_limit=500),
                    last_successful_get_ts=50.0,
                    excluded_since_ts=100.0,
                    recovery_started_ts=0.0,
                ),
                DeviceState(ip="ip3", sn="SN3", electric_level=50),
            ],
            max_power_in=800,
            ac_mode=1,
            startup_ts=1.0,
        )
        clients = [_FakeClient() for _idx in range(3)]

        asyncio.run(
            execute_post(
                {"properties": {"acMode": 1, "inputLimit": 1600}},
                clients,
                state,
                cfg,
                lambda *args, **kwargs: None,
            )
        )

        self.assertGreaterEqual(len(clients[0].posts), 1)
        self.assertEqual(len(clients[1].posts), 0)
        self.assertGreaterEqual(len(clients[2].posts), 1)
        client_1_power_posts = [
            post for post in clients[0].posts
            if "inputLimit" in post["properties"]
        ]
        client_3_power_posts = [
            post for post in clients[2].posts
            if "inputLimit" in post["properties"]
        ]
        self.assertEqual(client_1_power_posts[0]["properties"]["inputLimit"], 800)
        self.assertEqual(client_3_power_posts[0]["properties"]["inputLimit"], 800)
        self.assertEqual(state.input_limit_effective, 1600)
        self.assertEqual(state.devices[1].latest_power_cmd, 0)

        state.devices[1].recovery_started_ts = 1.0
        clients = [_FakeClient() for _idx in range(3)]
        asyncio.run(
            execute_post(
                {"properties": {"acMode": 1, "inputLimit": 2400}},
                clients,
                state,
                Config(
                    device_ips=["ip1", "ip2", "ip3"],
                    get_cache_max_age=300.0,
                    get_recovery_window=0.0,
                ),
                lambda *args, **kwargs: None,
            )
        )

        self.assertGreaterEqual(len(clients[0].posts), 1)
        self.assertGreaterEqual(len(clients[1].posts), 1)
        self.assertGreaterEqual(len(clients[2].posts), 1)
        self.assertTrue(
            any("inputLimit" in post["properties"] for post in clients[1].posts)
        )

    def test_post_sends_full_discharge_command_when_device_is_excluded(self) -> None:
        cfg = Config(
            device_ips=["ip1", "ip2", "ip3"],
            get_cache_max_age=300.0,
            get_recovery_window=30.0,
            degraded_power_hold_seconds=999999999.0,
        )
        state = ProxyState(
            device_count=3,
            devices=[
                DeviceState(ip="ip1", sn="SN1", electric_level=50),
                DeviceState(
                    ip="ip2",
                    sn="SN2",
                    electric_level=50,
                    last_response=_device(
                        2,
                        "SN2",
                        ac_mode=2,
                        input_limit=0,
                        output_limit=500,
                    ),
                    last_successful_get_ts=50.0,
                    excluded_since_ts=100.0,
                    recovery_started_ts=0.0,
                ),
                DeviceState(ip="ip3", sn="SN3", electric_level=50),
            ],
            max_power_out=800,
            ac_mode=2,
            startup_ts=1.0,
        )
        clients = [_FakeClient() for _idx in range(3)]

        asyncio.run(
            execute_post(
                {"properties": {"acMode": 2, "outputLimit": 1600}},
                clients,
                state,
                cfg,
                lambda *args, **kwargs: None,
            )
        )

        self.assertGreaterEqual(len(clients[0].posts), 1)
        self.assertEqual(len(clients[1].posts), 0)
        self.assertGreaterEqual(len(clients[2].posts), 1)
        self.assertEqual(clients[0].posts[0]["properties"]["outputLimit"], 800)
        self.assertEqual(clients[2].posts[0]["properties"]["outputLimit"], 800)
        self.assertEqual(state.output_limit_effective, 1600)
        self.assertEqual(state.devices[1].latest_power_cmd, 0)


def _combined_three_device_response() -> dict:
    results = [_device(1, "SN1"), _device(2, "SN2"), _device(3, "SN3")]
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1"),
            DeviceState(ip="ip2"),
            DeviceState(ip="ip3"),
        ],
    )
    state.devices_active_idx = [0, 1, 2]
    state.device_active_count = 3
    state.latest_power_cmd = 300
    for idx, dev in enumerate(state.devices):
        props = results[idx]["properties"]
        dev.electric_level = props["electricLevel"]
        dev.soc_limit = props["socLimit"]
        dev.soc_status = props["socStatus"]
        dev.smart_mode = props["smartMode"]
        dev.sn = results[idx]["sn"]
        dev.charge_max_limit = props["chargeMaxLimit"]
        dev.inverse_max_power = props["inverseMaxPower"]
        dev.latest_power_cmd = 100

    return build_combined_response(
        results,
        state,
        Config(
            device_ips=["ip1", "ip2", "ip3"],
            solar_power_info=True,
            damper_enable=True,
            always_dual_mode=True,
            equal_mode=True,
        ),
    )


class _FakeClient:
    def __init__(self, post_response: dict | None = None):
        self.posts = []
        self._post_response = post_response

    async def post(self, payload: dict, *, reason: str = "ha_call") -> dict:
        self.posts.append(payload)
        return self._post_response or {"ack": "pong"}


class _FakeAiohttpResponse:
    def __init__(self, status: int, data: dict | None = None):
        self.status = status
        self._data = data or {"ack": "pong"}

    async def json(self, content_type=None):
        return self._data


class _FakeAiohttpPostContext:
    def __init__(
        self,
        *,
        status: int = 200,
        data: dict | None = None,
        exception: Exception | None = None,
    ):
        self._response = _FakeAiohttpResponse(status, data)
        self._exception = exception

    async def __aenter__(self):
        if self._exception is not None:
            raise self._exception
        return self._response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeAiohttpSession:
    def __init__(
        self,
        *,
        status: int = 200,
        data: dict | None = None,
        exception: Exception | None = None,
    ):
        self._status = status
        self._data = data
        self._exception = exception
        self.posts: list[tuple[str, dict]] = []
        self.closed = False

    def post(self, url: str, json: dict):
        self.posts.append((url, json))
        return _FakeAiohttpPostContext(
            status=self._status,
            data=self._data,
            exception=self._exception,
        )

    async def close(self):
        self.closed = True


class _DelayedGetClient:
    def __init__(self, response: dict):
        self._response = response
        self._event = asyncio.Event()

    async def get(self) -> dict:
        await self._event.wait()
        return self._response

    def release(self) -> None:
        self._event.set()


class _MutableGetClient:
    def __init__(self, response: dict | None):
        self.response = response
        self.get_calls = 0

    async def get(self) -> dict | None:
        self.get_calls += 1
        return self.response


class _NeverResolvingQueue:
    async def enqueue_get(self):
        return asyncio.get_running_loop().create_future()

    async def depths(self):
        return 1, 0


class _ImmediateGetQueue:
    def __init__(self, response: dict):
        self.response = response
        self.enqueue_get_calls = 0

    async def enqueue_get(self):
        self.enqueue_get_calls += 1
        future = asyncio.get_running_loop().create_future()
        future.set_result(self.response)
        return future

    async def depths(self):
        return 0, 0


class _FakeClock:
    def __init__(self, *, base: float, step: float):
        self.base = base
        self.step = step
        self.tick = 0

    def now(self) -> float:
        return self.base + self.tick * self.step


class _ClockedGetQueue:
    def __init__(self, state: ProxyState, cfg: Config, clock: _FakeClock):
        self.state = state
        self.cfg = cfg
        self.clock = clock
        self.enqueue_get_calls = 0

    async def enqueue_get(self):
        self.enqueue_get_calls += 1
        current_ts = self.clock.now()
        self.state.last_upstream_get_ts = current_ts
        self.state.latest_get_ts = current_ts
        response = {
            "proxyVersion": "test",
            "packData": [],
            "properties": {
                "sn_1": "SN1",
                "ipAddress_1": "ip1",
                "freshCounter": self.enqueue_get_calls,
            },
        }
        data = response_with_proxy_health(
            response,
            self.state,
            self.cfg,
            served_from_cache=False,
            reason="fresh",
            refresh_in_progress=False,
            current_ts=current_ts,
        )
        self.state.last_get_response = data
        future = asyncio.get_running_loop().create_future()
        future.set_result(data)
        return future

    async def depths(self):
        return 0, 0


class _FakeMetrics:
    def start_incoming(self, _method: str) -> None:
        return None

    def finish_incoming(
        self,
        _method: str,
        _duration_ms: float,
        _status: int,
        _timeout: bool,
    ) -> None:
        return None

    def record_queue_batch(self, **_kwargs) -> None:
        return None

    def record_incoming_get_outcome(self, _outcome: str) -> None:
        return None

    def record_incoming_post_unsent(self, _reason: str, _count: int = 1) -> None:
        return None

    def record_incoming_get_rate_limited_cache(self) -> None:
        return None

    def set_incoming_queue_depth(self, _get_depth: int, _post_depth: int) -> None:
        return None


async def _noop_publish(_response: dict, **_kwargs) -> None:
    return None


async def _noop_record_depths() -> None:
    return None


def _device(
    idx: int,
    sn: str,
    *,
    ac_mode: int | None = 1,
    input_limit: int = 100,
    output_limit: int = 0,
    output_pack_power: int = 0,
    pack_input_power: int | None = None,
    grid_input_power: int | None = None,
    output_home_power: int = 0,
) -> dict:
    if grid_input_power is None:
        grid_input_power = 20 + idx
    if pack_input_power is None:
        pack_input_power = 10 + idx
    return {
        "sn": sn,
        "product": f"Product {idx}",
        "packData": [{"socLevel": 50 + idx, "maxTemp": 2831 + idx}],
        "properties": {
            "acMode": ac_mode,
            "inputLimit": input_limit,
            "outputLimit": output_limit,
            "outputPackPower": output_pack_power,
            "packInputPower": pack_input_power,
            "gridInputPower": grid_input_power,
            "outputHomePower": output_home_power,
            "solarInputPower": 0,
            "gridOffPower": 0,
            "minSoc": 100,
            "socSet": 1000,
            "socLimit": idx,
            "electricLevel": 40 + idx,
            "smartMode": 1,
            "BatVolt": 5200,
            "remainOutTime": 0,
            "hyperTmp": 2831 + idx,
            "chargeMaxLimit": 800,
            "inverseMaxPower": 800,
            "packNum": 1,
            "rssi": -40,
            "is_error": 0,
            "socStatus": 0,
            "gridReverse": 0,
            "batCalTime": 12,
            "pvStatus": 1,
            "acStatus": 1,
            "dcStatus": 1,
            "gridOffMode": 2,
            "solarPower1": 1,
            "solarPower2": 2,
            "solarPower3": 3,
            "solarPower4": 4,
        },
    }


class SensorPublicationRuntimeTests(unittest.IsolatedAsyncioTestCase):
    def make_proxy(self, *, awaitable=False):
        proxy = ZendureProxy.__new__(ZendureProxy)
        proxy._cfg = Config(device_ips=["ip1", "ip2", "ip3"])
        proxy._mqtt_api = None
        proxy._mqtt_sensor_error_logged = False
        proxy._proxy_ha_sensor_owned_entities = set()
        proxy._metrics = MetricsRegistry(3)
        proxy._proxy_log = lambda *args, **kwargs: None
        proxy.writes = []
        proxy.ha_states = {}

        def result(value):
            return asyncio.create_task(asyncio.sleep(0, result=value)) if awaitable else value

        def get_state(entity_id, attribute=None):
            return result(proxy.ha_states.get(entity_id))

        def set_state(entity_id, **kwargs):
            proxy.writes.append((entity_id, deepcopy(kwargs)))
            proxy.ha_states[entity_id] = {"state": kwargs["state"], "attributes": kwargs["attributes"]}
            return result(None)

        proxy.get_state = get_state
        proxy.set_state = set_state
        return proxy

    async def test_intervals_and_hour_day_heartbeats_with_direct_and_task_apis(self):
        intervals = {
            "sensor.zendure_1_vermogen_aansturing": 0,
            "sensor.vermogensopdracht_zendure_1": 0,
            "sensor.zendure_1_laadpercentage": 0,
            "sensor.zendure_1_modus": 0,
            "sensor.relay_saver_resterende_seconden": 10,
            "sensor.anti_pingpong_smart_netto_euro": 60,
            "sensor.zendure_1_wifi_rssi": 60,
            "sensor.zendure_1_omvormer_temperatuur": 600,
            "sensor.zendure_1_serienummer": 0,
        }
        for awaitable in (False, True):
            for entity_id, interval in intervals.items():
                with self.subTest(awaitable=awaitable, entity_id=entity_id):
                    proxy = self.make_proxy(awaitable=awaitable)
                    sensors = {entity_id: ("10", {"friendly_name": "Test"})}
                    with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors), patch("zendure_proxy.now", return_value=100):
                        await proxy._publish_proxy_ha_sensors({})
                        await proxy._publish_proxy_ha_sensors({})
                    self.assertEqual(len(proxy.writes), 1)
                    sensors[entity_id] = ("20", {"friendly_name": "Test"})
                    if interval:
                        with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors), patch("zendure_proxy.now", return_value=100 + interval - 1):
                            await proxy._publish_proxy_ha_sensors({})
                        self.assertEqual(len(proxy.writes), 1)
                    with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors), patch("zendure_proxy.now", return_value=100 + interval):
                        await proxy._publish_proxy_ha_sensors({})
                    self.assertEqual(len(proxy.writes), 2)
                    heartbeat = 60 if entity_id.endswith("wifi_rssi") else (86400 if entity_id.endswith("serienummer") else 3600)
                    with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors):
                        with patch("zendure_proxy.now", return_value=100 + interval + heartbeat - 1):
                            await proxy._publish_proxy_ha_sensors({})
                        self.assertEqual(len(proxy.writes), 2)
                        with patch("zendure_proxy.now", return_value=100 + interval + heartbeat):
                            await proxy._publish_proxy_ha_sensors({})
                    self.assertEqual(len(proxy.writes), 3)

    async def test_health_attributes_throttled_but_state_transitions_immediate(self):
        proxy = self.make_proxy()
        entity_id = "sensor.zendure_1_health"
        sensors = {entity_id: ("Healthy", {"age": 1})}
        with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors):
            for ts, state, age in [(100, "Healthy", 1), (101, "Healthy", 2),
                                   (160, "Healthy", 3), (161, "Degraded", 4),
                                   (162, "Dead", 5), (163, "Healthy", 6)]:
                sensors[entity_id] = (state, {"age": age})
                with patch("zendure_proxy.now", return_value=ts):
                    await proxy._publish_proxy_ha_sensors({})
        self.assertEqual([item[1]["state"] for item in proxy.writes],
                         ["Healthy", "Healthy", "Degraded", "Dead", "Healthy"])

    async def test_temperature_unavailable_recovery_and_countdown_end_are_immediate(self):
        for entity_id, values in [
            ("sensor.zendure_1_omvormer_temperatuur", ["20", "unavailable", "21"]),
            ("sensor.zendure_2400_ac_batterij_7_temperatuur", ["20", "unknown", "21"]),
            ("sensor.relay_saver_resterende_seconden", ["10", "0", "9"]),
        ]:
            proxy = self.make_proxy()
            sensors = {}
            with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors):
                for index, value in enumerate(values):
                    sensors[entity_id] = (value, {})
                    with patch("zendure_proxy.now", return_value=100 + index):
                        await proxy._publish_proxy_ha_sensors({})
            expected = values if "temperatuur" in entity_id else values[:2]
            self.assertEqual([item[1]["state"] for item in proxy.writes], expected)

    async def test_restart_recognizes_owned_marker_without_claiming_rest_sensors(self):
        for marker, owned in [(True, True), ("true", True), ("True", True),
                              (False, False), ("false", False), (None, False)]:
            proxy = self.make_proxy()
            entity_id = "sensor.anti_pingpong_status"
            proxy.ha_states[entity_id] = {"state": "Uit", "attributes": {"zendure_proxy_managed": marker}}
            with patch("zendure_proxy.build_proxy_ha_sensors", return_value={entity_id: ("Aan", {})}):
                await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(bool(proxy.writes), owned)

    async def test_concurrent_report_publications_write_identical_values_once(self):
        proxy = self.make_proxy(awaitable=True)
        response = {"properties": {}, "packData": [], "proxyVersion": "test"}
        with patch("zendure_proxy.now", return_value=100):
            await asyncio.gather(*(proxy._publish_report_sensors(response) for _ in range(3)))
        entity_ids = [item[0] for item in proxy.writes]
        self.assertEqual(len(entity_ids), len(set(entity_ids)))
        self.assertIn("sensor.zendure_3_deep_standby", entity_ids)

    async def test_restored_placeholders_keep_ids_with_mqtt_and_after_proxy_restart(self):
        entity_id = "sensor.zendure_1_laadpercentage"
        active_rest = "sensor.zendure_2_laadpercentage"
        for awaitable in (False, True):
            with self.subTest(awaitable=awaitable):
                proxy = self.make_proxy(awaitable=awaitable)
                published = []
                proxy._mqtt_api = types.SimpleNamespace(
                    mqtt_publish=lambda *args, **kwargs: published.append(args)
                )
                proxy.ha_states[entity_id] = {
                    "state": "unavailable", "attributes": {"restored": True}
                }
                proxy.ha_states[active_rest] = {"state": "10", "attributes": {}}
                sensors = {entity_id: (10, {}), active_rest: (20, {})}
                with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors):
                    with patch("zendure_proxy.now", return_value=100):
                        await proxy._publish_proxy_ha_sensors({})
                        await proxy._publish_proxy_ha_sensors({})
                    self.assertEqual(len(proxy.writes), 1)
                    self.assertTrue(proxy.ha_states[entity_id]["attributes"]["proxy_restored_entity"])
                    self.assertNotIn("restored", proxy.ha_states[entity_id]["attributes"])
                    self.assertTrue(proxy.writes[0][1]["replace"])
                    # Live AppDaemon converts boolean attributes into text.
                    proxy.ha_states[entity_id]["attributes"]["proxy_restored_entity"] = "true"
                    proxy.ha_states[entity_id]["attributes"]["zendure_proxy_managed"] = "true"
                    sensors[entity_id] = (11, {})
                    with patch("zendure_proxy.now", return_value=101):
                        await proxy._publish_proxy_ha_sensors({})
                    self.assertEqual(len(proxy.writes), 2)
                    restarted = self.make_proxy(awaitable=awaitable)
                    restarted._mqtt_api = proxy._mqtt_api
                    restarted.ha_states.update(deepcopy(proxy.ha_states))
                    sensors[entity_id] = (12, {})
                    with patch("zendure_proxy.now", return_value=102):
                        await restarted._publish_proxy_ha_sensors({})
                    self.assertEqual([w[0] for w in restarted.writes], [entity_id])
                    self.assertEqual(restarted.ha_states[entity_id]["state"], "12")
                    self.assertEqual(restarted.ha_states[active_rest]["state"], "10")
                    self.assertEqual(published, [])

    async def test_failed_write_is_retried_and_does_not_advance_publication_clock(self):
        proxy = self.make_proxy()
        entity_id = "sensor.zendure_1_omvormer_temperatuur"
        actual = proxy.set_state
        proxy.set_state = lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("failed"))
        with patch("zendure_proxy.build_proxy_ha_sensors", return_value={entity_id: (20, {})}), patch("zendure_proxy.now", return_value=100):
            await proxy._publish_proxy_ha_sensors({})
            self.assertNotIn(entity_id, proxy._sensor_publications.published)
            proxy.set_state = actual
            await proxy._publish_proxy_ha_sensors({})
        self.assertEqual(len(proxy.writes), 1)

    async def test_metrics_queue_ten_seconds_counters_sixty_seconds_and_hourly_heartbeat(self):
        for awaitable in (False, True):
            proxy = self.make_proxy(awaitable=awaitable)
            queue = "sensor.zendure_proxy_queue_get_depth"
            counter = "sensor.zendure_proxy_incoming_get_total"
            sensors = {queue: (0, {}), counter: (0, {"state_class": "total_increasing"})}
            with patch.object(proxy._metrics, "flat_ha_sensors", return_value=sensors):
                with patch("zendure_proxy.now", return_value=100):
                    await proxy._publish_metrics_sensors()
                self.assertTrue(all(item[1]["state"] == "0" for item in proxy.writes))
                sensors[queue] = (1, {})
                sensors[counter] = (1, {"state_class": "total_increasing"})
                for ts, count in [(109, 2), (110, 3), (159, 3), (160, 4), (3760, 6)]:
                    with patch("zendure_proxy.now", return_value=ts):
                        await proxy._publish_metrics_sensors()
                    self.assertEqual(len(proxy.writes), count)

    async def test_mqtt_config_change_reconnect_and_awaitable_api(self):
        proxy = self.make_proxy(awaitable=True)
        published = []
        proxy._mqtt_api = types.SimpleNamespace(mqtt_publish=lambda topic, payload, **kwargs:
            asyncio.create_task(asyncio.sleep(0, result=published.append((topic, payload)))))
        entity_id = "sensor.zendure_1_vermogen_aansturing"
        sensors = {entity_id: (10, {"friendly_name": "Power"})}
        with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors), patch("zendure_proxy.now", return_value=100):
            await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(len(published), 3)
            self.assertFalse(json.loads(published[0][1])["force_update"])
            sensors[entity_id] = (11, {"friendly_name": "Power"})
            await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(len(published), 5)
            sensors[entity_id] = (11, {"friendly_name": "Measured Power"})
            await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(len(published), 8)
            await proxy._mqtt_connection_changed("MQTT_MESSAGE", {}, {})
            await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(len(published), 11)

    async def test_cache_heartbeat_keeps_last_real_measurement_timestamp(self):
        proxy = self.make_proxy()
        response = {"properties": {"gridInputPower_1": 250, "rssi_1": -65}, "packData": [],
                    "proxyHealth": {"configuredCount": 3, "lastSuccessfulGetAtBySlot": {"1": 1234, "2": 1200, "3": 1250}}}
        entity_id = "sensor.zendure_1_vermogen_aansturing"
        with patch("zendure_proxy.now", return_value=100), patch("zendure_proxy.time.time", return_value=2000):
            await proxy._publish_report_sensors(response)
        first = deepcopy(proxy.ha_states[entity_id])
        proxy.writes.clear()
        response["proxyHealth"].update(servedFromCache=True, reason="rate_limited")
        with patch("zendure_proxy.now", return_value=3699):
            await proxy._publish_report_sensors(response, force_health_sensor_refresh=True)
        self.assertEqual({item[0] for item in proxy.writes}, {
            f"sensor.zendure_{n}_wifi_rssi" for n in range(1, 4)
        })
        self.assertEqual(proxy.ha_states["sensor.zendure_1_wifi_rssi"]["attributes"]["proxy_last_successful_get_at"], 1234)
        proxy.writes.clear()
        with patch("zendure_proxy.now", return_value=3700), patch("zendure_proxy.time.time", return_value=5600):
            await proxy._publish_report_sensors(response)
        latest = proxy.ha_states[entity_id]
        self.assertEqual(latest["attributes"]["proxy_last_successful_get_at"], 1234)
        self.assertEqual(first["attributes"]["proxy_updated_at"], "2000")
        self.assertEqual(latest["attributes"]["proxy_updated_at"], "5600")
        self.assertNotIn("sensor.zendure_1_serienummer", [item[0] for item in proxy.writes])

    def test_success_timestamps_advance_on_device_success_only(self):
        state = ProxyState(device_count=2, devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")], startup_ts=90)
        cfg = Config(device_ips=["ip1", "ip2"])
        with patch("zendure_proxy_health.time.time", return_value=1000):
            record_get_results(state, cfg, [_device(1, "SN1"), _device(2, "SN2")], current_ts=100)
        with patch("zendure_proxy_health.time.time", return_value=1100):
            record_get_results(state, cfg, [_device(1, "SN1"), None], current_ts=101)
        response = response_with_proxy_health({"properties": {}, "packData": []}, state, cfg,
            served_from_cache=True, reason="ha_get_timeout", refresh_in_progress=True, current_ts=105)
        self.assertEqual(response["proxyHealth"]["lastSuccessfulGetAtBySlot"], {"1": 1100, "2": 1000})
        self.assertEqual(state.devices[1].last_successful_get_epoch, 1000)

    async def test_heartbeat_timer_publishes_without_fetching_and_preserves_daily_exception(self):
        proxy = self.make_proxy()
        proxy._state = ProxyState(device_count=3, devices=[DeviceState(ip=f"ip{i}", last_successful_get_ts=100)
            for i in range(1, 4)], startup_ts=100)
        response = {"properties": {}, "packData": [], "proxyVersion": "test"}
        proxy._state.last_get_response = response
        proxy._state.latest_get_ts = 3600
        proxy._cfg.degraded_power_hold_seconds = 100000
        with patch("zendure_proxy.now", return_value=100):
            await proxy._publish_report_sensors(response)
            await proxy._publish_metrics_sensors()
        proxy.writes.clear()
        with patch("zendure_proxy.now", return_value=3640), patch("zendure_proxy_health.now", return_value=3640), patch("zendure_proxy_get_handler.now", return_value=3640), patch("zendure_proxy.execute_get") as fetch:
            await proxy._publish_sensor_heartbeats()
            fetch.assert_not_called()
        entities = [item[0] for item in proxy.writes]
        self.assertIn("sensor.zendure_1_vermogen_aansturing", entities)
        self.assertNotIn("sensor.zendure_proxy_versie", entities)
        self.assertNotIn("sensor.zendure_1_serienummer", entities)
        self.assertIn("sensor.zendure_proxy_incoming_get_total", entities)

    async def test_mqtt_offline_fallback_is_republished_on_observed_reconnect(self):
        for awaitable in (False, True):
            proxy = self.make_proxy(awaitable=awaitable)
            connected = True
            published = []

            def connection_state():
                return asyncio.create_task(asyncio.sleep(0, result=connected)) if awaitable else connected

            proxy._mqtt_api = types.SimpleNamespace(
                mqtt_publish=lambda topic, payload, **kwargs: published.append((topic, payload)),
                is_client_connected=connection_state,
            )
            sensors = {"sensor.zendure_1_vermogen_aansturing": (10, {})}
            with patch("zendure_proxy.build_proxy_ha_sensors", return_value=sensors), patch("zendure_proxy.now", return_value=100):
                await proxy._publish_proxy_ha_sensors({})
                connected = False
                sensors["sensor.zendure_1_vermogen_aansturing"] = (11, {})
                await proxy._publish_proxy_ha_sensors({})
                self.assertEqual(len(proxy.writes), 1)
                connected = True
                await proxy._publish_proxy_ha_sensors({})
            self.assertEqual(len(published), 6)
            self.assertEqual(len([topic for topic, _payload in published if topic.endswith("/config")]), 2)

    async def test_initialize_registers_timers_and_mqtt_listener_with_direct_and_task_apis(self):
        for awaitable in (False, True):
            proxy = self.make_proxy()
            proxy.args = {"ip_zendure_1": "ip1", "proxy_ha_sensors_enabled": True}
            proxy._create_file_logger = lambda: None
            proxy._restore_metrics_counters_from_ha = _noop_record_depths
            proxy._start_server = _noop_record_depths
            proxy.log = lambda *_args, **_kwargs: None
            timers = []
            listeners = []

            def result(value):
                return asyncio.create_task(asyncio.sleep(0, result=value)) if awaitable else value

            def run_every(callback, start, interval):
                timers.append((callback, interval))
                return result(f"timer-{interval}")

            def listen_event(callback, event, **kwargs):
                listeners.append((callback, event, kwargs))
                return result("mqtt-listener")

            mqtt = types.SimpleNamespace(listen_event=listen_event)
            proxy.get_plugin_api = lambda name: result(mqtt)
            proxy.register_endpoint = lambda *_args: result("endpoint")
            proxy.register_route = lambda *_args: result("route")
            proxy.run_every = run_every
            with patch("zendure_proxy.DeviceClient") as device_client:
                await proxy.initialize()
            sent_command = device_client.call_args.kwargs["on_power_command_sent"]
            self.assertIsNone(proxy._state.devices[0].last_sent_power_cmd)
            sent_command(0)
            self.assertEqual(proxy._state.devices[0].last_sent_power_cmd, 0)
            proxy._processor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await proxy._processor_task
            self.assertIn((proxy._publish_sensor_heartbeats, 60), timers)
            self.assertIn((proxy._publish_metrics_sensors, 10), timers)
            self.assertIn((proxy._refresh_proxy_ha_sensors, 300), timers)
            self.assertEqual(proxy._mqtt_connection_handle, "mqtt-listener")
            self.assertEqual(listeners[0][1:], ("MQTT_MESSAGE", {"state": "Connected", "topic": None}))

    async def test_get_mqtt_api_resolves_failed_task_and_disabled_discovery(self):
        proxy = self.make_proxy()

        async def missing_plugin():
            raise RuntimeError("MQTT unavailable")

        proxy.log = lambda *_args, **_kwargs: None
        proxy.get_plugin_api = lambda name: asyncio.create_task(missing_plugin())
        self.assertIsNone(await proxy._get_mqtt_api())
        proxy._cfg.proxy_ha_sensors_mqtt_discovery_enabled = False
        proxy.get_plugin_api = lambda name: self.fail("Disabled discovery must not load MQTT")
        self.assertIsNone(await proxy._get_mqtt_api())

    def test_pack_source_mapping_preserves_rest_payload_and_healthy_pack_availability(self):
        results = [_device(1, "SN1"), _device(2, "SN2")]
        state = ProxyState(device_count=2, devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")])
        cfg = Config(device_ips=["ip1", "ip2"])
        response = build_combined_response(results, state, cfg)
        self.assertEqual(response["packData"], results[0]["packData"] + results[1]["packData"])
        self.assertEqual(response["packDeviceSlots"], [1] * len(results[0]["packData"]) + [2] * len(results[1]["packData"]))
        self.assertEqual(response["inverterTemperatureDeviceSlots"], [1, 2])
        response["packData"] = [{"socLevel": 40, "maxTemp": 3001} for _ in range(7)]
        response["packDeviceSlots"] = [1] * 6 + [2]
        response["proxyHealth"] = {"configuredCount": 2, "excludedDevices": [{"slot": 1}],
                                   "lastSuccessfulGetAtBySlot": {"1": 1000, "2": 1100}}
        sensor = build_proxy_ha_sensors(response)["sensor.zendure_2400_ac_batterij_7_temperatuur"]
        self.assertEqual(sensor[0], 27)
        self.assertEqual(sensor[1]["proxy_source_slot"], 2)
        self.assertEqual(sensor[1]["proxy_last_successful_get_at"], 1100)
        sensors = build_proxy_ha_sensors(response, ";".join(["1"] * 7))
        self.assertEqual(sensors["sensor.zendure_2400_ac_batterij_7_temperatuur"][0], "unavailable")


if __name__ == "__main__":
    unittest.main()
