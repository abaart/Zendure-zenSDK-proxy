"""
GET handler: fetch data from all devices in parallel, update shared state,
build the merged single-device response that Home Assistant sees.

Equivalent to the Node-RED 'GET Response handling' function node.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any, Callable, Optional

from zendure_proxy_anti_pingpong import maximum_control_power_watts
from zendure_proxy_config import Config
from zendure_proxy_device_client import DeviceClient
from zendure_proxy_health import (
    cache_is_usable,
    device_cache_is_usable,
    eligible_device_indices,
    record_get_results,
    response_with_proxy_health,
)
from zendure_proxy_power import PROXY_VERSION, epoch, now
from zendure_proxy_state import ProxyState


# Completion stamps stay attached to the request even when a later round
# collects the reply.
DeviceReport = tuple[Optional[dict], float, float, float]


class UpstreamReportUnavailable(RuntimeError):
    """The devices did not provide a usable report."""


class UpstreamReportPending(UpstreamReportUnavailable):
    """The report deadline passed without a usable device sample."""


async def _fetch_device_report(client: DeviceClient, logger: Callable) -> DeviceReport:
    started = now()
    try:
        data = await client.get()
    except Exception as exc:
        logger(f"Device GET failed: {exc}", level="WARNING")
        data = None
    return data, started, now(), time.time()


async def execute_get(
    clients: list[DeviceClient],
    state: ProxyState,
    cfg: Config,
    logger: Callable,
    metrics=None,
    *,
    pending: dict[int, asyncio.Task[DeviceReport]] | None = None,
) -> dict:
    """Collect a bounded report and leave slow device requests available to later rounds."""
    requests = {} if pending is None else pending
    loop = asyncio.get_running_loop()
    deadline = loop.time() + cfg.ha_get_response_timeout
    started_slots = set()
    wait_for = []
    for idx, client in enumerate(clients):
        existing = requests.get(idx)
        if existing is not None and existing.done():
            data, _, completed, _ = existing.result()
            if data is not None and now() - completed > cfg.get_cache_max_age:
                requests.pop(idx)
        if idx not in requests:
            task = asyncio.create_task(_fetch_device_report(client, logger))
            requests[idx] = task
            wait_for.append(task)
            started_slots.add(idx)

    try:
        if wait_for:
            state.last_upstream_get_ts = now()
            # Leave half the HA deadline for queueing and response overhead.
            await asyncio.wait(wait_for, timeout=cfg.ha_get_response_timeout / 2)
        reports = {}

        def collect_finished() -> bool:
            for idx, task in tuple(requests.items()):
                if task.done():
                    reports[idx] = requests.pop(idx).result()
            ts = now()
            return any(
                data is not None and (
                    idx in started_slots or ts - completed <= cfg.get_cache_max_age
                )
                for idx, (data, _, completed, _) in reports.items()
            )

        has_fresh = collect_finished()
        # A cold start or an expired cache cannot return an early partial
        # report. Allow slow slots the remaining HA budget for the first sample.
        while requests and not has_fresh and not cache_is_usable(state, cfg):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            await asyncio.wait(
                requests.values(), timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
            )
            has_fresh = collect_finished()

        response_ts = now()
        results = [
            report[0] if (report := reports.get(idx)) and (
                idx in started_slots or response_ts - report[2] <= cfg.get_cache_max_age
            ) else None
            for idx in range(len(clients))
        ]
        record_get_results(
            state, cfg, results, current_ts=response_ts,
            samples={idx: report[1:] for idx, report in reports.items()},
            pending_slots=set(requests),
        )
        _record_relay_measurements(results, metrics)

        for idx, result in enumerate(results):
            if result is None and idx not in requests and idx < len(state.counter_missing):
                state.counter_missing[idx] += 1
        _record_last_known_fallbacks(results, state, cfg, response_ts, metrics)

        if not any(result is not None for result in results):
            reason = "upstream_pending" if requests else "upstream_partial"
            cached = cached_get_response(
                state, cfg, reason=reason, current_ts=response_ts,
                refresh_in_progress=bool(requests), pending_slots=set(requests),
            )
            if cached is not None:
                return cached
            if requests:
                raise UpstreamReportPending("No usable GET response before the upstream report deadline")
            raise UpstreamReportUnavailable("Devices unreachable and no cached response available")

        for idx, data in enumerate(results):
            if data is not None:
                _update_device_state(idx, data, state)
        _recalculate_aggregate_device_limits(state, cfg, current_ts=response_ts)

        reason = "upstream_partial" if any(result is None for result in results) else "fresh"
        state.latest_get_ts = max(
            reports[idx][2] for idx, result in enumerate(results) if result is not None
        )
        response = build_combined_response(
            results, state, cfg, reason=reason, current_ts=response_ts,
            pending_slots=set(requests),
        )
        state.last_get_response = response
        return response
    finally:
        if pending is None and requests:
            for task in requests.values():
                task.cancel()
            await asyncio.gather(*requests.values(), return_exceptions=True)


def cached_get_response(
    state: ProxyState,
    cfg: Config,
    *,
    reason: str,
    refresh_in_progress: bool = False,
    pending_slots: set[int] | None = None,
    current_ts: float | None = None,
) -> dict | None:
    ts = now() if current_ts is None else current_ts
    if not cache_is_usable(state, cfg, current_ts=ts):
        return None
    response = state.last_get_response or {}
    if any(
        dev.last_response and not device_cache_is_usable(dev, cfg, current_ts=ts)
        for dev in state.devices
    ):
        response = build_combined_response([], state, cfg, reason=reason, current_ts=ts)
    return response_with_proxy_health(
        response, state, cfg, served_from_cache=True, reason=reason,
        refresh_in_progress=refresh_in_progress, current_ts=ts, pending_slots=pending_slots,
    )


# ── State update ───────────────────────────────────────────────────────────────

def _update_device_state(idx: int, data: dict, state: ProxyState) -> None:
    """Persist per-device values from a fresh GET response into ProxyState."""
    props = data.get("properties", {})
    dev = state.devices[idx]
    dev.last_response = data
    dev.electric_level = props.get("electricLevel", dev.electric_level)
    dev.soc_status = props.get("socStatus", 0)
    dev.smart_mode = props.get("smartMode", dev.smart_mode)
    dev.soc_limit = props.get("socLimit", 0)
    dev.charge_max_limit = props.get("chargeMaxLimit", dev.charge_max_limit)
    dev.inverse_max_power = props.get("inverseMaxPower", dev.inverse_max_power)
    dev.gridoff_mode = props.get("gridOffMode", dev.gridoff_mode)
    ac_mode = _int(props.get("acMode", 0))
    if ac_mode in (1, 2) and dev.latest_ac_mode_cmd == 0:
        dev.latest_ac_mode_cmd = ac_mode
    if data.get("sn"):
        dev.sn = data["sn"]


def _record_relay_measurements(results: list[Optional[dict]], metrics) -> None:
    recorder = getattr(metrics, "record_device_relay_measurement", None)
    if recorder is None:
        return
    for idx, data in enumerate(results):
        if data is None:
            continue
        props = data.get("properties", {})
        active = (
            _int(props.get("outputPackPower", 0)) > 0
            or _int(props.get("packInputPower", 0)) > 0
        )
        recorder(idx, active)


def _record_last_known_fallbacks(
    results: list[Optional[dict]], state: ProxyState, cfg: Config, current_ts: float, metrics
) -> None:
    recorder = getattr(metrics, "record_device_get_last_known_fallback", None)
    if recorder is None:
        return
    for idx, data in enumerate(results):
        if data is not None:
            continue
        if idx < len(state.devices) and device_cache_is_usable(
            state.devices[idx], cfg, current_ts=current_ts
        ):
            recorder(idx)


def _recalculate_aggregate_device_limits(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float,
) -> None:
    eligible = eligible_device_indices(state, cfg, current_ts=current_ts)
    if not eligible:
        return
    devs = [state.devices[idx] for idx in eligible]
    mins = []
    sets = []
    for idx in eligible:
        props = (state.devices[idx].last_response or {}).get("properties", {})
        mins.append(props.get("minSoc", state.min_soc))
        sets.append(props.get("socSet", state.soc_set))
    if mins:
        state.min_soc = max(mins)
    if sets:
        state.soc_set = min(sets)
    chg = [dev.effective_charge_max_watts for dev in devs if dev.effective_charge_max_watts > 0]
    if chg:
        state.max_power_in = max(chg)
    inv = [
        dev.effective_discharge_max_watts
        for dev in devs
        if dev.effective_discharge_max_watts > 0
    ]
    if inv:
        state.max_power_out = max(inv)


# ── Response builder ───────────────────────────────────────────────────────────

def build_combined_response(
    results: list[Optional[dict]],
    state: ProxyState,
    cfg: Config,
    *,
    reason: str = "fresh",
    current_ts: float | None = None,
    pending_slots: set[int] | None = None,
) -> dict:
    """
    Merge N device responses into a single JSON object that looks like one
    Zendure device to Home Assistant / Gielz automation.
    """
    slot_count = state.device_count
    devs = state.devices
    current_ts = now() if current_ts is None else current_ts
    included = [
        idx for idx in eligible_device_indices(state, cfg, current_ts=current_ts)
        if (idx < len(results) and results[idx] is not None)
        or device_cache_is_usable(devs[idx], cfg, current_ts=current_ts)
    ]
    sources = [
        _slot_response(i, results, state, cfg, current_ts) for i in range(slot_count)
    ]

    def _prop(i: int, key: str, default: Any = 0) -> Any:
        return sources[i].get("properties", {}).get(key, default)

    def _sum(key: str) -> int:
        return sum(_int(_prop(i, key, 0)) for i in included)

    def _has_all(key: str) -> bool:
        return bool(included) and all(
            key in sources[i].get("properties", {}) for i in included
        )

    def _avg_int(key: str, default: int = 0) -> int:
        if not included:
            return default
        return math.floor(sum(_int(_prop(i, key, default)) for i in included) / len(included))

    first_idx = included[0] if included else (0 if sources else -1)
    first_source = sources[first_idx] if first_idx >= 0 else {}

    resp: dict = {
        "sn": f"{len(included)}x Zendure via PROXY",
        "product": first_source.get("product", ""),
        "proxyVersion": PROXY_VERSION,
        "timestamp": epoch(),
        "packData": [],
        "packDeviceSlots": [],
        "inverterTemperatureDeviceSlots": [idx + 1 for idx in included],
        "properties": {},
    }
    for idx in included:
        packs = sources[idx].get("packData", [])
        resp["packData"].extend(packs)
        resp["packDeviceSlots"].extend([idx + 1] * len(packs))

    props = resp["properties"]
    props["ts"] = epoch()

    # ── acMode: from active devices; flag inconsistency ────────────────────────
    active_included = [idx for idx in state.devices_active_idx if idx in included]
    ac_modes = [_prop(i, "acMode") for i in active_included]
    props["acMode"] = ac_modes[0] if ac_modes else 0
    if any(result is not None for result in results):
        state.ac_mode_inconsistent = len(set(ac_modes)) > 1

    # ── inputLimit / outputLimit: sum with command-correction ──────────────────
    input_raw = _sum("inputLimit")
    props["inputLimit"] = (
        state.input_limit
        if state.input_limit != state.input_limit_effective
        and input_raw == state.input_limit_effective
        else input_raw
    )

    output_raw = _sum("outputLimit")
    props["outputLimit"] = (
        state.output_limit
        if state.output_limit != state.output_limit_effective
        and output_raw == state.output_limit_effective
        else output_raw
    )
    anti_command_active = bool(
        getattr(state, "anti_pingpong_service_idx", [])
        or getattr(state, "anti_pingpong_reserve_idx", [])
        or getattr(state, "anti_pingpong_paused_idx", [])
    )
    if anti_command_active:
        if state.latest_power_cmd > 0:
            props["inputLimit"] = state.input_limit
            props["outputLimit"] = 0
        elif state.latest_power_cmd < 0:
            props["inputLimit"] = 0
            props["outputLimit"] = state.output_limit

    inv_raw = sum(devs[i].effective_discharge_max_watts for i in included)
    props["inverseMaxPower"] = (
        state.inverse_max_power_cmd
        if state.inverse_max_power_cmd != state.inverse_max_power_effective
        and inv_raw == state.inverse_max_power_effective
        else inv_raw
    )

    chg_raw = sum(devs[i].effective_charge_max_watts for i in included)
    props["chargeMaxLimit"] = (
        state.charge_max_limit_cmd
        if state.charge_max_limit_cmd != state.charge_max_limit_effective
        and chg_raw == state.charge_max_limit_effective
        else chg_raw
    )

    # ── outputPackPower / packInputPower: sum then conflict-resolve ────────────
    pack_out = _sum("outputPackPower")
    pack_in = _sum("packInputPower")
    if pack_in != 0 and pack_out != 0:
        if pack_in > pack_out:
            pack_in -= pack_out
            pack_out = 0
        elif pack_in < pack_out:
            pack_out -= pack_in
            pack_in = 0
        else:
            pack_in = pack_out = 0
    # Ghost-power artefact that appears in idle discharge mode
    if props["acMode"] == 2 and 0 < pack_out < 100:
        pack_out = 0
    props["outputPackPower"] = pack_out
    props["packInputPower"] = pack_in

    # ── gridInputPower / outputHomePower: same conflict-resolution ─────────────
    grid_in = _sum("gridInputPower")
    home_out = _sum("outputHomePower")
    if grid_in != 0 and home_out != 0:
        if grid_in > home_out:
            grid_in -= home_out
            home_out = 0
        elif grid_in < home_out:
            home_out -= grid_in
            grid_in = 0
        else:
            grid_in = home_out = 0
    props["gridInputPower"] = grid_in
    props["outputHomePower"] = home_out

    props["solarInputPower"] = _sum("solarInputPower")
    props["gridOffPower"] = _sum("gridOffPower")

    # ── electricLevel: average raw SoC values from the device reports ─────────
    n = len(included)
    soc = [devs[i].electric_level for i in included]

    if n == 0:
        props["electricLevel"] = 0
    elif n == 1:
        props["electricLevel"] = soc[0]
    else:
        props["electricLevel"] = math.floor(sum(float(value) for value in soc) / n)

    # ── SoC limits ─────────────────────────────────────────────────────────────
    props["minSoc"] = (
        max(_prop(i, "minSoc", 100) for i in included) if included else state.min_soc
    )
    props["socSet"] = (
        min(_prop(i, "socSet", 1000) for i in included) if included else state.soc_set
    )

    sc_vals = [_prop(i, "socLimit", 0) for i in included]
    if all(v == 0 for v in sc_vals):
        props["socLimit"] = 0
    elif all(v == 1 for v in sc_vals):
        props["socLimit"] = 1
    elif all(v == 2 for v in sc_vals):
        props["socLimit"] = 2
    else:
        props["socLimit"] = 0  # mixed → treat as normal

    # ── Scalars ────────────────────────────────────────────────────────────────
    smart_modes = [_int(_prop(i, "smartMode", 0)) for i in included]
    if (
        any(getattr(devs[i], "standby_device", False) for i in included)
        or _transition_recent(state, cfg)
        or state.dualmode_damper_active
        or getattr(state, "anti_pingpong_active", False)
    ):
        props["smartMode"] = max(smart_modes) if smart_modes else 0
    else:
        props["smartMode"] = math.prod(smart_modes) if smart_modes else 0

    props["hyperTmp"] = max((_prop(i, "hyperTmp", 2731) for i in included), default=2731)
    props["BatVolt"] = _avg_int("BatVolt")
    props["remainOutTime"] = _avg_int("remainOutTime")
    props["packNum"] = _sum("packNum")
    props["rssi"] = min((_prop(i, "rssi", 0) for i in included), default=0)
    props["is_error"] = max((_prop(i, "is_error", 0) for i in included), default=0)
    props["socStatus"] = min((_prop(i, "socStatus", 0) for i in included), default=0)

    if _has_all("gridReverse"):
        props["gridReverse"] = _avg_int("gridReverse")
    if _has_all("pass"):
        pass_values = [_prop(i, "pass", 0) for i in included]
        props["pass"] = pass_values[0] if len(set(pass_values)) == 1 else -1

    for key in ("pvStatus", "acStatus", "dcStatus"):
        if _has_all(key):
            props[key] = max(_prop(i, key, 0) for i in included)

    if _has_all("batCalTime"):
        bat_cal_times = [_prop(i, "batCalTime", 0) for i in included]
        props["batCalTime"] = bat_cal_times[0] if len(set(bat_cal_times)) == 1 else -1
        by_slot = {idx: _prop(idx, "batCalTime", 0) for idx in included}
        for i in range(max(slot_count, 3)):
            props[f"batCalTime_{i+1}"] = by_slot.get(i, 0)
    else:
        props["batCalTime"] = 0
        for i in range(max(slot_count, 3)):
            props[f"batCalTime_{i+1}"] = 0

    # ── gridOffMode: majority / priority rule ──────────────────────────────────
    gom = [_prop(i, "gridOffMode", None) for i in included]
    if all(v is not None for v in gom):
        cnt0, cnt1, cnt2 = gom.count(0), gom.count(1), gom.count(2)
        if cnt0 > 0:
            props["gridOffMode"] = 0
        elif cnt1 >= 1 and cnt1 + cnt2 == n:
            props["gridOffMode"] = 1
        elif len(set(gom)) == 1:
            props["gridOffMode"] = gom[0]
        else:
            props["gridOffMode"] = 2
    else:
        props["gridOffMode"] = 2

    # ── Optional solar fields ──────────────────────────────────────────────────
    if cfg.solar_power_info:
        for idx in range(slot_count):
            source = sources[idx].get("properties", {}) if idx in included else {}
            target_base = idx * 6
            for source_idx in range(1, 5):
                target_key = f"solarPower{target_base + source_idx}"
                props[target_key] = source.get(f"solarPower{source_idx}", 0)

    # ── Per-device suffix fields (proxy additions _1 / _2 / _3) ───────────────
    device_power_cmds = []
    for i in range(slot_count):
        s = f"_{i+1}"
        dp = sources[i].get("properties", {})
        dev = devs[i]
        device_power_cmd = 0
        if i in included:
            has_proxy_command = (
                dev.has_power_allocation or dev.latest_power_cmd or dev.last_sent_power_cmd is not None
            )
            device_power_cmd = dev.latest_power_cmd if has_proxy_command else _reported_power_cmd(dp)
        device_power_cmds.append(device_power_cmd)
        resp[f"product{s}"] = sources[i].get("product", "")
        resp[f"sn{s}"] = devs[i].sn
        props[f"electricLevel{s}"] = devs[i].electric_level
        props[f"latestPowerCmd{s}"] = device_power_cmd
        props[f"reportedPowerLimit{s}"] = _reported_power_limit(dp) if i in included else None
        props[f"acMode{s}"] = dp.get("acMode", 0)
        props[f"inputLimit{s}"] = dp.get("inputLimit", 0)
        props[f"outputLimit{s}"] = dp.get("outputLimit", 0)
        props[f"outputPackPower{s}"] = dp.get("outputPackPower", 0)
        props[f"packInputPower{s}"] = dp.get("packInputPower", 0)
        props[f"outputHomePower{s}"] = dp.get("outputHomePower", 0)
        props[f"gridInputPower{s}"] = dp.get("gridInputPower", 0)
        props[f"socStatus{s}"] = devs[i].soc_status
        props[f"socLimit{s}"] = devs[i].soc_limit
        props[f"smartMode{s}"] = devs[i].smart_mode
        props[f"hyperTmp{s}"] = dp.get("hyperTmp", 2731)
        props[f"sn{s}"] = devs[i].sn
        props[f"ipAddress{s}"] = devs[i].ip
        props[f"rssi{s}"] = dp.get("rssi")
        props[f"gridOffMode{s}"] = dp.get("gridOffMode", 2)
        props[f"chargeMaxLimit{s}"] = devs[i].charge_max_limit
        props[f"inverseMaxPower{s}"] = devs[i].inverse_max_power
        props[f"effectiveChargeMax{s}"] = devs[i].effective_charge_max_watts
        props[f"effectiveInverseMaxPower{s}"] = devs[i].effective_discharge_max_watts
        props[f"configuredChargeMax{s}"] = devs[i].configured_charge_max_watts
        props[f"configuredInverseMaxPower{s}"] = devs[i].configured_discharge_max_watts

    # Pad absent slots so HA always sees _1/_2/_3
    for i in range(slot_count, 3):
        s = f"_{i+1}"
        resp[f"product{s}"] = ""
        resp[f"sn{s}"] = ""
        for key in (
            "electricLevel", "latestPowerCmd", "outputPackPower",
            "packInputPower", "outputHomePower", "gridInputPower",
            "inputLimit", "outputLimit", "socStatus",
            "chargeMaxLimit", "inverseMaxPower", "effectiveChargeMax",
            "effectiveInverseMaxPower", "configuredChargeMax",
            "configuredInverseMaxPower",
        ):
            props[f"{key}{s}"] = 0
        props[f"acMode{s}"] = None
        props[f"socLimit{s}"] = -1
        props[f"smartMode{s}"] = -1
        props[f"hyperTmp{s}"] = 2731
        props[f"sn{s}"] = ""
        props[f"ipAddress{s}"] = ""
        props[f"rssi{s}"] = None
        props[f"gridOffMode{s}"] = 2

    # ── Proxy metadata ─────────────────────────────────────────────────────────
    latest_power_cmd = (
        state.latest_power_cmd
        if state.latest_power_cmd or state.latest_power_message_ts
        else _reported_power_cmd(props)
    )
    props["activeDevice"] = _active_device_mask(
        state,
        latest_power_cmd=latest_power_cmd,
        device_power_cmds=device_power_cmds,
        soc_limit=props["socLimit"],
        output_pack_power=props["outputPackPower"],
        pack_input_power=props["packInputPower"],
    )
    props["equalMode"] = 1 if (state.equal_mode or cfg.equal_mode) else 0
    props["alwaysDualMode"] = 1 if (state.always_dual_mode or cfg.always_dual_mode) else 0
    props["dualModeDamper"] = 1 if (
        state.dualmode_damper_enabled or cfg.damper_enable
    ) else 0
    props["antiPingpong"] = 1 if cfg.anti_pingpong_enable else 0
    props["antiPingpongActive"] = 1 if state.anti_pingpong_active else 0
    props["antiPingpongActivationMode"] = cfg.anti_pingpong_activation_mode
    props["antiPingpongGridPowerEntity"] = (
        state.anti_pingpong_grid_power_entity_resolved
    )
    props["antiPingpongGridPowerEntitySource"] = (
        state.anti_pingpong_grid_power_entity_source
    )
    props["antiPingpongServiceDevice"] = _idx_mask(state.anti_pingpong_service_idx)
    props["antiPingpongReserveDevice"] = _idx_mask(state.anti_pingpong_reserve_idx)
    props["antiPingpongPausedDevice"] = _idx_mask(state.anti_pingpong_paused_idx)
    props["antiPingpongDelayedDevice"] = _idx_mask(state.anti_pingpong_paused_idx)
    props["antiPingpongReservePower"] = state.anti_pingpong_reserve_power_watts
    props["antiPingpongServiceBoost"] = state.anti_pingpong_reserve_power_watts
    props["antiPingpongModeSwitchPauseSeconds"] = (
        cfg.anti_pingpong_mode_switch_delay_seconds
    )
    props["antiPingpongModeSwitchDelaySeconds"] = (
        cfg.anti_pingpong_mode_switch_delay_seconds
    )
    props["antiPingpongModeSwitchDominanceWindowSeconds"] = (
        cfg.anti_pingpong_mode_switch_dominance_window_seconds
    )
    props["antiPingpongSmartGainKwh"] = round(
        state.anti_pingpong_smart_gain_kwh, 6
    )
    props["antiPingpongSmartLossKwh"] = round(
        state.anti_pingpong_smart_loss_kwh, 6
    )
    props["antiPingpongSmartNetEur"] = round(
        state.anti_pingpong_smart_net_eur, 6
    )
    props["antiPingpongReason"] = state.anti_pingpong_last_reason
    relay_saver_remaining = _relay_saver_remaining_seconds(state, cfg, current_ts)
    props["relaySaver"] = 1 if cfg.relay_saver_enable else 0
    props["relaySaverActive"] = 1 if relay_saver_remaining > 0 else 0
    props["relaySaverDelayedDevice"] = _idx_mask(state.relay_saver_paused_idx)
    props["relaySaverMinDropWatts"] = cfg.relay_saver_min_drop_watts
    props["relaySaverMinPower"] = _effective_relay_saver_min_power(state, cfg)
    props["relaySaverHoldSeconds"] = cfg.relay_saver_hold_seconds
    props["relaySaverRemainingSeconds"] = relay_saver_remaining
    props["relaySaverReason"] = state.relay_saver_last_reason
    props["proxyVersion"] = PROXY_VERSION
    props["latestPowerCmd"] = latest_power_cmd
    props["device_active_count"] = state.device_active_count

    # Pass through any device-0 properties not explicitly handled above
    if first_idx >= 0:
        for key, val in sources[first_idx].get("properties", {}).items():
            if key not in props:
                props[key] = val

    return response_with_proxy_health(
        resp,
        state,
        cfg,
        served_from_cache=False,
        reason=reason,
        refresh_in_progress=bool(pending_slots),
        current_ts=current_ts,
        fresh_slots={idx for idx, result in enumerate(results) if result is not None},
        pending_slots=pending_slots,
    )


def _slot_response(
    idx: int, results: list[Optional[dict]], state: ProxyState, cfg: Config, current_ts: float
) -> dict:
    if idx < len(results) and results[idx] is not None:
        return results[idx] or {}
    if device_cache_is_usable(state.devices[idx], cfg, current_ts=current_ts):
        return state.devices[idx].last_response or {}
    dev = state.devices[idx]
    return {
        "sn": dev.sn,
        "product": "",
        "packData": [],
        "properties": {
            "acMode": 0,
            "inputLimit": 0,
            "outputLimit": 0,
            "outputPackPower": 0,
            "packInputPower": 0,
            "gridInputPower": 0,
            "outputHomePower": 0,
            "solarInputPower": 0,
            "gridOffPower": 0,
            "gridOffMode": dev.gridoff_mode,
            "minSoc": state.min_soc,
            "socSet": state.soc_set,
            "socLimit": dev.soc_limit,
            "electricLevel": dev.electric_level,
            "smartMode": dev.smart_mode,
            "BatVolt": 0,
            "remainOutTime": 0,
            "hyperTmp": 2731,
            "chargeMaxLimit": dev.charge_max_limit,
            "inverseMaxPower": dev.inverse_max_power,
            "packNum": 0,
            "rssi": 0,
            "is_error": 0,
            "socStatus": dev.soc_status,
        },
    }


def _active_device_mask(
    state: ProxyState,
    *,
    latest_power_cmd: int,
    device_power_cmds: list[int],
    soc_limit: int,
    output_pack_power: int,
    pack_input_power: int,
) -> int:
    charging_limit_powerzero = (
        latest_power_cmd > 0 and soc_limit == 1 and output_pack_power == 0
    )
    discharging_limit_powerzero = (
        latest_power_cmd < 0 and soc_limit == 2 and pack_input_power == 0
    )
    if latest_power_cmd == 0 or charging_limit_powerzero or discharging_limit_powerzero:
        return 0

    if (
        state.device_count == 2
        and state.device_active_count == 2
        and all(cmd != 0 for cmd in device_power_cmds[:2])
    ):
        return 3

    active_idx = [idx for idx, cmd in enumerate(device_power_cmds[:10]) if cmd != 0]
    if not active_idx:
        active_idx = [
            idx for idx in state.devices_active_idx
            if 0 <= idx < len(state.devices)
            and getattr(state.devices[idx], "latest_get_included", True)
        ]
    if not active_idx and state.device_count:
        active_idx = [state.single_mode_active_device]
    mask = 0
    for idx in active_idx:
        if 0 <= idx < 10:
            mask |= 1 << idx
    return mask


def _idx_mask(indices: list[int]) -> int:
    mask = 0
    for idx in indices:
        if 0 <= idx < 10:
            mask |= 1 << idx
    return mask


def _transition_recent(state: ProxyState, cfg: Config) -> bool:
    current_ts = now()
    window = getattr(cfg, "transition_timer", 40) + 10
    return any(
        start > 0 and current_ts - start < window
        for start in (
            state.transition_start_ts,
            state.single_to_dual_transition_start_ts,
            state.forced_dual_transition_start_ts,
        )
    )


def _relay_saver_remaining_seconds(
    state: ProxyState,
    cfg: Config,
    current_ts: float,
) -> int:
    if not getattr(cfg, "relay_saver_enable", False):
        return 0
    remaining = [
        until_ts - current_ts
        for idx, until_ts in getattr(state, "relay_saver_until_ts_by_idx", {}).items()
        if idx in getattr(state, "relay_saver_paused_idx", [])
        and until_ts > current_ts
    ]
    return math.ceil(max(remaining)) if remaining else 0


def _effective_relay_saver_min_power(state: ProxyState, cfg: Config) -> int:
    configured = getattr(cfg, "relay_saver_min_power_watts", 40)
    return maximum_control_power_watts(state, configured)


def _reported_power_cmd(props: dict) -> int:
    ac_mode = _int(props.get("acMode", 0))
    if ac_mode == 1:
        return max(0, _int(props.get("inputLimit", 0)))
    if ac_mode == 2:
        return -max(0, _int(props.get("outputLimit", 0)))
    return 0


def _reported_power_limit(props: dict) -> int | None:
    try:
        mode = int(props["acMode"])
        if mode == 0:
            return 0
        if mode == 1:
            return max(0, int(props["inputLimit"]))
        if mode == 2:
            return -max(0, int(props["outputLimit"]))
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
