from __future__ import annotations

from zendure_proxy_config import Config
from zendure_proxy_get_handler import _update_device_state, build_combined_response, cached_get_response
from zendure_proxy_ha_sensors import build_proxy_ha_sensors
from zendure_proxy_power import now
from zendure_proxy_state import DeviceState, ProxyState

from conftest import device_response
from node_red_expected import (
    THREE_DEVICE_ELECTRIC_LEVEL_RAW_AVERAGE,
    TWO_DEVICE_AGGREGATES,
)


def _state_for(results: list[dict], active_idx: list[int] | None = None) -> ProxyState:
    state = ProxyState(
        device_count=len(results),
        devices=[
            DeviceState(ip=f"ip{idx + 1}", sn=result["sn"])
            for idx, result in enumerate(results)
        ],
    )
    state.devices_active_idx = active_idx or list(range(len(results)))
    state.device_active_count = len(state.devices_active_idx)
    for idx, result in enumerate(results):
        _update_device_state(idx, result, state)
    return state


def test_sent_power_zero_is_distinct_from_device_reported_limit() -> None:
    report = device_response(1, "SN1", properties={"acMode": 1, "inputLimit": 600})
    state = _state_for([report])
    cfg = Config(device_ips=["ip1"])
    sent = "sensor.zendure_1_vermogensopdracht_verstuurd"
    reported = "sensor.zendure_1_vermogenslimiet_gerapporteerd"
    initial = build_combined_response([report], state, cfg)
    assert initial["properties"]["latestPowerCmd_1"] == 600
    sensors = build_proxy_ha_sensors(initial)
    assert sensors[sent][0] == "unknown"
    assert sensors[reported][0] == 600

    state.latest_power_message_ts = now()
    state.devices[0].has_power_allocation = True
    planned = build_combined_response([report], state, cfg)
    assert planned["properties"]["latestPowerCmd"] == 0
    assert planned["properties"]["latestPowerCmd_1"] == 0
    assert build_proxy_ha_sensors(planned)[sent][0] == "unknown"

    state.last_get_response = planned
    state.latest_get_ts = state.latest_power_message_ts
    state.devices[0].last_successful_get_ts = state.latest_get_ts
    state.devices[0].record_sent_power_command(0)
    cached = cached_get_response(state, cfg, reason="rate_limited")
    sensors = build_proxy_ha_sensors(cached)
    assert sensors[sent][0] == 0
    assert sensors[reported][0] == 600
    assert cached["properties"]["inputLimit_1"] == 600


def test_missing_device_report_is_distinct_from_reported_idle() -> None:
    report = device_response(1, "SN1", properties={"acMode": 0})
    state = _state_for([report])
    state.devices.append(DeviceState(ip="ip2"))
    state.device_count = 2
    response = build_combined_response([report, None], state, Config(device_ips=["ip1", "ip2"]))
    assert response["properties"]["reportedPowerLimit_1"] == 0
    assert response["properties"]["reportedPowerLimit_2"] == "unavailable"
    sensors = build_proxy_ha_sensors(response)
    assert sensors["sensor.zendure_2_vermogenslimiet_gerapporteerd"][0] == "unavailable"


def test_combined_response_uses_node_red_aggregate_rules_for_two_devices() -> None:
    results = [
        device_response(
            1,
            "SN1",
            properties={
                "BatVolt": 5200,
                "remainOutTime": 100,
                "hyperTmp": 2741,
                "socStatus": 0,
                "gridReverse": 0,
                "pass": 1,
                "batCalTime": 123,
                "pvStatus": 0,
                "acStatus": 1,
                "dcStatus": 0,
            },
        ),
        device_response(
            2,
            "SN2",
            properties={
                "BatVolt": 5300,
                "remainOutTime": 200,
                "hyperTmp": 2761,
                "socStatus": 1,
                "gridReverse": 2,
                "pass": 2,
                "batCalTime": 124,
                "pvStatus": 2,
                "acStatus": 0,
                "dcStatus": 3,
            },
        ),
    ]
    response = build_combined_response(
        results,
        _state_for(results),
        Config(device_ips=["ip1", "ip2"], solar_power_info=True),
    )

    assert response["sn"] == "2x Zendure via PROXY"
    assert response["sn_1"] == "SN1"
    assert response["sn_2"] == "SN2"
    assert response["sn_3"] == ""
    assert response["product"] == "Product 1"
    assert response["product_1"] == "Product 1"
    assert response["product_2"] == "Product 2"
    assert response["product_3"] == ""
    assert len(response["packData"]) == 2
    assert "timestamp" in response
    assert "proxyVersion" in response

    for key, value in TWO_DEVICE_AGGREGATES.items():
        assert response["properties"][key] == value

    for key in (
        "latestPowerCmd_1",
        "latestPowerCmd_2",
        "socLimit_1",
        "socLimit_2",
        "gridOffMode_1",
        "gridOffMode_2",
        "ipAddress_1",
        "ipAddress_2",
        "outputPackPower_1",
        "packInputPower_1",
        "gridInputPower_1",
        "outputHomePower_1",
    ):
        assert key in response["properties"]


def test_three_device_electric_level_reports_raw_device_soc_values() -> None:
    results = [
        device_response(1, "SN1", properties={"electricLevel": 8, "socLimit": 2}),
        device_response(2, "SN2", properties={"electricLevel": 9, "socLimit": 2}),
        device_response(3, "SN3", properties={"electricLevel": 11, "socLimit": 0}),
    ]

    response = build_combined_response(
        results,
        _state_for(results),
        Config(device_ips=["ip1", "ip2", "ip3"]),
    )

    assert response["properties"]["electricLevel"] == THREE_DEVICE_ELECTRIC_LEVEL_RAW_AVERAGE
    assert response["properties"]["electricLevel_1"] == 8
    assert response["properties"]["electricLevel_2"] == 9
    assert response["properties"]["electricLevel_3"] == 11


def test_smart_mode_uses_max_when_a_device_is_in_proxy_standby() -> None:
    results = [
        device_response(1, "SN1", properties={"smartMode": 1}),
        device_response(2, "SN2", properties={"smartMode": 0}),
        device_response(3, "SN3", properties={"smartMode": 1}),
    ]
    state = _state_for(results, active_idx=[0, 2])
    state.devices[1].standby_device = True

    response = build_combined_response(
        results,
        state,
        Config(device_ips=["ip1", "ip2", "ip3"]),
    )

    assert response["properties"]["smartMode"] == 1


def test_smart_mode_uses_max_during_single_to_dual_transition_window() -> None:
    results = [
        device_response(1, "SN1", properties={"smartMode": 1}),
        device_response(2, "SN2", properties={"smartMode": 0}),
    ]
    state = _state_for(results, active_idx=[0, 1])
    state.device_active_count = 2
    state.single_to_dual_transition_start_ts = now()

    response = build_combined_response(
        results,
        state,
        Config(device_ips=["ip1", "ip2"]),
    )

    assert response["properties"]["smartMode"] == 1


def test_two_device_dual_mode_reports_both_active_even_with_one_zero_command() -> None:
    results = [
        device_response(1, "SN1"),
        device_response(2, "SN2"),
    ]
    state = _state_for(results, active_idx=[0, 1])
    state.device_active_count = 2
    state.latest_power_cmd = 500
    state.devices[0].latest_power_cmd = 500
    state.devices[1].latest_power_cmd = 0

    response = build_combined_response(
        results,
        state,
        Config(device_ips=["ip1", "ip2"]),
    )

    assert response["properties"]["activeDevice"] == 3


def test_three_device_grid_off_mode_matches_node_red_two_eco_devices() -> None:
    results = [
        device_response(1, "SN1", properties={"gridOffMode": 1}),
        device_response(2, "SN2", properties={"gridOffMode": 1}),
        device_response(3, "SN3", properties={"gridOffMode": 2}),
    ]

    response = build_combined_response(
        results,
        _state_for(results),
        Config(device_ips=["ip1", "ip2", "ip3"]),
    )

    assert response["properties"]["gridOffMode"] == 1
    assert response["properties"]["gridOffMode_1"] == 1
    assert response["properties"]["gridOffMode_2"] == 1
    assert response["properties"]["gridOffMode_3"] == 2


def test_absent_devices_use_node_red_unknown_smart_mode_value() -> None:
    results = [device_response(1, "SN1", properties={"smartMode": 1})]

    response = build_combined_response(
        results,
        _state_for(results),
        Config(device_ips=["ip1"]),
    )

    assert response["properties"]["smartMode_1"] == 1
    assert response["properties"]["smartMode_2"] == -1
    assert response["properties"]["smartMode_3"] == -1


def test_ten_device_combined_response_and_proxy_sensors_use_ten_bit_masks() -> None:
    results = [
        device_response(idx, f"SN{idx}", properties={"inputLimit": 100})
        for idx in range(1, 11)
    ]
    state = _state_for(results, active_idx=list(range(10)))
    state.device_active_count = 10
    state.latest_power_cmd = 1000
    for dev in state.devices:
        dev.latest_power_cmd = 100
    state.devices[9].configured_charge_max_watts = 500

    response = build_combined_response(
        results,
        state,
        Config(device_ips=[f"ip{idx}" for idx in range(1, 11)]),
    )
    sensors = build_proxy_ha_sensors(response)

    assert response["sn"] == "10x Zendure via PROXY"
    assert response["sn_10"] == "SN10"
    assert response["properties"]["activeDevice"] == 1023
    assert response["properties"]["latestPowerCmd_10"] == 100
    assert response["properties"]["effectiveChargeMax_10"] == 500
    assert sensors["sensor.zendure_10_health"][0] == "Healthy"
    assert sensors["sensor.zendure_actief_device"][0] == "Alle"


def test_anti_pingpong_metadata_reports_net_and_device_power() -> None:
    results = [
        device_response(1, "SN1", properties={"acMode": 1, "inputLimit": 540}),
        device_response(2, "SN2", properties={"acMode": 2, "outputLimit": 40}),
    ]
    state = _state_for(results, active_idx=[0])
    state.anti_pingpong_active = True
    state.anti_pingpong_service_idx = [0]
    state.anti_pingpong_reserve_idx = [1]
    state.anti_pingpong_paused_idx = [1]
    state.anti_pingpong_reserve_power_watts = 40
    state.anti_pingpong_grid_power_entity_resolved = "sensor.homewizard_p1_vermogen"
    state.anti_pingpong_grid_power_entity_source = "sensor.homewizard_p1_vermogen"
    state.anti_pingpong_smart_gain_kwh = 0.001
    state.anti_pingpong_smart_loss_kwh = 0.0002
    state.anti_pingpong_smart_net_eur = 0.00024
    state.input_limit = 500
    state.input_limit_effective = 500
    state.latest_power_cmd = 500
    state.devices[0].latest_power_cmd = 540
    state.devices[1].latest_power_cmd = -40

    response = build_combined_response(
        results,
        state,
        Config(
            device_ips=["ip1", "ip2"],
            anti_pingpong_enable=True,
            anti_pingpong_activation_mode="smart",
        ),
    )

    props = response["properties"]
    assert props["inputLimit"] == 500
    assert props["outputLimit"] == 0
    assert props["latestPowerCmd_1"] == 540
    assert props["latestPowerCmd_2"] == -40
    assert props["antiPingpongActive"] == 1
    assert props["antiPingpongReserveDevice"] == 2
    assert props["antiPingpongDelayedDevice"] == 2
    assert props["antiPingpongModeSwitchDelaySeconds"] == 30
    assert props["antiPingpongModeSwitchDominanceWindowSeconds"] == 120
    assert props["antiPingpongGridPowerEntity"] == "sensor.homewizard_p1_vermogen"
    assert props["antiPingpongSmartGainKwh"] == 0.001
    assert props["antiPingpongSmartLossKwh"] == 0.0002
    assert props["antiPingpongSmartNetEur"] == 0.00024


def test_relay_saver_metadata_reports_effective_min_power() -> None:
    results = [
        device_response(
            1,
            "SN1",
            properties={"chargeMaxLimit": 1200, "inverseMaxPower": 1200},
        ),
    ]
    response = build_combined_response(
        results,
        _state_for(results),
        Config(device_ips=["ip1"], relay_saver_enable=True),
    )

    assert response["properties"]["relaySaverMinPower"] == 80
