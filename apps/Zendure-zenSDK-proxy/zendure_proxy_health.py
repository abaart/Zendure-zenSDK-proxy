"""Per-device health and cache metadata helpers for the Zendure proxy."""

from __future__ import annotations

import copy
import time
from typing import Any

from zendure_proxy_config import Config
from zendure_proxy_power import (
    POWER_REPORT_MAX_GAP_SECONDS,
    POWER_SHORTFALL_MIN_WATTS,
    now,
)
from zendure_proxy_state import DeviceState, ProxyState


DYNAMIC_SLOT_KEYS = (
    "electricLevel",
    "latestPowerCmd",
    "reportedPowerLimit",
    "outputPackPower",
    "packInputPower",
    "outputHomePower",
    "gridInputPower",
    "inputLimit",
    "outputLimit",
    "socStatus",
    "acMode",
    "socLimit",
    "smartMode",
    "hyperTmp",
    "gridOffMode",
)

POST_FAILED_KEY = "_zendureProxyPostFailed"
POST_ERROR_KEY = "_zendureProxyPostError"


def post_failure_response(error: str) -> dict[str, Any]:
    return {
        "ack": "pong",
        POST_FAILED_KEY: True,
        POST_ERROR_KEY: error or "POST returned no response",
    }


def post_response_failed(response: Any) -> bool:
    return isinstance(response, dict) and bool(response.get(POST_FAILED_KEY))


def post_response_error(response: Any) -> str:
    if not isinstance(response, dict):
        return "POST returned no response"
    value = response.get(POST_ERROR_KEY)
    return str(value) if value else "POST returned no response"


def public_post_response(response: Any) -> Any:
    if not isinstance(response, dict):
        return response
    if not response.get(POST_FAILED_KEY) and POST_ERROR_KEY not in response:
        return response
    return {
        key: value for key, value in response.items()
        if key not in {POST_FAILED_KEY, POST_ERROR_KEY}
    }


def refresh_device_health(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> None:
    ts = now() if current_ts is None else current_ts
    startup_ts = state.startup_ts or ts
    for dev in state.devices:
        if _dead_age(dev, startup_ts, ts) > cfg.degraded_power_hold_seconds:
            if dev.dead_since_ts <= 0:
                dev.dead_since_ts = ts
            if dev.excluded_since_ts <= 0:
                dev.excluded_since_ts = ts

        if dev.excluded_since_ts > 0:
            if (
                dev.recovery_started_ts > 0
                and ts - dev.recovery_started_ts >= cfg.get_recovery_window
            ):
                dev.excluded_since_ts = 0.0
                dev.recovery_started_ts = 0.0
                dev.dead_since_ts = 0.0
                dev.last_get_error = ""
                dev.latest_get_included = True
            else:
                dev.latest_get_included = False
                if dev.dead_since_ts > 0:
                    dev.latest_power_cmd = 0
            continue

        dev.latest_get_included = True


def record_get_results(
    state: ProxyState,
    cfg: Config,
    results: list[dict | None],
    *,
    current_ts: float | None = None,
    get_started_ts: float | None = None,
    samples: dict[int, tuple[float, float, float]] | None = None,
    pending_slots: set[int] | None = None,
) -> None:
    ts = now() if current_ts is None else current_ts
    refresh_device_health(state, cfg, current_ts=ts)
    for idx, dev in enumerate(state.devices):
        if idx in (pending_slots or ()):
            continue
        result = results[idx] if idx < len(results) else None
        started_ts, completed_ts, completed_epoch = (samples or {}).get(
            idx, (ts if get_started_ts is None else get_started_ts, ts, None)
        )
        if state.latest_power_cmd * dev.latest_power_cmd > 0:
            _record_power_shortfall(dev, result, started_ts)
        else:
            dev.power_shortfall_since_ts = None
            dev.power_recovery_since_ts = None
        if result is None:
            dev.last_failed_get_ts = ts
            dev.last_get_error = "GET returned no response"
            dev.recovery_started_ts = 0.0
            if dev.excluded_since_ts <= 0:
                dev.excluded_since_ts = ts
            dev.latest_get_included = dev.excluded_since_ts <= 0
            continue

        if dev.excluded_since_ts > 0 and dev.recovery_started_ts <= 0:
            dev.recovery_started_ts = ts
        dev.last_successful_get_ts = completed_ts
        dev.last_successful_get_epoch = time.time() if completed_epoch is None else completed_epoch
        dev.last_get_error = ""
        if result.get("sn"):
            dev.sn = result["sn"]
        if (
            dev.excluded_since_ts > 0
            and dev.recovery_started_ts > 0
            and ts - dev.recovery_started_ts >= cfg.get_recovery_window
        ):
            dev.excluded_since_ts = 0.0
            dev.recovery_started_ts = 0.0
            dev.dead_since_ts = 0.0
        dev.latest_get_included = dev.excluded_since_ts <= 0
    refresh_device_health(state, cfg, current_ts=ts)


def _record_power_shortfall(dev: DeviceState, result: dict | None, sample_ts: float) -> None:
    if sample_ts < max(dev.latest_power_cmd_change_ts, dev.power_shortfall_sample_ts):
        return
    gap = sample_ts - dev.power_shortfall_sample_ts
    dev.power_shortfall_sample_ts = sample_ts
    command = dev.latest_power_cmd
    props = (result or {}).get("properties") or {}
    direction_key, opposite_key = (
        ("gridInputPower", "outputHomePower") if command > 0
        else ("outputHomePower", "gridInputPower")
    )
    try:
        measured = max(0, int(float(props[direction_key])) - int(float(props.get(opposite_key, 0))))
    except (KeyError, TypeError, ValueError, OverflowError):
        dev.power_shortfall_since_ts = None
        dev.power_recovery_since_ts = None
        return
    if abs(command) - measured < POWER_SHORTFALL_MIN_WATTS:
        dev.power_shortfall_since_ts = None
        if dev.power_recovery_since_ts is None or gap > POWER_REPORT_MAX_GAP_SECONDS:
            dev.power_recovery_since_ts = sample_ts
        return
    dev.power_recovery_since_ts = None
    if (
        dev.power_shortfall_since_ts is None
        or gap > POWER_REPORT_MAX_GAP_SECONDS
    ):
        dev.power_shortfall_since_ts = sample_ts
    dev.power_shortfall_measured_watts = measured


def record_post_results(
    state: ProxyState,
    cfg: Config,
    indexed_results: list[tuple[int, Any]],
    *,
    current_ts: float | None = None,
) -> None:
    ts = now() if current_ts is None else current_ts
    refresh_device_health(state, cfg, current_ts=ts)
    for idx, result in indexed_results:
        if idx < 0 or idx >= len(state.devices):
            continue
        dev = state.devices[idx]
        if post_response_failed(result):
            dev.last_failed_post_ts = ts
            dev.last_post_error = post_response_error(result)
            dev.recovery_started_ts = 0.0
            if dev.excluded_since_ts <= 0:
                dev.excluded_since_ts = ts
            dev.latest_get_included = dev.excluded_since_ts <= 0
            continue

        dev.last_successful_post_ts = ts
        dev.last_post_error = ""
    refresh_device_health(state, cfg, current_ts=ts)


def eligible_device_indices(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> list[int]:
    ts = now() if current_ts is None else current_ts
    refresh_device_health(state, cfg, current_ts=ts)
    return [
        idx for idx, dev in enumerate(state.devices)
        if idx < state.device_count and dev.excluded_since_ts <= 0
    ]


def degraded_power_by_index(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> dict[int, int]:
    ts = now() if current_ts is None else current_ts
    refresh_device_health(state, cfg, current_ts=ts)
    powers: dict[int, int] = {}
    for idx, dev in enumerate(state.devices[:state.device_count]):
        if dev.excluded_since_ts <= 0 or dev.dead_since_ts > 0:
            continue
        powers[idx] = _last_known_power(dev)
    return powers


def health_summary(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> dict[str, Any]:
    ts = now() if current_ts is None else current_ts
    refresh_device_health(state, cfg, current_ts=ts)
    unhealthy = []
    excluded = []
    recovering = []
    degraded = []
    dead = []
    healthy_count = 0
    for idx, dev in enumerate(state.devices[:state.device_count]):
        is_excluded = dev.excluded_since_ts > 0
        is_recovering = is_excluded and dev.recovery_started_ts > 0
        is_dead = dev.dead_since_ts > 0
        is_degraded = is_excluded and not is_dead
        latest_failed = (
            dev.last_failed_get_ts > 0
            and dev.last_failed_get_ts >= dev.last_successful_get_ts
        )
        is_unhealthy = is_excluded or latest_failed
        item = _device_item(idx, dev, cfg, ts)
        if is_unhealthy:
            unhealthy.append(item)
        else:
            healthy_count += 1
        if is_excluded:
            excluded.append(item)
        if is_degraded:
            degraded.append(item)
        if is_dead:
            dead.append(item)
        if is_recovering:
            recovering.append(item)

    return {
        "configuredCount": state.device_count,
        "lastSuccessfulGetAtBySlot": {
            str(idx + 1): dev.last_successful_get_epoch or None
            for idx, dev in enumerate(state.devices[:state.device_count])
        },
        "lastSuccessfulGetAgeSecondsBySlot": {
            str(idx + 1): round(ts - dev.last_successful_get_ts, 3)
            if dev.last_successful_get_ts > 0 else None
            for idx, dev in enumerate(state.devices[:state.device_count])
        },
        "healthyCount": healthy_count,
        "unhealthyCount": len(unhealthy),
        "excludedCount": len(excluded),
        "recoveringCount": len(recovering),
        "degradedCount": len(degraded),
        "deadCount": len(dead),
        "unhealthyDevices": unhealthy,
        "excludedDevices": excluded,
        "degradedDevices": degraded,
        "deadDevices": dead,
        "recoveringDevices": recovering,
    }


def response_with_proxy_health(
    response: dict,
    state: ProxyState,
    cfg: Config,
    *,
    served_from_cache: bool,
    reason: str,
    refresh_in_progress: bool,
    current_ts: float | None = None,
    fresh_slots: set[int] | None = None,
    pending_slots: set[int] | None = None,
) -> dict:
    ts = now() if current_ts is None else current_ts
    result = copy.deepcopy(response)
    props = result.setdefault("properties", {})
    for idx, dev in enumerate(state.devices[:state.device_count], 1):
        props[f"sentPowerCmd_{idx}"] = dev.last_sent_power_cmd
    summary = health_summary(state, cfg, current_ts=ts)
    cache_age = (
        ts - state.latest_get_ts
        if state.latest_get_ts > 0
        else None
    )
    previous_pending = (
        response.get("proxyHealth", {}).get("pendingGetSlots", []) if refresh_in_progress else []
    )
    stale_slots = set()
    device_report_states = {}
    for idx, dev in enumerate(state.devices[:state.device_count]):
        if idx in (fresh_slots or ()):
            report_state = "fresh"
        elif device_cache_is_usable(dev, cfg, current_ts=ts):
            report_state = "cached"
        else:
            report_state = "unavailable"
            if dev.last_response or fresh_slots is not None:
                stale_slots.add(idx + 1)
        device_report_states[str(idx + 1)] = report_state
    result["proxyHealth"] = {
        "servedFromCache": served_from_cache,
        "reason": reason,
        "cacheAgeSeconds": round(cache_age, 3) if cache_age is not None else None,
        "cacheMaxAgeSeconds": cfg.get_cache_max_age,
        "refreshInProgress": refresh_in_progress,
        "deviceReportStateBySlot": device_report_states,
        "pendingGetSlots": (
            sorted(idx + 1 for idx in pending_slots) if pending_slots is not None
            else previous_pending
        ),
        **summary,
    }
    _mark_unavailable_slots(result, summary, stale_slots)
    return result


def device_cache_is_usable(dev: DeviceState, cfg: Config, *, current_ts: float) -> bool:
    return (
        dev.last_response is not None
        and dev.last_successful_get_ts > 0
        and current_ts - dev.last_successful_get_ts <= cfg.get_cache_max_age
    )


def cache_is_usable(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> bool:
    ts = now() if current_ts is None else current_ts
    return (
        state.last_get_response is not None
        and state.latest_get_ts > 0
        and ts - state.latest_get_ts <= cfg.get_cache_max_age
    )


def recovery_seconds_remaining(item: dict[str, Any]) -> float:
    value = item.get("recoverySecondsRemaining")
    return float(value) if isinstance(value, (int, float)) else 0.0


def _device_item(idx: int, dev, cfg: Config, ts: float) -> dict[str, Any]:
    last_age = (
        round(ts - dev.last_successful_get_ts, 3)
        if dev.last_successful_get_ts > 0
        else None
    )
    recovery_remaining = 0.0
    if dev.excluded_since_ts > 0 and dev.recovery_started_ts > 0:
        recovery_remaining = max(
            0.0,
            cfg.get_recovery_window - (ts - dev.recovery_started_ts),
        )
    return {
        "slot": idx + 1,
        "serialNumber": dev.sn or "unknown",
        "ipAddress": dev.ip,
        "lastSuccessfulGetAgeSeconds": last_age,
        "lastGetError": dev.last_get_error,
        "lastPostError": dev.last_post_error,
        "recoverySecondsRemaining": round(recovery_remaining, 3),
        "lastKnownPower": _last_known_power(dev),
        "dead": dev.dead_since_ts > 0,
    }


def _mark_unavailable_slots(
    response: dict, summary: dict[str, Any], stale_slots: set[int]
) -> None:
    props = response.setdefault("properties", {})
    unavailable_slots = {
        item["slot"]
        for item in (
            summary.get("excludedDevices", [])
            + summary.get("recoveringDevices", [])
            + summary.get("deadDevices", [])
        )
    }
    for slot in unavailable_slots | stale_slots:
        suffix = f"_{slot}"
        for key in DYNAMIC_SLOT_KEYS:
            props[f"{key}{suffix}"] = "unavailable"


def _dead_age(dev, startup_ts: float, ts: float) -> float:
    if dev.last_successful_get_ts > 0:
        return ts - dev.last_successful_get_ts
    if dev.excluded_since_ts > 0 or dev.last_failed_get_ts > 0:
        return ts - startup_ts
    return 0.0


def _last_known_power(dev) -> int:
    props = (dev.last_response or {}).get("properties", {})
    ac_mode = _int(props.get("acMode", 0))
    if ac_mode == 1:
        return max(0, _int(props.get("inputLimit", 0)))
    if ac_mode == 2:
        return -max(0, _int(props.get("outputLimit", 0)))
    return 0


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
