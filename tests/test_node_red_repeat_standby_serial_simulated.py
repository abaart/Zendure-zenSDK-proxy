from __future__ import annotations

import asyncio
import contextlib

from zendure_proxy import ZendureProxy, should_repeat_last_power
from zendure_proxy_config import Config, MAX_DEVICE_COUNT, is_placeholder_device_ip, load_config
from zendure_proxy_device_client import DeviceClient, build_device_url
from zendure_proxy_get_handler import execute_get
from zendure_proxy_post_handler import execute_post
from zendure_proxy_power import now
from zendure_proxy_standby import _delayed_standby, manage_standby
from zendure_proxy_state import DeviceState, ProxyState

from conftest import FakeDeviceClient, device_response
from node_red_expected import STANDBY_POST_PROPERTIES


class CloseTrackingFakeDeviceClient(FakeDeviceClient):
    def __init__(self, get_response: dict | None = None):
        super().__init__(get_response)
        self.close_post_connection_calls = 0
        self.close_get_connection_calls = 0

    async def close_post_connection(self) -> None:
        self.close_post_connection_calls += 1

    async def close_get_connection(self) -> None:
        self.close_get_connection_calls += 1


def _repeat_state(device_count: int = 2) -> ProxyState:
    state = ProxyState(
        device_count=device_count,
        devices=[
            DeviceState(ip=f"ip{idx + 1}", sn=f"SN{idx + 1}", electric_level=50)
            for idx in range(device_count)
        ],
    )
    state.latest_get_ts = 1000
    state.latest_power_message_ts = 960
    state.last_post_payload = {"properties": {"acMode": 1, "inputLimit": 500}}
    state.latest_power_cmd = 500
    return state


def test_manual_repeat_uses_node_red_guard_conditions() -> None:
    cfg = Config(device_ips=["ip1", "ip2"], manual_mode_repeat=True)
    state = _repeat_state()

    assert should_repeat_last_power(state, cfg, current_ts=1000) is True

    state.latest_power_repeat_ts = 990
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state.latest_power_repeat_ts = 979
    assert should_repeat_last_power(state, cfg, current_ts=1000) is True

    state = _repeat_state()
    state.latest_power_message_ts = 990
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state(device_count=1)
    assert should_repeat_last_power(state, Config(device_ips=["ip1"]), current_ts=1000) is False

    state = _repeat_state()
    state.latest_power_cmd = 0
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state()
    state.latest_get_ts = 980
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state()
    for device in state.devices:
        device.soc_limit = 1
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state()
    state.last_post_payload = {"properties": {"acMode": 1, "inputLimit": 0}}
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state()
    state.last_post_payload = {"properties": {"inputLimit": 500, "outputLimit": 0}}
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False

    state = _repeat_state()
    state.latest_power_cmd = -500
    state.last_post_payload = {"properties": {"acMode": 2, "outputLimit": 500}}
    for device in state.devices:
        device.soc_limit = 2
    assert should_repeat_last_power(state, cfg, current_ts=1000) is False


def test_delayed_standby_posts_smartmode_and_zero_power_properties() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", smart_mode=1),
            DeviceState(ip="ip2", sn="SN2", smart_mode=1),
        ],
    )
    state.devices_active_idx = [0]
    standby_client = CloseTrackingFakeDeviceClient()
    clients = [FakeDeviceClient(), standby_client]

    asyncio.run(
        _delayed_standby(
            1,
            state,
            clients,
            0,
            lambda *args, **kwargs: None,
        )
    )

    assert clients[1].post_payloads == [
        {"sn": "SN2", "properties": STANDBY_POST_PROPERTIES}
    ]
    assert standby_client.close_post_connection_calls == 1
    assert standby_client.close_get_connection_calls == 1
    assert state.devices[1].standby_device is True


def test_delayed_standby_skips_duplicate_zero_timestamp() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", smart_mode=1),
            DeviceState(ip="ip2", sn="SN2", smart_mode=1, latest_power_cmd_zero_ts=123),
        ],
    )
    state.devices_active_idx = [0]
    clients = [FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(_delayed_standby(1, state, clients, 0, lambda *args, **kwargs: None))
    state.devices[1].standby_task = None
    asyncio.run(_delayed_standby(1, state, clients, 0, lambda *args, **kwargs: None))

    assert clients[1].post_payloads == [
        {"sn": "SN2", "properties": STANDBY_POST_PROPERTIES}
    ]


def test_delayed_standby_rechecks_recent_successful_get_before_post() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", smart_mode=1),
            DeviceState(
                ip="ip2",
                sn="SN2",
                smart_mode=1,
                latest_power_cmd_zero_ts=123,
            ),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        latest_power_cmd=500,
        latest_get_ts=now() - 11,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        _delayed_standby(
            1,
            state,
            clients,
            0,
            lambda *args, **kwargs: None,
            cfg=Config(device_ips=["ip1", "ip2"]),
        )
    )

    assert clients[1].post_payloads == []


def test_manage_standby_blocks_node_red_guard_conditions() -> None:
    cfg = Config(device_ips=["ip1", "ip2"], standby_timer=300)
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=50),
            DeviceState(ip="ip2", sn="SN2", electric_level=55, latest_power_cmd_zero_ts=10),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        latest_power_cmd=500,
        latest_get_ts=now(),
    )
    clients = [FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        manage_standby(
            state,
            clients,
            1,
            [500, 0],
            cfg,
            lambda *args, **kwargs: None,
        )
    )
    assert state.devices[1].standby_task is None

    state.devices[1].electric_level = 80
    state.transition_start_ts = now()
    asyncio.run(
        manage_standby(
            state,
            clients,
            1,
            [500, 0],
            cfg,
            lambda *args, **kwargs: None,
        )
    )
    assert state.devices[1].standby_task is None

    state.transition_start_ts = 0
    state.latest_get_ts = now() - 11
    asyncio.run(
        manage_standby(
            state,
            clients,
            1,
            [500, 0],
            cfg,
            lambda *args, **kwargs: None,
        )
    )
    assert state.devices[1].standby_task is None

    state.latest_get_ts = now()
    state.latest_power_cmd = 0
    asyncio.run(
        manage_standby(
            state,
            clients,
            1,
            [0, 0],
            cfg,
            lambda *args, **kwargs: None,
        )
    )
    assert state.devices[1].standby_task is None


def test_manage_standby_allows_charging_when_soc_diff_is_below_node_red_threshold() -> None:
    cfg = Config(device_ips=["ip1", "ip2"], standby_timer=300)
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=50, smart_mode=1),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=52,
                smart_mode=1,
                latest_power_cmd_zero_ts=now() - 100,
            ),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        latest_power_cmd=500,
        latest_get_ts=now(),
    )
    clients = [FakeDeviceClient(), FakeDeviceClient()]

    async def run_check() -> None:
        await manage_standby(
            state,
            clients,
            1,
            [500, 0],
            cfg,
            lambda *args, **kwargs: None,
        )
        task = state.devices[1].standby_task
        assert task is not None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run_check())


def test_periodic_standby_check_schedules_overdue_passive_device() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=50, smart_mode=1),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=80,
                smart_mode=1,
                latest_power_cmd_zero_ts=now() - 400,
            ),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        ac_mode=1,
        latest_power_cmd=500,
        latest_get_ts=now(),
    )
    proxy = ZendureProxy.__new__(ZendureProxy)
    proxy._state = state
    proxy._clients = [FakeDeviceClient(), FakeDeviceClient()]
    proxy._cfg = Config(device_ips=["ip1", "ip2"], standby_timer=300)
    proxy._proxy_log = lambda *args, **kwargs: None

    async def run_check() -> None:
        await proxy._standby_check()
        task = state.devices[1].standby_task
        assert task is not None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run_check())


def test_smart_mode_one_post_can_schedule_standby_for_passive_device() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=50, smart_mode=1),
            DeviceState(ip="ip2", sn="SN2", electric_level=80, smart_mode=0),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        ac_mode=1,
        latest_power_cmd=500,
        latest_get_ts=now(),
    )
    clients = [FakeDeviceClient(), FakeDeviceClient()]

    async def run_post() -> None:
        await execute_post(
            {"properties": {"smartMode": 1}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2"], standby_timer=300),
            lambda *args, **kwargs: None,
        )
        task = state.devices[1].standby_task
        assert task is not None
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    asyncio.run(run_post())


def test_serial_retry_populates_missing_serial_numbers() -> None:
    proxy = ZendureProxy.__new__(ZendureProxy)
    proxy._cfg = Config(device_ips=["ip1", "ip2"])
    proxy._metrics = _FakeMetrics()

    async def publish(_response):
        pass

    proxy._publish_report_sensors = publish
    proxy._clients = [
        FakeDeviceClient(device_response(1, "SN1")),
        FakeDeviceClient(device_response(2, "SN2")),
    ]
    proxy._state = ProxyState(
        device_count=2,
        devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
    )
    proxy._proxy_log = lambda *args, **kwargs: None

    asyncio.run(proxy._ensure_serial_numbers())

    assert [device.sn for device in proxy._state.devices] == ["SN1", "SN2"]


def test_report_request_returns_504_when_no_cached_report_can_cover_ha_timeout() -> None:
    proxy = ZendureProxy.__new__(ZendureProxy)
    client = FakeDeviceClient(None)
    proxy._cfg = Config(device_ips=["ip1"], ha_get_response_timeout=0.01)
    proxy._clients = [client]
    proxy._state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
    proxy._metrics = _FakeMetrics()
    proxy._queue = _NeverResolvingQueue()
    proxy._proxy_log = lambda *args, **kwargs: None
    proxy._publish_proxy_ha_sensors = _noop_publish
    proxy._record_incoming_depths = _noop_record_depths
    proxy._debug_capture_payload = lambda *args, **kwargs: None

    data, status = asyncio.run(proxy._execute_report_request())

    assert status == 504
    assert data == {"error": "Cached GET response expired"}
    assert client.get_calls == 0


def test_execute_get_returns_partial_response_when_one_device_is_missing() -> None:
    state = ProxyState(
        device_count=2,
        devices=[
            DeviceState(ip="ip1", sn="SN1"),
            DeviceState(ip="ip2", sn="SN2"),
        ],
        last_get_response={"cached": True},
    )
    clients = [FakeDeviceClient(device_response(1, "SN1")), FakeDeviceClient(None)]

    response = asyncio.run(
        execute_get(
            clients,
            state,
            Config(
                device_ips=["ip1", "ip2"],
            ),
            lambda *args, **kwargs: None,
        )
    )

    assert response["proxyHealth"]["reason"] == "upstream_partial"
    assert response["proxyHealth"]["degradedDevices"][0]["serialNumber"] == "SN2"


def test_successful_get_updates_latest_get_timestamp_only_after_device_replies() -> None:
    state = ProxyState(
        device_count=1,
        devices=[DeviceState(ip="ip1", sn="SN1")],
    )
    state.latest_get_ts = 0
    clients = [FakeDeviceClient(device_response(1, "SN1"))]

    asyncio.run(
        execute_get(
            clients,
            state,
            Config(device_ips=["ip1"]),
            lambda *args, **kwargs: None,
        )
    )

    assert state.latest_get_ts > 0

    previous_ts = state.latest_get_ts
    clients = [FakeDeviceClient(None)]
    response = asyncio.run(
        execute_get(
            clients,
            state,
            Config(device_ips=["ip1"]),
            lambda *args, **kwargs: None,
        )
    )

    assert state.latest_get_ts == previous_ts
    assert response["proxyHealth"]["servedFromCache"] is True


def test_simulated_device_urls_and_placeholder_ips_are_compatible_with_node_red() -> None:
    assert build_device_url(
        "testdevice1",
        "properties/report",
        "proxy.local:8120/endpoint/properties/report",
    ) == "http://proxy.local:8120/endpoint/testdevice1/properties/report"
    assert build_device_url(
        "testdevice2",
        "properties/write",
        "proxy.local:8120/properties/write",
    ) == "http://proxy.local:8120/testdevice2/properties/write"

    assert is_placeholder_device_ip("192.168.x.x") is True
    assert is_placeholder_device_ip("192.168.x.y") is True
    assert load_config(
        {"ip_zendure_1": "192.168.x.x", "ip_zendure_2": "192.168.x.y"}
    ).device_ips == []


def test_zendure_request_timeout_is_user_configurable() -> None:
    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "zendure_request_timeout": "4.5",
        }
    )

    assert cfg.zendure_request_timeout == 4.5
    assert cfg.separate_get_post_connections is True
    assert cfg.idle_connection_close_seconds == 600.0

    async def run_client() -> None:
        client = DeviceClient(
            "ip1",
            lambda *args, **kwargs: None,
            request_timeout=cfg.zendure_request_timeout,
        )
        assert client._sessions["GET"].kwargs["timeout"].total == 4.5
        assert client._sessions["POST"].kwargs["timeout"].total == 4.5
        await client.close()

    asyncio.run(run_client())


def test_soc_boundary_power_settings_are_user_configurable() -> None:
    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "soc_boundary_min_device_power_watts": "125",
            "soc_boundary_low_power_change_diff": "2",
        }
    )

    assert cfg.soc_boundary_min_device_power_watts == 125
    assert cfg.soc_boundary_low_power_change_diff == 2


def test_load_config_accepts_devices_list_and_numbered_slots_through_ten() -> None:
    args = {
        f"ip_zendure_{idx}": f"192.168.1.{100 + idx}"
        for idx in range(1, MAX_DEVICE_COUNT + 1)
    }
    args["zendure_4_charge_max_watts"] = "650"
    args["devices"] = [
        {
            "ip": "192.168.2.101",
            "charge_max_watts": "500",
            "discharge_max_watts": "550",
        }
    ]

    cfg = load_config(args)

    assert len(cfg.device_ips) == MAX_DEVICE_COUNT
    assert cfg.device_ips[0] == "192.168.2.101"
    assert cfg.device_ips[1] == "192.168.1.102"
    assert cfg.device_ips[9] == "192.168.1.110"
    assert cfg.device_power_limits[0].charge_max_watts == 500
    assert cfg.device_power_limits[0].discharge_max_watts == 550
    assert cfg.device_power_limits[3].charge_max_watts == 650


def test_load_config_reports_invalid_device_caps_and_overflow() -> None:
    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "zendure_1_charge_max_watts": "0",
            "zendure_1_discharge_max_watts": "bad",
            "devices": [{"ip": f"192.168.2.{idx}"} for idx in range(1, 12)],
        }
    )

    assert len(cfg.device_ips) == MAX_DEVICE_COUNT
    assert cfg.device_ips[0] == "192.168.2.1"
    assert any("zendure_1_charge_max_watts" in warning for warning in cfg.config_warnings)
    assert any("zendure_1_discharge_max_watts" in warning for warning in cfg.config_warnings)
    assert any("max device count is 10" in warning for warning in cfg.config_warnings)


def test_connection_options_are_user_configurable() -> None:
    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "separate_get_post_connections": "false",
            "idle_connection_close_seconds": "120",
        }
    )

    assert cfg.separate_get_post_connections is False
    assert cfg.idle_connection_close_seconds == 120.0


def test_device_client_uses_separate_get_and_post_sessions_by_default() -> None:
    async def run_client() -> None:
        client = DeviceClient("ip1", lambda *args, **kwargs: None)

        assert sorted(client._sessions) == ["GET", "POST"]
        assert client._queues["GET"] is not client._queues["POST"]
        assert client._sessions["GET"].kwargs["connector"].kwargs["limit"] == 1
        assert client._sessions["POST"].kwargs["connector"].kwargs["limit"] == 1

        await client.close()

    asyncio.run(run_client())


def test_device_client_can_use_shared_get_post_session() -> None:
    async def run_client() -> None:
        client = DeviceClient(
            "ip1",
            lambda *args, **kwargs: None,
            separate_get_post_connections=False,
        )

        assert sorted(client._sessions) == ["SHARED"]
        assert client._queues["GET"] is client._queues["POST"]

        await client.close()

    asyncio.run(run_client())


def test_device_client_closes_post_session_without_closing_get_session() -> None:
    async def run_client() -> None:
        client = DeviceClient("ip1", lambda *args, **kwargs: None)
        get_session = client._sessions["GET"]
        post_session = client._sessions["POST"]

        await client.close_post_connection()

        assert client._sessions["GET"] is get_session
        assert client._sessions["POST"] is None
        assert get_session.closed is False
        assert post_session.closed is True

        recreated_post_session = await client._start_request("POST")
        await client._finish_request("POST")

        assert recreated_post_session is not post_session
        assert client._sessions["POST"] is recreated_post_session

        await client.close()

    asyncio.run(run_client())


def test_device_client_closes_idle_sessions() -> None:
    async def run_client() -> None:
        client = DeviceClient(
            "ip1",
            lambda *args, **kwargs: None,
            idle_connection_close_seconds=600.0,
        )
        get_session = client._sessions["GET"]
        post_session = client._sessions["POST"]
        client._last_activity_ts["GET"] = 100.0
        client._last_activity_ts["POST"] = 100.0

        await client.close_idle_connections(current_ts=701.0)

        assert client._sessions["GET"] is None
        assert client._sessions["POST"] is None
        assert get_session.closed is True
        assert post_session.closed is True

        await client.close()

    asyncio.run(run_client())


def test_anti_pingpong_grid_power_entity_uses_gielz_input_text() -> None:
    proxy = ZendureProxy.__new__(ZendureProxy)
    proxy._cfg = Config(
        device_ips=["ip1"],
        anti_pingpong_enable=True,
        anti_pingpong_activation_mode="smart",
    )
    proxy._state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
    proxy._proxy_log = lambda *args, **kwargs: None
    states = {
        "input_text.afwijkende_p1_sensor": "sensor.custom_p1_power",
        "sensor.custom_p1_power": "123",
    }
    proxy.get_state = lambda entity_id, **_kwargs: states.get(entity_id)

    entity_id = asyncio.run(proxy._resolve_anti_pingpong_grid_power_entity())

    assert entity_id == "sensor.custom_p1_power"
    assert proxy._state.anti_pingpong_grid_power_entity_source == (
        "input_text.afwijkende_p1_sensor"
        )


def test_mode_switch_delay_accepts_old_pause_config_key() -> None:
    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "anti_pingpong_mode_switch_pause_seconds": "45",
        }
    )

    assert cfg.anti_pingpong_mode_switch_delay_seconds == 45
    assert cfg.anti_pingpong_mode_switch_pause_seconds == 45

    cfg = load_config(
        {
            "ip_zendure_1": "192.168.1.101",
            "anti_pingpong_mode_switch_delay_seconds": "60",
            "anti_pingpong_mode_switch_pause_seconds": "45",
        }
    )

    assert cfg.anti_pingpong_mode_switch_delay_seconds == 60
    assert cfg.anti_pingpong_mode_switch_pause_seconds == 60


def test_anti_pingpong_grid_power_entity_falls_back_to_homewizard() -> None:
    proxy = ZendureProxy.__new__(ZendureProxy)
    proxy._cfg = Config(
        device_ips=["ip1"],
        anti_pingpong_enable=True,
        anti_pingpong_activation_mode="smart",
    )
    proxy._state = ProxyState(device_count=1, devices=[DeviceState(ip="ip1")])
    proxy._proxy_log = lambda *args, **kwargs: None
    states = {
        "input_text.afwijkende_p1_sensor": "",
        "sensor.homewizard_p1_vermogen": "456",
    }
    proxy.get_state = lambda entity_id, **_kwargs: states.get(entity_id)

    entity_id = asyncio.run(proxy._resolve_anti_pingpong_grid_power_entity())

    assert entity_id == "sensor.homewizard_p1_vermogen"
    assert proxy._state.anti_pingpong_grid_power_entity_source == (
        "sensor.homewizard_p1_vermogen"
    )


async def _noop_publish(_response: dict) -> None:
    return None


async def _noop_record_depths() -> None:
    return None


class _NeverResolvingQueue:
    async def enqueue_get(self):
        return asyncio.get_event_loop().create_future()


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

    def record_incoming_get_outcome(self, _outcome: str) -> None:
        return None

    def record_incoming_post_unsent(self, _reason: str, _count: int = 1) -> None:
        return None

    def record_incoming_get_rate_limited_cache(self) -> None:
        return None
