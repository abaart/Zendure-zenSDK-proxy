from __future__ import annotations

import asyncio
from unittest.mock import patch

from zendure_proxy_config import Config
from zendure_proxy_health import record_get_results
from zendure_proxy_post_handler import execute_post, power_control_repeat_payload
from zendure_proxy_power import (
    apply_transition,
    effective_min_soc_pct,
    now,
    soc_boundary_lockstep_active,
)
from zendure_proxy_state import DeviceState, ProxyState

from conftest import FakeDeviceClient


def test_round_setpoints_use_only_the_devices_needed_to_fit() -> None:
    cfg = Config(
        device_ips=["ip1", "ip2", "ip3"],
        single_mode_upper_pct=85,
        single_mode_lower_pct=45,
        damper_enable=True,
    )
    commands = [(600, 1), (625, 1), (800, 1), (810, 2), (1600, 2), (1610, 3), (600, 1)]
    started = now()
    for mode, key in [(1, "inputLimit"), (2, "outputLimit")]:
        state = ProxyState(
            device_count=3,
            devices=[DeviceState(electric_level=50, smart_mode=1) for _ in range(3)],
            device_active_count=3,
            devices_active_idx=[0, 1, 2],
        )
        clients = [FakeDeviceClient() for _ in state.devices]
        with patch("zendure_proxy_post_handler.now") as clock:
            for idx, (watts, expected_count) in enumerate(commands):
                payload = {"properties": {"acMode": mode, key: watts}}
                start = started + idx * 61
                for elapsed in (0, 59, 60):
                    clock.return_value = start + elapsed
                    asyncio.run(execute_post(
                        payload, clients, state, cfg, lambda *args, **kwargs: None,
                    ))
                    assert state.fixed_setpoint_active == (elapsed == 60)
                setpoints = [client.post_payloads[-1]["properties"][key] for client in clients]
                assert state.device_active_count == expected_count
                assert sum(power > 0 for power in setpoints) == expected_count
                assert sum(setpoints) == watts
                assert max(setpoints) <= 800
                assert state.single_to_dual_transition_start_ts == 0
                assert not state.dualmode_damper_active


def test_round_setpoint_picks_a_single_device_with_enough_capacity() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(electric_level=40, configured_charge_max_watts=400),
            DeviceState(electric_level=50, configured_charge_max_watts=800),
            DeviceState(electric_level=60, configured_charge_max_watts=700),
        ],
    )
    clients = [FakeDeviceClient() for _ in state.devices]
    cfg = Config(device_ips=["ip1", "ip2", "ip3"])
    start = now()
    with patch("zendure_proxy_post_handler.now") as clock:
        for elapsed, mode, key, watts, fixed in [
            (0, 1, "inputLimit", 600, False),
            (59, 1, "inputLimit", 600, False),
            (60, 1, "inputLimit", 600, True),
            (65, 1, "inputLimit", 601, False),
            (66, 1, "inputLimit", 600, False),
            (125, 2, "outputLimit", 600, False),
            (185, 2, "outputLimit", 600, True),
        ]:
            clock.return_value = start + elapsed
            asyncio.run(execute_post(
                {"properties": {"acMode": mode, key: watts}},
                clients, state, cfg, lambda *args, **kwargs: None,
            ))
            assert state.fixed_setpoint_active is fixed
            if elapsed == 60:
                assert [
                    client.post_payloads[-1]["properties"]["inputLimit"] for client in clients
                ] == [0, 600, 0]


def _measured_response(
    *,
    pack_input_power: int = 0,
    output_pack_power: int = 0,
) -> dict:
    return {
        "properties": {
            "packInputPower": pack_input_power,
            "outputPackPower": output_pack_power,
            "gridInputPower": pack_input_power,
            "outputHomePower": output_pack_power,
        },
    }


def test_fixed_setpoint_keeps_support_through_soc_rotation_until_fresh_recovery() -> None:
    state = ProxyState(
        device_count=3,
        devices=[DeviceState(electric_level=94, smart_mode=1) for _ in range(3)],
    )
    clients = [FakeDeviceClient() for _ in state.devices]
    cfg = Config(device_ips=["ip1", "ip2", "ip3"])
    payload = {"properties": {"acMode": 1, "inputLimit": 600}}
    start = now()

    def report(elapsed, watts):
        record_get_results(
            state, cfg,
            [_measured_response(pack_input_power=power) if power is not None else {}
             for power in watts],
            current_ts=start + elapsed,
        )

    def command(elapsed, *, repeat=False):
        with patch("zendure_proxy_post_handler.now", return_value=start + elapsed):
            asyncio.run(execute_post(payload, clients, state, cfg, lambda *args: None,
                                     is_repeat=repeat))
        return [dev.latest_power_cmd for dev in state.devices]

    command(0)
    assert command(60) == [600, 0, 0]
    for elapsed in range(61, 122, 10):
        report(elapsed, [500, 0, 0])
    assert command(121, repeat=True) == [600, 100, 0]

    # SoC now favors the previously idle Zendure, but another one stays active as backup.
    state.devices[0].electric_level = 95
    state.devices[1].electric_level = 95
    assert command(122) == [100, 0, 600]
    assert command(132) == [100, 0, 600]
    report(133, [100, 0, 520])
    assert command(133, repeat=True) == [80, 0, 600]

    # One good sample is insufficient, and an invalid report interrupts recovery.
    report(143, [80, 0, 598])
    assert command(143, repeat=True) == [25, 0, 600]
    report(153, [25, 0, None])
    assert power_control_repeat_payload(state, cfg, start + 153) is None
    assert command(153) == [25, 0, 600]
    report(163, [25, 0, 599])
    assert power_control_repeat_payload(state, cfg, start + 163) is None
    report(173, [25, 0, 599])
    assert power_control_repeat_payload(state, cfg, start + 173) == payload
    assert command(173, repeat=True) == [0, 0, 600]
    assert state.fixed_setpoint_support_watts == 0


def test_fixed_setpoint_support_uses_eligible_device_and_resets_on_direction_change() -> None:
    start = now()
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(electric_level=94, latest_power_cmd=600),
            DeviceState(electric_level=95, latest_power_cmd=100, excluded_since_ts=start - 1),
            DeviceState(electric_level=95, configured_charge_max_watts=85),
        ],
        devices_active_idx=[0, 1],
        device_active_count=2,
        latest_power_cmd=600,
        ac_mode=1,
        fixed_setpoint_active=True,
        fixed_setpoint_primary=0,
        fixed_setpoint_support_watts=100,
        round_setpoint_since_ts=start - 120,
    )
    clients = [FakeDeviceClient() for _ in state.devices]
    cfg = Config(device_ips=["ip1", "ip2", "ip3"])
    payload = {"properties": {"acMode": 1, "inputLimit": 600}}
    state.last_post_payload = payload

    assert power_control_repeat_payload(state, cfg, start) == payload
    with patch("zendure_proxy_post_handler.now", return_value=start):
        asyncio.run(execute_post(payload, clients, state, cfg, lambda *args: None,
                                 is_repeat=True))
    assert clients[1].post_payloads == []
    assert state.devices_active_idx == [0, 2]
    assert state.devices[2].latest_power_cmd == 85

    with patch("zendure_proxy_post_handler.now", return_value=start + 1):
        asyncio.run(execute_post(
            {"properties": {"acMode": 2, "outputLimit": 600}},
            clients, state, cfg, lambda *args: None,
        ))
    assert not state.fixed_setpoint_active
    assert state.fixed_setpoint_primary is None
    assert state.fixed_setpoint_support_watts == 0


def test_held_shortfall_rechecks_only_usable_helper_capacity() -> None:
    start = now()
    primary = DeviceState(
        electric_level=49,
        latest_power_cmd=500,
        power_shortfall_since_ts=start - 60,
        power_shortfall_sample_ts=start,
        power_shortfall_measured_watts=400,
    )
    helper = DeviceState(electric_level=50, excluded_since_ts=start - 1)
    state = ProxyState(
        device_count=2, devices=[primary, helper], ac_mode=1,
        latest_power_cmd=500, round_setpoint_since_ts=start - 60,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient()]
    cfg = Config(device_ips=["ip1", "ip2"])
    payload = {"properties": {"acMode": 1, "inputLimit": 500}}
    state.last_post_payload = payload

    def command():
        with patch("zendure_proxy_post_handler.now", return_value=start):
            asyncio.run(execute_post(payload, clients, state, cfg, lambda *args: None,
                                     is_repeat=True))
        return [device.latest_power_cmd for device in state.devices]

    assert command() == [500, 0]
    assert power_control_repeat_payload(state, cfg, start) is None

    helper.excluded_since_ts = 0
    helper.soc_limit = 1
    assert power_control_repeat_payload(state, cfg, start) is None

    helper.soc_limit = 0
    helper.configured_charge_max_watts = 4
    assert power_control_repeat_payload(state, cfg, start) is None

    helper.configured_charge_max_watts = 60
    assert power_control_repeat_payload(state, cfg, start) == payload
    assert command() == [500, 60]
    assert power_control_repeat_payload(state, cfg, start) is None

    helper.configured_charge_max_watts = 100
    assert power_control_repeat_payload(state, cfg, start) == payload
    assert command() == [500, 100]
    helper.configured_charge_max_watts = 300
    assert power_control_repeat_payload(state, cfg, start) is None

    helper.soc_limit = 1
    assert power_control_repeat_payload(state, cfg, start) == payload
    assert command() == [500, 0]
    assert power_control_repeat_payload(state, cfg, start) is None


def test_shortfall_residual_below_five_watts_only_uses_running_helpers() -> None:
    start = now()
    for residual, running in [(1, False), (4, False), (4, True), (5, False)]:
        primary = DeviceState(
            electric_level=40,
            latest_power_cmd=700,
            power_shortfall_since_ts=start - 60,
            power_shortfall_sample_ts=start,
            power_shortfall_measured_watts=100 - residual,
        )
        state = ProxyState(
            device_count=3,
            devices=[
                primary,
                DeviceState(
                    electric_level=50, configured_charge_max_watts=600,
                    latest_power_cmd=600 if running else 0,
                ),
                DeviceState(
                    electric_level=60, configured_charge_max_watts=residual,
                    latest_power_cmd=residual if running else 0,
                ),
            ],
            ac_mode=1, latest_power_cmd=700, round_setpoint_since_ts=start - 60,
        )
        clients = [FakeDeviceClient() for _ in state.devices]
        cfg = Config(device_ips=["ip1", "ip2", "ip3"])
        payload = {"properties": {"acMode": 1, "inputLimit": 700}}
        state.last_post_payload = payload
        with patch("zendure_proxy_post_handler.now", return_value=start):
            asyncio.run(execute_post(payload, clients, state, cfg, lambda *args: None,
                                     is_repeat=True))
        assert [dev.latest_power_cmd for dev in state.devices] == [
            700, 600, residual if running or residual >= 5 else 0,
        ]
        assert power_control_repeat_payload(state, cfg, start) is None


def test_starting_power_near_capacity_does_not_wake_an_extra_device() -> None:
    start = now()
    for watts, cap, fixed in [(601, 600, False), (604, 600, False), (605, 600, False),
                              (600, 596, True), (600, 595, True)]:
        state = ProxyState(
            device_count=2,
            devices=[
                DeviceState(electric_level=50, configured_charge_max_watts=cap, smart_mode=1),
                DeviceState(electric_level=51, configured_charge_max_watts=cap, smart_mode=1),
            ],
            latest_power_cmd=watts if fixed else 0,
            round_setpoint_since_ts=start - 60 if fixed else None,
        )
        clients = [FakeDeviceClient() for _ in state.devices]
        cfg = Config(device_ips=["ip1", "ip2"])
        with patch("zendure_proxy_post_handler.now", return_value=start):
            asyncio.run(execute_post(
                {"properties": {"acMode": 1, "inputLimit": watts}},
                clients, state, cfg, lambda *args: None,
            ))
        assert state.fixed_setpoint_active is fixed
        powers = [device.latest_power_cmd for device in state.devices]
        if watts - cap < 5:
            assert powers == [cap, 0]
        else:
            assert all(powers) and sum(powers) >= watts - 1


def test_single_device_switch_transition_uses_node_red_windows() -> None:
    state = ProxyState(
        device_count=2,
        devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
        forced_dual_transition_start_ts=100.0,
        forced_dual_transition_original_device=0,
        single_mode_active_device=1,
    )

    assert apply_transition([0, 1000], state, 110.0, 40) == [950, 50]
    assert apply_transition([0, 1000], state, 125.0, 40) == [750, 250]
    assert apply_transition([0, 1000], state, 130.0, 40) == [500, 500]
    assert apply_transition([0, 1000], state, 135.0, 40) == [250, 750]
    assert apply_transition([0, 1000], state, 141.0, 40) == [0, 1000]
    assert state.forced_dual_transition_start_ts == 0.0


def test_single_to_dual_transition_uses_node_red_windows() -> None:
    state = ProxyState(
        device_count=2,
        devices=[DeviceState(ip="ip1"), DeviceState(ip="ip2")],
        single_to_dual_transition_start_ts=100.0,
        single_to_dual_transition_original_device=0,
    )

    assert apply_transition([500, 500], state, 110.0, 40) == [950, 50]
    assert apply_transition([500, 500], state, 131.0, 40) == [750, 250]


def test_low_soc_boundary_uses_ten_percent_floor_when_device_min_soc_is_lower() -> None:
    state = ProxyState(
        device_count=1,
        devices=[DeviceState(ip="ip1", electric_level=7)],
        min_soc=50,
    )

    assert effective_min_soc_pct(state) == 10.0
    assert soc_boundary_lockstep_active(state, [0])


def test_three_device_active_selection_keeps_previous_when_soc_diff_is_small() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=50),
            DeviceState(ip="ip2", sn="SN2", electric_level=52),
            DeviceState(ip="ip3", sn="SN3", electric_level=53),
        ],
        device_active_count=2,
        devices_active_idx=[0, 1],
        max_power_in=800,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 1000}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.devices_active_idx == [0, 1]


def test_three_device_high_soc_holds_high_device_at_zero_until_capacity_requires_it() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=91),
            DeviceState(ip="ip2", sn="SN2", electric_level=70),
            DeviceState(ip="ip3", sn="SN3", electric_level=70),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        max_power_in=800,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 1500}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [1, 2]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        750,
        750,
    ]


def test_three_device_high_soc_uses_high_device_when_other_devices_are_full() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=91),
            DeviceState(ip="ip2", sn="SN2", electric_level=70),
            DeviceState(ip="ip3", sn="SN3", electric_level=70),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        max_power_in=800,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 1700}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 3
    assert state.devices_active_idx == [1, 2, 0]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        131,
        785,
        784,
    ]


def test_three_device_high_soc_waits_before_compensating_charge_shortfall() -> None:
    previous_ts = now() - 20
    fresh_get_ts = now() - 10
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(
                ip="ip1",
                sn="SN1",
                electric_level=91,
                latest_power_cmd=0,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=0),
            ),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=70,
                latest_power_cmd=425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=50),
            ),
            DeviceState(
                ip="ip3",
                sn="SN3",
                electric_level=70,
                latest_power_cmd=425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=425),
            ),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        max_power_in=800,
        latest_power_message_ts=previous_ts,
        latest_power_cmd=850,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    cfg = Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5)
    record_get_results(state, cfg, [dev.last_response for dev in state.devices], current_ts=fresh_get_ts)
    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 850}},
            clients,
            state,
            cfg,
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [1, 2]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        425,
        425,
    ]


def test_three_device_low_soc_discharge_does_not_use_measured_output_shortfall() -> None:
    previous_ts = now() - 20
    fresh_get_ts = now() - 10
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(
                ip="ip1",
                sn="SN1",
                electric_level=9,
                latest_power_cmd=0,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(output_pack_power=0),
            ),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=35,
                latest_power_cmd=-425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(output_pack_power=50),
            ),
            DeviceState(
                ip="ip3",
                sn="SN3",
                electric_level=35,
                latest_power_cmd=-425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(output_pack_power=425),
            ),
        ],
        device_active_count=1,
        devices_active_idx=[0],
        max_power_out=800,
        min_soc=100,
        latest_power_message_ts=previous_ts,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 2, "outputLimit": 850}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [1, 2]
    assert [client.post_payloads[0]["properties"]["outputLimit"] for client in clients] == [
        0,
        425,
        425,
    ]


def test_three_device_low_soc_charge_holds_one_percent_higher_device_at_zero() -> None:
    previous_ts = now() - 20
    fresh_get_ts = now() - 10
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(
                ip="ip1",
                sn="SN1",
                electric_level=8,
                latest_power_cmd=425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=50),
            ),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=8,
                latest_power_cmd=425,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=425),
            ),
            DeviceState(ip="ip3", sn="SN3", electric_level=9),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        max_power_in=800,
        min_soc=100,
        latest_power_message_ts=previous_ts,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 850}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [0, 1]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        425,
        425,
        0,
    ]


def test_three_device_low_soc_small_charge_rotates_between_equal_low_devices() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=8),
            DeviceState(ip="ip2", sn="SN2", electric_level=8),
            DeviceState(ip="ip3", sn="SN3", electric_level=10),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        max_power_in=800,
        min_soc=100,
    )
    cfg = Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5)

    first_clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]
    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 50}},
            first_clients,
            state,
            cfg,
            lambda *args, **kwargs: None,
        )
    )

    second_clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]
    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 50}},
            second_clients,
            state,
            cfg,
            lambda *args, **kwargs: None,
        )
    )

    assert [
        client.post_payloads[0]["properties"]["inputLimit"]
        for client in first_clients
    ] == [50, 0, 0]
    assert [
        client.post_payloads[0]["properties"]["inputLimit"]
        for client in second_clients
    ] == [0, 50, 0]


def test_three_device_low_soc_small_charge_skips_device_above_min_soc() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=15),
            DeviceState(ip="ip2", sn="SN2", electric_level=6),
            DeviceState(ip="ip3", sn="SN3", electric_level=7),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        max_power_in=800,
        min_soc=100,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 50}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 1
    assert state.devices_active_idx == [1]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        50,
        0,
    ]


def test_three_device_low_soc_charge_spread_above_one_percent_uses_lowest_only() -> None:
    previous_ts = now() - 20
    fresh_get_ts = now() - 10
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(
                ip="ip1",
                sn="SN1",
                electric_level=4,
                latest_power_cmd=150,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=50),
            ),
            DeviceState(ip="ip2", sn="SN2", electric_level=8),
            DeviceState(ip="ip3", sn="SN3", electric_level=9),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        max_power_in=800,
        min_soc=100,
        latest_power_message_ts=previous_ts,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 150}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 1
    assert state.devices_active_idx == [0]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        150,
        0,
        0,
    ]


def test_three_device_high_soc_low_power_adds_device_after_measured_shortfall() -> None:
    previous_ts = now() - 65
    fresh_get_ts = previous_ts + 1
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=91),
            DeviceState(
                ip="ip2",
                sn="SN2",
                electric_level=70,
                latest_power_cmd=150,
                last_successful_get_ts=fresh_get_ts,
                last_response=_measured_response(pack_input_power=50),
            ),
            DeviceState(ip="ip3", sn="SN3", electric_level=71),
        ],
        device_active_count=1,
        devices_active_idx=[1],
        single_mode_active_device=1,
        max_power_in=800,
        latest_power_message_ts=previous_ts,
        latest_power_cmd=150,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    cfg = Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5)
    reports = [
        _measured_response(),
        _measured_response(pack_input_power=50),
        _measured_response(),
    ]
    for elapsed in range(0, 61, 10):
        record_get_results(state, cfg, reports, current_ts=fresh_get_ts + elapsed)
    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 150}},
            clients,
            state,
            cfg,
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [1, 2]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        150,
        100,
    ]


def test_three_device_high_soc_low_power_uses_one_device() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=91),
            DeviceState(ip="ip2", sn="SN2", electric_level=70),
            DeviceState(ip="ip3", sn="SN3", electric_level=71),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        single_mode_active_device=2,
        max_power_in=800,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 150}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 1
    assert state.devices_active_idx == [1]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        150,
        0,
    ]


def test_three_device_high_soc_mid_power_uses_two_devices_above_minimum() -> None:
    state = ProxyState(
        device_count=3,
        devices=[
            DeviceState(ip="ip1", sn="SN1", electric_level=91),
            DeviceState(ip="ip2", sn="SN2", electric_level=70),
            DeviceState(ip="ip3", sn="SN3", electric_level=71),
        ],
        device_active_count=3,
        devices_active_idx=[0, 1, 2],
        single_mode_active_device=2,
        max_power_in=800,
    )
    clients = [FakeDeviceClient(), FakeDeviceClient(), FakeDeviceClient()]

    asyncio.run(
        execute_post(
            {"properties": {"acMode": 1, "inputLimit": 250}},
            clients,
            state,
            Config(device_ips=["ip1", "ip2", "ip3"], device_change_diff=5),
            lambda *args, **kwargs: None,
        )
    )

    assert state.device_active_count == 2
    assert state.devices_active_idx == [1, 2]
    assert [client.post_payloads[0]["properties"]["inputLimit"] for client in clients] == [
        0,
        133,
        117,
    ]
