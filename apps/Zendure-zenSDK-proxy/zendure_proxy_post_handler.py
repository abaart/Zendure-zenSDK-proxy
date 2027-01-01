"""
POST handler: translate an aggregate HA command into per-device commands using
nonlinear SoC-based power distribution.

Equivalent to the Node-RED 'POST Request handling' function node.
"""

from __future__ import annotations

import asyncio
from itertools import combinations
from typing import Callable

from zendure_proxy_anti_pingpong import (
    activation_mode,
    apply_mode_switch_delay,
    clear_command_state,
    dominant_power_sign,
    minimum_control_power_watts,
    record_power_direction,
    select_anti_pingpong_split,
    threshold_active,
)
from zendure_proxy_config import Config
from zendure_proxy_device_client import DeviceClient
from zendure_proxy_health import (
    eligible_device_indices,
    post_response_failed,
    public_post_response,
    record_post_results,
)
from zendure_proxy_power import (
    MIN_ADDITIONAL_DEVICE_WATTS,
    POWER_REPORT_MAX_GAP_SECONDS,
    POWER_REPORT_POLL_SECONDS,
    POWER_SHORTFALL_MIN_WATTS,
    POWER_SHORTFALL_SECONDS,
    SOC_LOCKSTEP_HIGH_THRESHOLD,
    apply_transition,
    calc_active_count,
    distribute_power,
    effective_min_soc_pct,
    now,
    soc_boundary_lockstep_active,
    split_equal_power,
)
from zendure_proxy_standby import manage_standby
from zendure_proxy_state import DeviceState, ProxyState, ShortfallAllocation

_POWER_KEYS = {"acMode", "inputLimit", "outputLimit"}
_RUNTIME_MODE_KEYS = {"equalMode", "alwaysDualMode", "dualModeDamper"}
_FIXED_SETPOINT_SECONDS = 60


async def execute_post(
    payload: dict,
    clients: list[DeviceClient],
    state: ProxyState,
    cfg: Config,
    logger: Callable,
    *,
    is_repeat: bool = False,
    record_no_dispatch: Callable[[str], None] | None = None,
) -> dict:
    """
    Translate one HA POST into individual per-device commands.

    Non-power properties (minSoc, socSet, gridOffMode, …) are forwarded
    as-is to all devices.  Power properties (acMode + inputLimit/outputLimit)
    go through the full distribution algorithm.
    """
    props = dict(payload.get("properties") or {})
    reason = "automatic_repeat" if is_repeat else "ha_call"
    n = state.device_count
    devs = state.devices
    eligible = eligible_device_indices(state, cfg)
    eligible_set = set(eligible)
    runtime_key = _first_runtime_mode_key(props)
    if runtime_key is not None:
        _apply_runtime_mode_prop(runtime_key, props[runtime_key], state)
        if record_no_dispatch is not None:
            record_no_dispatch("proxy_only")
        return payload

    device_props = {
        key: value for key, value in props.items()
        if key not in _RUNTIME_MODE_KEYS
    }
    power_keys_present = _POWER_KEYS & set(device_props.keys())
    power_value_keys_present = {"inputLimit", "outputLimit"} & set(device_props.keys())

    # ── Non-power properties: forward to all devices ──────────────────────────
    if not power_value_keys_present:
        if not device_props:
            if record_no_dispatch is not None:
                record_no_dispatch("proxy_only")
            runtime_payload = {"properties": {
                key: props[key] for key in props if key in _RUNTIME_MODE_KEYS
            }}
            return runtime_payload if runtime_payload["properties"] else {"ack": "pong"}

        if power_keys_present == {"acMode"}:
            mode = _int(device_props["acMode"])
            if mode != state.ac_mode:
                state.last_post_payload = None
                state.round_setpoint_since_ts = None
                state.fixed_setpoint_active = False
                state.fixed_setpoint_primary = None
                state.fixed_setpoint_support_watts = 0
                state.last_power_shortfall_limits.clear()
                state.last_shortfall_allocation = None
                for dev in devs:
                    dev.power_shortfall_since_ts = None
            state.ac_mode = mode

        outbound_props = dict(device_props)
        limit_overrides = _apply_aggregate_limit_props(outbound_props, state, devs, eligible)
        smart_mode_before = [dev.smart_mode for dev in devs]

        tasks = []
        for i, client in enumerate(clients):
            if i not in eligible_set:
                continue
            device_outbound_props = {
                **outbound_props,
                **limit_overrides.get(i, {}),
            }
            if _suppress_standby_post(devs[i], device_outbound_props):
                continue
            dp = (
                {"sn": devs[i].sn, "properties": dict(device_outbound_props)}
                if devs[i].sn
                else {"properties": dict(device_outbound_props)}
            )
            tasks.append((i, device_outbound_props, client.post(dp, reason=reason)))
        if not tasks and record_no_dispatch is not None:
            record_no_dispatch("no_targets")
        raw_responses = await asyncio.gather(*(task for _, _, task in tasks))
        record_post_results(state, cfg, [
            (i, response) for (i, _, _), response in zip(tasks, raw_responses)
        ])
        smart_mode_updated = set()
        for (i, device_outbound_props, _), response in zip(tasks, raw_responses):
            if "smartMode" in device_outbound_props and not post_response_failed(response):
                devs[i].smart_mode = _int(device_outbound_props["smartMode"])
                smart_mode_updated.add(i)
        responses = [public_post_response(response) for response in raw_responses]

        if _int(outbound_props.get("smartMode", -1), -1) == 1:
            passive = smart_mode_updated - set(state.devices_active_idx)
            stamp = now()
            for idx in passive:
                if (
                    0 <= idx < len(devs)
                    and smart_mode_before[idx] == 0
                    and not devs[idx].standby_device
                ):
                    devs[idx].latest_power_cmd_zero_ts = stamp
            await manage_standby(
                state, clients, state.ac_mode, [0] * n, cfg, logger
            )

        return responses if responses else {"ack": "pong"}

    # ── Power command ─────────────────────────────────────────────────────────
    now_ts = now()
    if is_repeat:
        state.latest_power_repeat_ts = now_ts
    else:
        state.latest_power_message_ts = now_ts
        state.latest_power_repeat_ts = 0.0

    props = device_props
    input_limit: int = _int(props.get("inputLimit", 0))
    output_limit: int = _int(props.get("outputLimit", 0))
    ac_mode: int = _power_ac_mode(props, state.ac_mode)
    invalid_direction = (
        (input_limit > 0 and ac_mode == 2)
        or (output_limit > 0 and ac_mode == 1)
    )
    if invalid_direction:
        input_limit = 0
        output_limit = 0

    command_power = input_limit if ac_mode == 1 else (output_limit if ac_mode == 2 else 0)
    latest_power_cmd = _signed_power_cmd(ac_mode, command_power)
    distribution_power = command_power
    record_power_direction(state, cfg, latest_power_cmd, is_repeat, now_ts)

    direction_caps = _direction_caps(state, ac_mode)
    eligible_caps = [direction_caps[idx] for idx in eligible if idx < len(direction_caps)]
    max_power = (
        max(eligible_caps, default=0)
        or (state.max_power_in if ac_mode == 1 else state.max_power_out)
        or 800
    )

    upper = cfg.single_mode_upper_pct / 100.0 * max_power
    lower = cfg.single_mode_lower_pct / 100.0 * max_power
    force_all = _force_all_devices(state, cfg)
    if command_power > 0 and (command_power % 10 == 0 or command_power % 25 == 0):
        if latest_power_cmd != state.latest_power_cmd or state.round_setpoint_since_ts is None:
            state.round_setpoint_since_ts = now_ts
    else:
        state.round_setpoint_since_ts = None
    capacity_only = _use_fixed_setpoint(state, cfg, now_ts)
    if not capacity_only or latest_power_cmd != state.latest_power_cmd:
        state.fixed_setpoint_primary = None
        state.fixed_setpoint_support_watts = 0
    anti_activation_active = _anti_pingpong_activation_active(
        state, cfg, latest_power_cmd, invalid_direction, force_all, now_ts
    )
    soc_boundary_active = (
        not invalid_direction
        and soc_boundary_lockstep_active(state, eligible)
    )
    soc_boundary_min_power = _soc_boundary_min_device_power(cfg)
    selection_eligible = eligible
    if capacity_only:
        state.dualmode_damper_active = False
        selection_eligible = [
            idx for idx in eligible if _device_can_accept_direction_power(state, idx, ac_mode)
        ]
        if ac_mode == 1 and soc_boundary_active:
            allowed = _low_soc_charge_priority_indices(
                state, eligible, cfg.soc_boundary_low_power_change_diff
            )
            selection_eligible = [idx for idx in selection_eligible if idx in allowed]
    if soc_boundary_active:
        selection_eligible = _soc_boundary_command_indices(
            state, ac_mode, selection_eligible, distribution_power, direction_caps,
            cfg.soc_boundary_low_power_change_diff,
        )
    soc_boundary_reduced_active_count = (
        soc_boundary_active
        and distribution_power > 0
        and soc_boundary_min_power > 0
        and (
            len(selection_eligible) < len(eligible)
            or distribution_power < len(selection_eligible) * soc_boundary_min_power
        )
    )

    # Keep the wake threshold separate from what the running device can deliver.
    damper_holding = False
    active_idx = state.single_mode_active_device
    if (
        not invalid_direction
        and not capacity_only
        and not soc_boundary_active
        and not anti_activation_active
        and not force_all
        and (cfg.damper_enable or state.dualmode_damper_enabled)
        and ac_mode == 2
        and len(eligible) >= 2
        and state.latest_power_cmd != 0
        and state.device_active_count == 1
        and state.devices_active_idx == [active_idx]
        and active_idx in eligible_set
        and _device_can_accept_direction_power(state, active_idx, ac_mode)
    ):
        active_cap = direction_caps[active_idx]
        damper_upper = cfg.single_mode_upper_pct / 100.0 * active_cap
        damper_holding = _single_mode_damper_holds(
            distribution_power, state, damper_upper, now_ts, cfg
        )
        if damper_holding:
            distribution_power = min(distribution_power, active_cap)
    else:
        state.dualmode_damper_active = False

    # ── How many devices active? ──────────────────────────────────────────────
    previous_active_count = state.device_active_count
    prev_active_device = state.single_mode_active_device
    prev_active_idx = list(state.devices_active_idx)
    fixed_primary = None
    if capacity_only:
        active = _select_devices_by_capacity(
            state, ac_mode, selection_eligible, direction_caps, distribution_power,
            cfg.soc_boundary_low_power_change_diff if soc_boundary_active else cfg.device_change_diff,
        )
        previous_primary = state.fixed_setpoint_primary
        if (
            previous_primary in selection_eligible
            and direction_caps[previous_primary] >= distribution_power
            and _fixed_primary_recovered(state, distribution_power, now_ts)
        ):
            active = [previous_primary]
        state.devices_active_idx_previous = prev_active_idx
        state.devices_active_idx = active
        state.device_active_count = len(active)
        if len(active) == 1:
            state.single_mode_active_device = active[0]
            fixed_primary = active[0]
        if not state.fixed_setpoint_active:
            logger(
                f"Fixed setpoint confirmed after {_FIXED_SETPOINT_SECONDS}s: "
                f"{latest_power_cmd} W on {len(active)} device(s) before shortfall compensation"
            )
    elif not invalid_direction and not damper_holding:
        state.device_active_count = calc_active_count(
            state, ac_mode, distribution_power, upper, lower, force_all,
            cfg.device_change_diff,
            eligible_indices=selection_eligible,
            soc_boundary_min_device_power_watts=(
                soc_boundary_min_power
            ),
            soc_boundary_active=soc_boundary_active,
        )

        _select_active_devices(
            state, ac_mode, cfg,
            previous_active_count=previous_active_count,
            eligible_indices=selection_eligible,
            soc_diff_threshold=(
                cfg.soc_boundary_low_power_change_diff
                if soc_boundary_reduced_active_count
                else None
            ),
        )
    state.fixed_setpoint_active = capacity_only

    if (
        state.device_active_count > 1
        and previous_active_count == 1
        and not capacity_only
        and not force_all
        and not soc_boundary_active
        and prev_active_device in eligible_set
        and state.single_to_dual_transition_start_ts <= 0
        and state.forced_dual_transition_start_ts <= 0
        and any(devs[idx].latest_power_cmd != 0 for idx in eligible)
        and _transition_first_phase_fits_device_capacity(
            state, ac_mode, distribution_power, max_power, prev_active_device
        )
    ):
        state.single_to_dual_transition_start_ts = now_ts
        state.single_to_dual_transition_original_device = prev_active_device

    if (
        state.device_active_count == 1
        and state.single_mode_active_device != prev_active_device
        and not capacity_only
        and not force_all
        and not soc_boundary_active
        and not soc_boundary_reduced_active_count
        and prev_active_device in eligible_set
        and previous_active_count == 1
        and _transition_first_phase_fits_device_capacity(
            state, ac_mode, distribution_power, max_power, prev_active_device
        )
        and not (
            (ac_mode == 1 and any(devs[idx].soc_limit == 1 for idx in eligible))
            or (ac_mode == 2 and any(devs[idx].soc_limit == 2 for idx in eligible))
        )
    ):
        state.transition_start_ts = now_ts
        state.transition_original_device = prev_active_device
        state.forced_dual_transition_start_ts = now_ts
        state.forced_dual_transition_original_device = prev_active_device
        state.device_active_count = min(2, len(eligible))
        state.devices_active_idx = sorted(
            {prev_active_device, state.single_mode_active_device}
        )

    # ── Per-device power distribution ─────────────────────────────────────────
    if invalid_direction:
        per_device = [0] * n
    else:
        if capacity_only or soc_boundary_active or force_all or damper_holding:
            _clear_transition_timers(state)
        per_device = _calc_per_device_power(
            state, ac_mode, distribution_power, direction_caps, cfg,
            soc_boundary_active=soc_boundary_active,
            capacity_only=capacity_only,
        )
        if (
            not capacity_only
            and not soc_boundary_active
            and not force_all
            and _transition_first_phase_fits_device_capacity(
                state,
                ac_mode,
                sum(per_device),
                max_power,
                _transition_original_device(state),
            )
        ):
            per_device = apply_transition(
                per_device, state, now_ts, cfg.transition_timer
            )
        elif _transition_active(state):
            _clear_transition_timers(state)
        per_device = _enforce_device_command_capacities(
            per_device, state, ac_mode, max_power
        )

    outbound_props = dict(props)
    limit_overrides = _apply_aggregate_limit_props(outbound_props, state, devs, eligible)
    anti_payloads: dict[int, dict] | None = None
    anti_abs_power: list[int] = [0] * n
    anti_signed_power: list[int] = [0] * n
    if anti_activation_active:
        split = select_anti_pingpong_split(
            state, cfg, ac_mode, eligible, distribution_power, max_power
        )
        if split.active:
            state.anti_pingpong_service_idx = list(split.service_idx)
            state.anti_pingpong_reserve_idx = list(split.reserve_idx)
            state.anti_pingpong_reserve_power_watts = sum(
                split.reserve_power_by_idx.values()
            )
            state.anti_pingpong_last_reason = split.reason
            state.devices_active_idx = list(split.service_idx)
            state.device_active_count = len(split.service_idx)
            per_device = _calc_per_device_power(
                state, ac_mode, split.service_power, direction_caps, cfg
            )
            anti_payloads = _anti_pingpong_payloads(
                state,
                cfg,
                ac_mode,
                per_device,
                split.reserve_power_by_idx,
                now_ts,
            )
            anti_signed_power = [
                _payload_signed_power(anti_payloads.get(i, {}))
                for i in range(n)
            ]
            anti_abs_power = [abs(power) for power in anti_signed_power]
        else:
            clear_command_state(state)
            state.anti_pingpong_last_reason = split.reason
    else:
        clear_command_state(state)

    if anti_payloads is None:
        anti_payloads = _dominant_mode_delay_payloads(
            state, cfg, ac_mode, per_device, invalid_direction, force_all, now_ts
        )
        if anti_payloads:
            anti_signed_power = [
                _payload_signed_power(anti_payloads.get(i, {}))
                for i in range(n)
            ]
            anti_abs_power = [abs(power) for power in anti_signed_power]

    shortfall_limits = (
        _confirmed_power_shortfalls(state, ac_mode, now_ts) if latest_power_cmd else {}
    )
    compensation_limits = shortfall_limits
    support_watts = 0
    if fixed_primary is not None and anti_payloads is None:
        # Keep support through a SoC-driven primary change until the new primary is measured.
        support_watts = _fixed_primary_support_watts(state, distribution_power, now_ts)
        if support_watts:
            compensation_limits = {
                idx: watts for idx, watts in shortfall_limits.items()
                if idx != fixed_primary and watts < support_watts
            }
            compensation_limits[fixed_primary] = max(0, distribution_power - support_watts)
    state.last_shortfall_allocation = None
    if compensation_limits and anti_payloads is None:
        base_power = per_device.copy()
        added_watts = _compensate_power_shortfall(
            state, cfg, ac_mode, eligible, direction_caps, distribution_power,
            per_device, compensation_limits,
        )
        state.last_shortfall_allocation = ShortfallAllocation(
            distribution_power, base_power, compensation_limits, per_device.copy(),
        )
        state.devices_active_idx.extend(
            idx for idx, power in enumerate(per_device)
            if power > base_power[idx] and idx not in state.devices_active_idx
        )
        state.device_active_count = len(state.devices_active_idx)
        if added_watts and shortfall_limits.keys() != state.last_power_shortfall_limits.keys():
            logger(f"Power shortfall compensation: added {added_watts} W to other devices")
        if fixed_primary in compensation_limits and added_watts:
            support_watts = distribution_power - compensation_limits[fixed_primary]
    state.fixed_setpoint_primary = fixed_primary if support_watts else None
    state.fixed_setpoint_support_watts = support_watts
    state.last_power_shortfall_limits = shortfall_limits

    desired_signed_power = _desired_signed_power_by_device(
        ac_mode, per_device, anti_payloads, anti_signed_power
    )
    if soc_boundary_active:
        _clear_relay_saver_state(state)
        relay_payloads = {}
    else:
        relay_payloads = _relay_saver_payloads(
            state, cfg, desired_signed_power, anti_payloads, invalid_direction, now_ts
        )
    relay_signed_power = [
        _payload_signed_power(relay_payloads.get(i, {}))
        for i in range(n)
    ]
    relay_abs_power = [abs(power) for power in relay_signed_power]

    # ── Send commands to all devices in parallel ───────────────────────────────
    tasks = []
    task_indices = []
    waking_indices = set()
    for i, client in enumerate(clients):
        if i not in eligible_set:
            _record_device_power_command(devs[i], 0, now_ts)
            continue
        anti_owns_device = anti_payloads is not None and i in anti_payloads
        relay_owns_device = i in relay_payloads
        if anti_owns_device:
            pwr = anti_abs_power[i]
        elif relay_owns_device:
            pwr = relay_abs_power[i]
        elif anti_payloads is not None:
            pwr = anti_abs_power[i]
        else:
            pwr = per_device[i]
        wake_standby_device = (
            not invalid_direction
            and pwr != 0
            and getattr(devs[i], "standby_device", False)
        )
        if anti_owns_device:
            dp = dict(anti_payloads[i])
        elif relay_owns_device:
            dp = dict(relay_payloads[i])
        else:
            dp = _power_payload_for_device(
                props,
                ac_mode,
                pwr,
                invalid_direction,
                include_ac_mode=state.ac_mode_inconsistent or wake_standby_device,
            )
        for k, v in outbound_props.items():
            if k not in _POWER_KEYS:
                dp[k] = v
        low_soc_charge_suppressed = _suppress_low_soc_charge_priority(
            state, cfg, eligible, i, dp
        )
        dp.update(limit_overrides.get(i, {}))
        signed_power = _payload_signed_power_with_default(dp, ac_mode)
        pwr = abs(signed_power)
        wake_standby_device = (
            not invalid_direction
            and (
                pwr != 0
                or (
                    not low_soc_charge_suppressed
                    and (
                        i in state.anti_pingpong_reserve_idx
                        or i in state.anti_pingpong_paused_idx
                        or i in state.relay_saver_paused_idx
                    )
                )
            )
            and getattr(devs[i], "standby_device", False)
        )
        if wake_standby_device:
            dp["smartMode"] = 1
            waking_indices.add(i)
        _record_ac_mode_command(devs[i], dp, now_ts)
        device_payload: dict = {"properties": dp}
        if devs[i].sn:
            device_payload["sn"] = devs[i].sn
        if wake_standby_device or not _suppress_standby_post(devs[i], dp):
            device_reason = f"{reason}_wake" if wake_standby_device else reason
            tasks.append(client.post(device_payload, reason=device_reason))
            task_indices.append(i)
        _record_device_power_command(devs[i], signed_power, now_ts)

    removed_active = set(prev_active_idx) - set(state.devices_active_idx)
    added_active = set(state.devices_active_idx) - set(prev_active_idx)
    for idx in removed_active:
        if 0 <= idx < len(devs) and idx not in state.relay_saver_paused_idx:
            devs[idx].latest_power_cmd_zero_ts = now_ts
    for idx in added_active:
        if 0 <= idx < len(devs):
            devs[idx].latest_power_cmd_zero_ts = 0.0

    # ── Update aggregate state ─────────────────────────────────────────────────
    state.ac_mode = ac_mode
    state.latest_power_cmd = latest_power_cmd
    if ac_mode == 1:
        state.input_limit = input_limit
        state.input_limit_effective = input_limit if anti_payloads is not None else sum(per_device)
    elif ac_mode == 2:
        state.output_limit = output_limit
        state.output_limit_effective = output_limit if anti_payloads is not None else sum(per_device)
    if not is_repeat:
        state.last_post_payload = payload

    raw_responses = await asyncio.gather(*tasks) if tasks else []
    if not tasks and record_no_dispatch is not None:
        record_no_dispatch("no_targets")
    post_results = list(zip(task_indices, raw_responses))
    record_post_results(state, cfg, post_results)
    for i, response in post_results:
        if i in waking_indices and not post_response_failed(response):
            devs[i].smart_mode = 1
            devs[i].standby_device = False
            devs[i].latest_power_cmd_zero_ts = 0.0
    responses = [public_post_response(response) for response in raw_responses]

    await manage_standby(state, clients, ac_mode, per_device, cfg, logger)

    return responses if responses else {"ack": "pong"}


# ── Internal helpers ───────────────────────────────────────────────────────────

def _soc_boundary_min_device_power(cfg: Config) -> int:
    return max(
        0,
        _int(getattr(cfg, "soc_boundary_min_device_power_watts", 100)),
    )


def _soc_boundary_command_indices(
    state: ProxyState,
    ac_mode: int,
    eligible: list[int],
    total_power: int,
    direction_caps: list[int],
    low_soc_diff_threshold: int,
) -> list[int]:
    if len(eligible) <= 1 or total_power <= 0:
        return list(eligible)

    devs = state.devices
    levels = [devs[idx].electric_level for idx in eligible]
    hold_idx: list[int] = []

    if ac_mode == 1:
        lowest = min(levels)
        min_soc_pct = effective_min_soc_pct(state)
        soc_diff = max(levels) - lowest
        if lowest <= min_soc_pct and soc_diff >= max(0, low_soc_diff_threshold):
            return [
                idx for idx in eligible
                if devs[idx].electric_level == lowest
            ]

        highest = max(levels)
        if highest > SOC_LOCKSTEP_HIGH_THRESHOLD:
            hold_idx = [
                idx for idx in eligible
                if devs[idx].electric_level == highest
            ]
    elif ac_mode == 2:
        lowest = min(levels)
        min_soc_pct = effective_min_soc_pct(state)
        if lowest <= min_soc_pct:
            hold_idx = [
                idx for idx in eligible
                if devs[idx].electric_level == lowest
            ]

    if not hold_idx or len(hold_idx) >= len(eligible):
        return list(eligible)

    command_idx = [idx for idx in eligible if idx not in hold_idx]
    capacity = sum(direction_caps[idx] for idx in command_idx)
    for idx in hold_idx:
        if total_power <= capacity:
            break
        if direction_caps[idx] > 0:
            command_idx.append(idx)
            capacity += direction_caps[idx]
    return command_idx


def _device_command_capacity(
    state: ProxyState,
    ac_mode: int,
    idx: int,
    fallback_max_power: int,
) -> int:
    fallback = max(0, _int(fallback_max_power))
    if idx < 0 or idx >= len(state.devices):
        return 0
    dev = state.devices[idx]
    if ac_mode == 1:
        device_limit = getattr(dev, "charge_max_limit", 0)
        state_limit = getattr(state, "max_power_in", 0)
    elif ac_mode == 2:
        device_limit = getattr(dev, "inverse_max_power", 0)
        state_limit = getattr(state, "max_power_out", 0)
    else:
        return 0
    return max(0, _int(device_limit) or fallback or _int(state_limit) or 800)


def _transition_active(state: ProxyState) -> bool:
    return (
        getattr(state, "forced_dual_transition_start_ts", 0.0) > 0
        or getattr(state, "single_to_dual_transition_start_ts", 0.0) > 0
        or getattr(state, "transition_start_ts", 0.0) > 0
    )


def _transition_original_device(state: ProxyState) -> int:
    if getattr(state, "forced_dual_transition_start_ts", 0.0) > 0:
        return getattr(state, "forced_dual_transition_original_device", 0)
    if getattr(state, "single_to_dual_transition_start_ts", 0.0) > 0:
        return getattr(state, "single_to_dual_transition_original_device", 0)
    return getattr(state, "transition_original_device", 0)


def _clear_transition_timers(state: ProxyState) -> None:
    state.transition_start_ts = 0.0
    state.single_to_dual_transition_start_ts = 0.0
    state.forced_dual_transition_start_ts = 0.0


def _transition_first_phase_fits_device_capacity(
    state: ProxyState,
    ac_mode: int,
    total_power: int,
    fallback_max_power: int,
    original_idx: int,
) -> bool:
    if not _transition_active(state) and total_power <= 0:
        return True
    capacity = _device_command_capacity(
        state, ac_mode, original_idx, fallback_max_power
    )
    first_phase_power = round(max(0, total_power) * 0.95)
    return first_phase_power <= capacity


def _enforce_device_command_capacities(
    per_device: list[int],
    state: ProxyState,
    ac_mode: int,
    fallback_max_power: int,
) -> list[int]:
    result = list(per_device)
    if not result:
        return result

    capacities = [
        _device_command_capacity(state, ac_mode, idx, fallback_max_power)
        for idx in range(len(result))
    ]
    surplus = 0
    for idx, power in enumerate(result):
        capped = min(max(0, _int(power)), capacities[idx])
        surplus += max(0, _int(power) - capped)
        result[idx] = capped

    if surplus <= 0:
        return result

    active_idx = [
        idx for idx in state.devices_active_idx
        if 0 <= idx < len(result) and result[idx] < capacities[idx]
    ]
    if not active_idx:
        active_idx = [
            idx for idx, capacity in enumerate(capacities)
            if result[idx] > 0 and result[idx] < capacity
        ]
    if not active_idx:
        return result

    weights = _soc_boundary_weights(state, ac_mode, active_idx)
    spare_capacities = [capacities[idx] - result[idx] for idx in active_idx]
    additions = _weighted_capped_int_distribution(
        surplus, weights, spare_capacities
    )
    for idx, addition in zip(active_idx, additions):
        result[idx] += addition
    return result


def _same_direction_power_command(power: int, ac_mode: int) -> bool:
    return (ac_mode == 1 and power > 0) or (ac_mode == 2 and power < 0)


def _power_ac_mode(props: dict, current_ac_mode: int) -> int:
    if "acMode" in props:
        return _int(props["acMode"])
    return current_ac_mode


def _record_device_power_command(dev, signed_power: int, now_ts: float) -> None:
    dev.has_power_allocation = True
    previous_power = dev.latest_power_cmd
    if signed_power != previous_power:
        dev.latest_power_cmd_change_ts = now_ts
        dev.power_recovery_since_ts = None
        if (
            signed_power * previous_power <= 0
            or abs(signed_power) - dev.power_shortfall_measured_watts < POWER_SHORTFALL_MIN_WATTS
        ):
            dev.power_shortfall_since_ts = None
    dev.latest_power_cmd = signed_power
    if signed_power == 0:
        if previous_power != 0 or dev.latest_power_cmd_zero_ts <= 0:
            dev.latest_power_cmd_zero_ts = now_ts
    else:
        dev.latest_power_cmd_zero_ts = 0.0


def _first_runtime_mode_key(props: dict) -> str | None:
    for key in ("equalMode", "alwaysDualMode", "dualModeDamper"):
        if key in props:
            return key
    return None


def _apply_runtime_mode_prop(key: str, value, state: ProxyState) -> None:
    if key == "equalMode":
        state.equal_mode = bool(_int(value))
    elif key == "alwaysDualMode":
        state.always_dual_mode = bool(_int(value))
    elif key == "dualModeDamper":
        state.dualmode_damper_enabled = bool(_int(value))


def _apply_aggregate_limit_props(
    props: dict,
    state: ProxyState,
    devs: list,
    eligible: list[int],
) -> dict[int, dict]:
    if not eligible:
        return {}
    overrides: dict[int, dict] = {idx: {} for idx in eligible}
    if "chargeMaxLimit" in props:
        command = _int(props.pop("chargeMaxLimit"))
        values = _split_aggregate_limit(command, _limit_split_caps(command, devs, "charge"))
        state.charge_max_limit_cmd = command
        state.charge_max_limit_effective = sum(values[idx] for idx in eligible)
        for idx in eligible:
            value = values[idx]
            overrides[idx]["chargeMaxLimit"] = value
            devs[idx].charge_max_limit = value
        state.max_power_in = max(
            (devs[idx].effective_charge_max_watts for idx in eligible),
            default=0,
        )
    if "inverseMaxPower" in props:
        command = _int(props.pop("inverseMaxPower"))
        values = _split_aggregate_limit(command, _limit_split_caps(command, devs, "discharge"))
        state.inverse_max_power_cmd = command
        state.inverse_max_power_effective = sum(values[idx] for idx in eligible)
        for idx in eligible:
            value = values[idx]
            overrides[idx]["inverseMaxPower"] = value
            devs[idx].inverse_max_power = value
        state.max_power_out = max(
            (devs[idx].effective_discharge_max_watts for idx in eligible),
            default=0,
        )
    return {idx: values for idx, values in overrides.items() if values}


def _power_payload_for_device(
    props: dict,
    ac_mode: int,
    pwr: int,
    invalid_direction: bool,
    *,
    include_ac_mode: bool = False,
) -> dict:
    dp: dict = {}
    if "acMode" in props or include_ac_mode:
        dp["acMode"] = ac_mode

    if invalid_direction:
        for key in ("inputLimit", "outputLimit"):
            if key in props:
                dp[key] = 0
        return dp

    if "inputLimit" in props:
        dp["inputLimit"] = pwr if ac_mode == 1 else 0
    elif ac_mode == 1:
        dp["inputLimit"] = pwr

    if "outputLimit" in props:
        dp["outputLimit"] = pwr if ac_mode == 2 else 0
    elif ac_mode == 2:
        dp["outputLimit"] = pwr

    if not dp:
        dp = {"inputLimit": 0, "outputLimit": 0}
    return dp


def _single_mode_damper_holds(
    power: int,
    state: ProxyState,
    upper: float,
    now_ts: float,
    cfg: Config,
) -> bool:
    excess = power - upper
    if excess <= 0 or excess > cfg.damper_amount:
        state.dualmode_damper_active = False
        return False
    if not state.dualmode_damper_active:
        state.dualmode_damper_active = True
        state.dualmode_damper_start_ts = now_ts
    return now_ts - state.dualmode_damper_start_ts < cfg.damper_timer


def _signed_power_cmd(ac_mode: int, power: int) -> int:
    if ac_mode == 1:
        return power
    if ac_mode == 2:
        return -power
    return 0


def _anti_pingpong_activation_active(
    state: ProxyState,
    cfg: Config,
    latest_power_cmd: int,
    invalid_direction: bool,
    force_all: bool,
    now_ts: float,
) -> bool:
    if (
        invalid_direction
        or force_all
        or not getattr(cfg, "anti_pingpong_enable", False)
        or latest_power_cmd == 0
    ):
        return False
    if activation_mode(cfg) == "smart":
        return bool(state.anti_pingpong_active)
    return threshold_active(state, cfg, latest_power_cmd, now_ts)


def _anti_pingpong_payloads(
    state: ProxyState,
    cfg: Config,
    ac_mode: int,
    per_device: list[int],
    reserve_power_by_idx: dict[int, int],
    now_ts: float,
) -> dict[int, dict]:
    desired: dict[int, dict] = {}
    for idx in state.anti_pingpong_service_idx:
        desired[idx] = _full_power_payload(ac_mode, per_device[idx])
    reserve_ac_mode = 2 if ac_mode == 1 else 1
    for idx, reserve_power in reserve_power_by_idx.items():
        desired[idx] = _full_power_payload(reserve_ac_mode, reserve_power)
    return apply_mode_switch_delay(state, cfg, desired, now_ts)


def _dominant_mode_delay_payloads(
    state: ProxyState,
    cfg: Config,
    ac_mode: int,
    per_device: list[int],
    invalid_direction: bool,
    force_all: bool,
    now_ts: float,
) -> dict[int, dict] | None:
    if (
        invalid_direction
        or force_all
        or not getattr(cfg, "anti_pingpong_enable", False)
        or getattr(state, "anti_pingpong_active", False)
        or ac_mode not in (1, 2)
    ):
        return None

    desired_sign = 1 if ac_mode == 1 else -1
    dominant_sign = dominant_power_sign(state, cfg, now_ts)
    if dominant_sign == 0 or dominant_sign == desired_sign:
        return None

    delay_ac_mode = 1 if dominant_sign > 0 else 2
    configured_delay_power = getattr(cfg, "anti_pingpong_reserve_power_watts", 40)
    payloads: dict[int, dict] = {}
    delayed_idx: list[int] = []
    for idx, power in enumerate(per_device):
        if power <= 0:
            continue
        delay_power = minimum_control_power_watts(
            state,
            configured_delay_power,
            delay_ac_mode,
            idx,
        )
        payloads[idx] = _delay_payload_for_device(
            delay_ac_mode,
            state.devices[idx].soc_limit,
            delay_power,
        )
        delayed_idx.append(idx)

    if not payloads:
        return None

    state.anti_pingpong_paused_idx = delayed_idx
    state.anti_pingpong_last_reason = (
        "dominant_charge_delay" if dominant_sign > 0 else "dominant_discharge_delay"
    )
    return payloads


def _full_power_payload(ac_mode: int, power: int) -> dict:
    if ac_mode == 1:
        return {"acMode": 1, "inputLimit": power, "outputLimit": 0}
    if ac_mode == 2:
        return {"acMode": 2, "inputLimit": 0, "outputLimit": power}
    return {"acMode": 0, "inputLimit": 0, "outputLimit": 0}


def _delay_payload_for_device(ac_mode: int, soc_limit: int, power: int) -> dict:
    if ac_mode == 1:
        return {"acMode": 1, "inputLimit": 0 if soc_limit == 1 else power, "outputLimit": 0}
    if ac_mode == 2:
        return {"acMode": 2, "inputLimit": 0, "outputLimit": 0 if soc_limit == 2 else power}
    return {"acMode": 0, "inputLimit": 0, "outputLimit": 0}


def _payload_signed_power(payload: dict) -> int:
    ac_mode = _int(payload.get("acMode", 0))
    if ac_mode == 1:
        return max(0, _int(payload.get("inputLimit", 0)))
    if ac_mode == 2:
        return -max(0, _int(payload.get("outputLimit", 0)))
    return 0


def _payload_signed_power_with_default(payload: dict, default_ac_mode: int) -> int:
    payload_with_mode = dict(payload)
    payload_with_mode["acMode"] = _int(payload_with_mode.get("acMode", default_ac_mode))
    return _payload_signed_power(payload_with_mode)


def _suppress_low_soc_charge_priority(
    state: ProxyState,
    cfg: Config,
    eligible: list[int],
    idx: int,
    payload: dict,
) -> bool:
    if _int(payload.get("inputLimit", 0)) <= 0:
        return False

    allowed = _low_soc_charge_priority_indices(
        state,
        eligible,
        getattr(cfg, "soc_boundary_low_power_change_diff", 1),
    )
    if idx in allowed:
        return False

    payload["inputLimit"] = 0
    state.anti_pingpong_paused_idx = [
        paused_idx for paused_idx in state.anti_pingpong_paused_idx
        if paused_idx != idx
    ]
    state.relay_saver_paused_idx = [
        paused_idx for paused_idx in state.relay_saver_paused_idx
        if paused_idx != idx
    ]
    _clear_relay_saver_device(state, idx)
    if not state.relay_saver_paused_idx and not state.relay_saver_until_ts_by_idx:
        state.relay_saver_last_reason = ""
    return True


def _low_soc_charge_priority_indices(
    state: ProxyState,
    eligible: list[int],
    low_soc_diff_threshold: int,
) -> set[int]:
    devs = state.devices
    valid = [idx for idx in eligible if 0 <= idx < len(devs)]
    if len(valid) <= 1:
        return set(valid)

    min_soc_pct = effective_min_soc_pct(state)
    levels = [devs[idx].electric_level for idx in valid]
    lowest = min(levels)
    if lowest > min_soc_pct:
        return set(valid)

    soc_diff = max(levels) - lowest
    if soc_diff < max(0, low_soc_diff_threshold):
        return set(valid)

    return {
        idx for idx in valid
        if devs[idx].electric_level == lowest
    }


def _desired_signed_power_by_device(
    ac_mode: int,
    per_device: list[int],
    anti_payloads: dict[int, dict] | None,
    anti_signed_power: list[int],
) -> list[int]:
    if anti_payloads is not None:
        return [
            anti_signed_power[idx] if idx in anti_payloads else 0
            for idx in range(len(per_device))
        ]
    return [_signed_power_cmd(ac_mode, power) for power in per_device]


def _relay_saver_payloads(
    state: ProxyState,
    cfg: Config,
    desired_signed_power: list[int],
    anti_payloads: dict[int, dict] | None,
    invalid_direction: bool,
    now_ts: float,
) -> dict[int, dict]:
    state.relay_saver_paused_idx = []
    if invalid_direction or not getattr(cfg, "relay_saver_enable", False):
        _clear_relay_saver_state(state)
        return {}

    anti_owned = set(anti_payloads or {})
    min_drop = max(0, int(getattr(cfg, "relay_saver_min_drop_watts", 900)))
    configured_min_power = getattr(cfg, "relay_saver_min_power_watts", 40)
    hold_seconds = max(0.0, float(getattr(cfg, "relay_saver_hold_seconds", 30)))
    payloads: dict[int, dict] = {}
    paused_idx: list[int] = []
    reason = ""

    for idx in list(getattr(state, "relay_saver_until_ts_by_idx", {}).keys()):
        if idx < 0 or idx >= state.device_count:
            _clear_relay_saver_device(state, idx)

    for idx in range(state.device_count):
        if idx in anti_owned:
            _clear_relay_saver_device(state, idx)
            continue

        desired = desired_signed_power[idx] if idx < len(desired_signed_power) else 0
        desired_sign = _power_sign(desired)
        until_ts = state.relay_saver_until_ts_by_idx.get(idx, 0.0)
        hold_sign = state.relay_saver_sign_by_idx.get(idx, 0)
        expired_hold = False

        if until_ts > now_ts and hold_sign != 0:
            hold_ac_mode = 1 if hold_sign > 0 else 2
            min_power = minimum_control_power_watts(
                state,
                configured_min_power,
                hold_ac_mode,
                idx,
            )
            if desired_sign == hold_sign and abs(desired) > min_power:
                _clear_relay_saver_device(state, idx)
                continue
            device_min_power = min(min_power, _cap_for_power_sign(state.devices[idx], hold_sign))
            if device_min_power <= 0:
                _clear_relay_saver_device(state, idx)
                continue
            payloads[idx] = _relay_saver_payload_for_sign(
                hold_sign, state.devices[idx].soc_limit, device_min_power
            )
            paused_idx.append(idx)
            reason = reason or "hold_active"
            continue

        if until_ts > 0:
            _clear_relay_saver_device(state, idx)
            reason = reason or "expired"
            expired_hold = True

        previous = _int(getattr(state.devices[idx], "latest_power_cmd", 0))
        previous_sign = _power_sign(previous)
        if expired_hold or previous_sign == 0:
            continue

        crosses_zero = desired_sign == 0 or desired_sign != previous_sign
        if not crosses_zero or abs(previous - desired) < min_drop:
            continue

        if hold_seconds <= 0:
            continue

        previous_ac_mode = 1 if previous_sign > 0 else 2
        min_power = minimum_control_power_watts(
            state,
            configured_min_power,
            previous_ac_mode,
            idx,
        )
        device_min_power = min(min_power, _cap_for_power_sign(state.devices[idx], previous_sign))
        if device_min_power <= 0:
            continue

        state.relay_saver_until_ts_by_idx[idx] = now_ts + hold_seconds
        state.relay_saver_sign_by_idx[idx] = previous_sign
        payloads[idx] = _relay_saver_payload_for_sign(
            previous_sign, state.devices[idx].soc_limit, device_min_power
        )
        paused_idx.append(idx)
        reason = (
            "large_drop_to_zero"
            if desired_sign == 0
            else "large_sign_change"
        )

    state.relay_saver_paused_idx = paused_idx
    active_until = any(
        until_ts > now_ts
        for until_ts in state.relay_saver_until_ts_by_idx.values()
    )
    if paused_idx or reason:
        state.relay_saver_last_reason = reason
    elif not active_until:
        state.relay_saver_last_reason = ""
    return payloads


def _relay_saver_payload_for_sign(sign: int, soc_limit: int, power: int) -> dict:
    ac_mode = 1 if sign > 0 else 2
    return _delay_payload_for_device(ac_mode, soc_limit, power)


def _clear_relay_saver_state(state: ProxyState) -> None:
    state.relay_saver_paused_idx = []
    state.relay_saver_until_ts_by_idx = {}
    state.relay_saver_sign_by_idx = {}
    state.relay_saver_last_reason = ""


def _clear_relay_saver_device(state: ProxyState, idx: int) -> None:
    state.relay_saver_until_ts_by_idx.pop(idx, None)
    state.relay_saver_sign_by_idx.pop(idx, None)


def _power_sign(power: int) -> int:
    if power > 0:
        return 1
    if power < 0:
        return -1
    return 0


def _cap_for_power_sign(dev, sign: int) -> int:
    if sign > 0:
        return max(0, _int(getattr(dev, "effective_charge_max_watts", 0)))
    if sign < 0:
        return max(0, _int(getattr(dev, "effective_discharge_max_watts", 0)))
    return 0


def _record_ac_mode_command(dev, payload: dict, now_ts: float) -> None:
    ac_mode = _int(payload.get("acMode", 0))
    if ac_mode not in (1, 2):
        return
    if dev.latest_ac_mode_cmd != ac_mode:
        dev.latest_ac_mode_change_ts = now_ts
    dev.latest_ac_mode_cmd = ac_mode


def _suppress_standby_post(dev, props: dict) -> bool:
    if not getattr(dev, "standby_device", False):
        return False
    power_zero = (
        ("inputLimit" in props or "outputLimit" in props)
        and _int(props.get("inputLimit", 0)) == 0
        and _int(props.get("outputLimit", 0)) == 0
    )
    wake_only = (
        "smartMode" in props
        and "inputLimit" not in props
        and "outputLimit" not in props
        and _int(props.get("smartMode", 0)) == 1
    )
    return power_zero or wake_only


def _select_devices_by_capacity(
    state: ProxyState,
    ac_mode: int,
    eligible: list[int],
    caps: list[int],
    watts: int,
    soc_diff_threshold: int,
) -> list[int]:
    ranked = _rank_active_devices(state, ac_mode, eligible)
    if ranked and not _low_soc_charge_tie_break(state, ac_mode, ranked):
        levels = [state.devices[idx].electric_level for idx in ranked]
        if max(levels) - min(levels) < soc_diff_threshold:
            ranked.sort(key=lambda idx: idx not in state.devices_active_idx)

    largest_first = sorted(ranked, key=lambda idx: caps[idx], reverse=True)
    required = max(1, watts - MIN_ADDITIONAL_DEVICE_WATTS + 1)
    capacity = 0
    for count, idx in enumerate(largest_first, start=1):
        capacity += caps[idx]
        if capacity >= required:
            # Keep the SoC order where possible, after minimising the number of devices.
            return list(next(
                group for group in combinations(ranked, count)
                if sum(caps[idx] for idx in group) >= min(watts, capacity)
            ))
    return ranked


def _low_soc_charge_tie_break(state: ProxyState, ac_mode: int, indices: list[int]) -> bool:
    return (
        ac_mode == 1
        and len(indices) > 1
        and any(state.devices[idx].electric_level <= effective_min_soc_pct(state) for idx in indices)
    )


def _rank_active_devices(state: ProxyState, ac_mode: int, indices: list[int]) -> list[int]:
    if _low_soc_charge_tie_break(state, ac_mode, indices):
        return sorted(indices, key=lambda idx: (
            state.devices[idx].electric_level,
            _previous_same_direction_power(state.devices[idx], ac_mode),
            idx,
        ))
    return sorted(
        indices, key=lambda idx: state.devices[idx].electric_level, reverse=ac_mode == 2,
    )


def _select_active_devices(
    state: ProxyState,
    ac_mode: int,
    cfg: Config,
    *,
    previous_active_count: int | None = None,
    eligible_indices: list[int] | None = None,
    soc_diff_threshold: int | None = None,
) -> None:
    """Choose which specific device indices are active based on SoC."""
    devs = state.devices
    eligible = (
        eligible_indices
        if eligible_indices is not None
        else list(range(state.device_count))
    )
    n = len(eligible)
    if n <= 0:
        state.devices_active_idx_previous = list(state.devices_active_idx)
        state.devices_active_idx = []
        state.device_active_count = 0
        return
    if state.device_active_count >= n:
        state.devices_active_idx_previous = list(state.devices_active_idx)
        state.devices_active_idx = list(eligible)
        state.device_active_count = n
        return

    selectable = [
        idx for idx in eligible
        if _device_can_accept_direction_power(state, idx, ac_mode)
    ]
    if not selectable:
        selectable = list(eligible)

    n = len(selectable)
    active_count = min(state.device_active_count, n)
    state.device_active_count = active_count
    if active_count <= 0:
        state.devices_active_idx_previous = list(state.devices_active_idx)
        state.devices_active_idx = []
        return
    min_soc_pct = effective_min_soc_pct(state)

    # Tighten hysteresis threshold near SoC boundaries
    diff_threshold = (
        soc_diff_threshold
        if soc_diff_threshold is not None
        else cfg.device_change_diff
    )
    at_boundary = any(devs[i].soc_limit == 2 for i in eligible) and any(
        devs[i].electric_level < min_soc_pct for i in eligible
    )
    if at_boundary or any(devs[i].soc_limit == 1 for i in eligible):
        diff_threshold = min(diff_threshold, 1)

    if active_count >= n:
        state.devices_active_idx_previous = list(state.devices_active_idx)
        state.devices_active_idx = list(selectable)
        return

    previous = [idx for idx in state.devices_active_idx if idx in selectable]

    low_soc_charge_tie_break = _low_soc_charge_tie_break(state, ac_mode, selectable)
    ranked = _rank_active_devices(state, ac_mode, selectable)

    if active_count == 1:
        best = ranked[0]
        current = state.single_mode_active_device
        if current not in selectable:
            current = best
            state.single_mode_active_device = best
        force_reselect = (
            previous_active_count is not None
            and previous_active_count != active_count
        ) or (
            n == 2 and all(devs[i].smart_mode == 0 for i in selectable)
        ) or (
            low_soc_charge_tie_break and best != current
        )
        if (
            abs(devs[best].electric_level - devs[current].electric_level)
            >= diff_threshold
            or force_reselect
        ):
            state.single_mode_active_device = best
        state.devices_active_idx = [state.single_mode_active_device]
    else:
        soc_values = [devs[i].electric_level for i in selectable]
        soc_diff = max(soc_values) - min(soc_values)
        should_reselect = (
            soc_diff >= diff_threshold
            or active_count != len(previous)
            or len(previous) != active_count
        )
        if should_reselect:
            state.devices_active_idx = ranked[:active_count]
        elif previous:
            state.devices_active_idx = previous
    state.devices_active_idx_previous = previous


def _previous_same_direction_power(dev, ac_mode: int) -> int:
    power = _int(getattr(dev, "latest_power_cmd", 0))
    if ac_mode == 1 and power > 0:
        return power
    if ac_mode == 2 and power < 0:
        return abs(power)
    return 0


def _calc_per_device_power(
    state: ProxyState,
    ac_mode: int,
    total_power: int,
    direction_caps: list[int],
    cfg: Config,
    *,
    soc_boundary_active: bool = False,
    capacity_only: bool = False,
) -> list[int]:
    """Calculate per-device power (W) using nonlinear SoC balancing."""
    devs = state.devices
    n = state.device_count
    active_idx = state.devices_active_idx
    min_soc_pct = effective_min_soc_pct(state)
    soc_set_pct = state.soc_set / 10.0

    avail = [0.0] * n
    for i in active_idx:
        dev = devs[i]
        if dev.soc_status == 1:
            avail[i] = 0.0
        elif ac_mode == 1:
            avail[i] = max(0.0, soc_set_pct - dev.electric_level)
        elif ac_mode == 2:
            avail[i] = max(0.0, dev.electric_level - min_soc_pct)

    active_avail = [avail[i] for i in active_idx]
    all_zero = sum(active_avail) == 0

    active_caps = [
        direction_caps[i] if i < len(direction_caps) else 0
        for i in active_idx
    ]

    if soc_boundary_active:
        max_active_cap = max(active_caps, default=0)
        command_capacities = active_caps if capacity_only else [
            _device_command_capacity(state, ac_mode, idx, max_active_cap)
            for idx in active_idx
        ]
        power_active = _distribute_soc_boundary_power(
            state, ac_mode, total_power, cfg, active_idx, command_capacities,
        )
    elif cfg.equal_mode or state.equal_mode or all_zero:
        power_active = split_equal_power(total_power, active_caps)
    elif capacity_only:
        weights = [
            headroom ** cfg.balancing_factor * cap
            for headroom, cap in zip(active_avail, active_caps)
        ]
        power_active = _weighted_capped_int_distribution(total_power, weights, active_caps)
    else:
        power_active = distribute_power(
            total_power, active_avail, active_caps, cfg.balancing_factor
        )

    # If headroom is zero for all devices, send 0 to avoid waking standby units
    if all_zero and not soc_boundary_active:
        power_active = [0] * len(active_idx)

    result = [0] * n
    for j, i in enumerate(active_idx):
        result[i] = power_active[j]
    return result


def _distribute_soc_boundary_power(
    state: ProxyState,
    ac_mode: int,
    total_power: int,
    cfg: Config,
    active_idx: list[int],
    command_capacities: list[int],
) -> list[int]:
    if not active_idx or total_power <= 0:
        return [0] * len(active_idx)

    minimums = [
        min(_soc_boundary_min_device_power(cfg), capacity)
        for capacity in command_capacities
    ]
    if total_power < sum(minimums):
        result = [0] * len(active_idx)
        remaining = total_power
        for pos, capacity in enumerate(command_capacities):
            result[pos] = min(capacity, remaining)
            remaining -= result[pos]
            if remaining <= 0:
                break
        return result

    base = list(minimums)
    remaining = total_power - sum(base)
    extra_capacities = [
        max(0, capacity - power)
        for capacity, power in zip(command_capacities, base)
    ]
    weights = _soc_boundary_weights(state, ac_mode, active_idx)
    extra = _weighted_capped_int_distribution(
        remaining, weights, extra_capacities
    )
    return [base_power + extra_power for base_power, extra_power in zip(base, extra)]


def _confirmed_power_shortfalls(state: ProxyState, ac_mode: int, timestamp: float) -> dict[int, int]:
    return {
        idx: dev.power_shortfall_measured_watts
        for idx, dev in enumerate(state.devices)
        if dev.excluded_since_ts <= 0
        and _same_direction_power_command(dev.latest_power_cmd, ac_mode)
        and dev.power_shortfall_since_ts is not None
        and dev.power_shortfall_sample_ts - dev.power_shortfall_since_ts >= POWER_SHORTFALL_SECONDS
        and timestamp - dev.power_shortfall_sample_ts <= POWER_REPORT_MAX_GAP_SECONDS
    }


def _fresh_power_report(dev: DeviceState, watts: int, timestamp: float) -> bool:
    return (
        abs(dev.latest_power_cmd) == watts
        and dev.power_shortfall_sample_ts >= dev.latest_power_cmd_change_ts
        and timestamp - dev.power_shortfall_sample_ts <= POWER_REPORT_MAX_GAP_SECONDS
    )


def _fixed_primary_recovered(state: ProxyState, watts: int, timestamp: float) -> bool:
    if state.fixed_setpoint_primary is None:
        return False
    dev = state.devices[state.fixed_setpoint_primary]
    return (
        _fresh_power_report(dev, watts, timestamp)
        and dev.power_recovery_since_ts is not None
        and dev.power_shortfall_sample_ts - dev.power_recovery_since_ts >= POWER_REPORT_POLL_SECONDS
    )


def _fixed_primary_support_watts(state: ProxyState, watts: int, timestamp: float) -> int:
    if state.fixed_setpoint_primary is None:
        return 0
    dev = state.devices[state.fixed_setpoint_primary]
    if _fresh_power_report(dev, watts, timestamp):
        if dev.power_shortfall_since_ts is not None:
            return watts - dev.power_shortfall_measured_watts
        if dev.power_recovery_since_ts is not None:
            return 0 if _fixed_primary_recovered(state, watts, timestamp) else min(
                state.fixed_setpoint_support_watts, POWER_SHORTFALL_MIN_WATTS
            )
    return state.fixed_setpoint_support_watts


def _force_all_devices(state: ProxyState, cfg: Config) -> bool:
    return cfg.equal_mode or cfg.always_dual_mode or state.equal_mode or state.always_dual_mode


def _use_fixed_setpoint(state: ProxyState, cfg: Config, timestamp: float) -> bool:
    since = state.round_setpoint_since_ts
    return (
        since is not None
        and timestamp - since >= _FIXED_SETPOINT_SECONDS
        and not _force_all_devices(state, cfg)
    )


def resume_power_command(state: ProxyState, cfg: Config, logger: Callable) -> None:
    """Adopt the power command that the devices still execute after a proxy restart.

    The devices keep their limits while the proxy restarts. Home Assistant sends a
    command only when the reported total differs from the wanted total, so it can stay
    silent for hours. Without this command the proxy cannot move power to another
    device when one is full, empty or unavailable.
    """
    if state.power_command_resume_checked:
        return
    if state.latest_power_message_ts > 0:
        state.power_command_resume_checked = True
        return
    eligible = eligible_device_indices(state, cfg)
    if not eligible or any(state.devices[idx].last_response is None for idx in eligible):
        return
    state.power_command_resume_checked = True

    powers = {
        idx: _reported_signed_power(state.devices[idx].last_response) for idx in eligible
    }
    active = [idx for idx, power in powers.items() if power]
    if not active or len({powers[idx] > 0 for idx in active}) > 1:
        return

    total = sum(powers.values())
    ac_mode = 1 if total > 0 else 2
    limit_key = "inputLimit" if ac_mode == 1 else "outputLimit"
    now_ts = now()
    state.last_post_payload = {"properties": {"acMode": ac_mode, limit_key: abs(total)}}
    state.latest_power_message_ts = now_ts
    state.latest_power_cmd = total
    state.ac_mode = ac_mode
    state.devices_active_idx_previous = list(active)
    state.devices_active_idx = list(active)
    state.device_active_count = len(active)
    state.single_mode_active_device = active[0]
    for idx, power in powers.items():
        _record_device_power_command(state.devices[idx], power, now_ts)
    logger(f"Resumed the running power command after startup: {total} W on {len(active)} device(s)")


def _reported_signed_power(report: dict) -> int:
    props = report.get("properties") or {}
    ac_mode = _int(props.get("acMode", 0))
    limit_key = {1: "inputLimit", 2: "outputLimit"}.get(ac_mode)
    return _signed_power_cmd(ac_mode, max(0, _int(props.get(limit_key, 0)))) if limit_key else 0


def power_control_repeat_payload(state: ProxyState, cfg: Config, timestamp: float) -> dict | None:
    if state.last_post_payload is None or state.latest_power_cmd == 0:
        return None
    limits = _confirmed_power_shortfalls(state, state.ac_mode, timestamp)
    previous = state.last_power_shortfall_limits
    same_shortfalls = limits.keys() == previous.keys() and all(
        abs(watts - previous[idx]) < POWER_SHORTFALL_MIN_WATTS for idx, watts in limits.items()
    )
    fixed = _use_fixed_setpoint(state, cfg, timestamp)
    primary = state.fixed_setpoint_primary
    expected_support = _fixed_primary_support_watts(state, abs(state.latest_power_cmd), timestamp)
    caps = _direction_caps(state, state.ac_mode) if primary is not None else []
    support_changed = primary is not None and (
        not expected_support
        or abs(expected_support - state.fixed_setpoint_support_watts) >= POWER_SHORTFALL_MIN_WATTS
        or any(
            state.devices[idx].excluded_since_ts > 0
            or not _device_can_accept_direction_power(state, idx, state.ac_mode)
            or abs(state.devices[idx].latest_power_cmd) > caps[idx]
            for idx in state.devices_active_idx
        )
    )
    if same_shortfalls and fixed == state.fixed_setpoint_active and not support_changed:
        allocation = state.last_shortfall_allocation
        if allocation is None:
            return None
        possible_power = allocation.base_power.copy()
        _compensate_power_shortfall(
            state, cfg, state.ac_mode, eligible_device_indices(state, cfg, current_ts=timestamp),
            caps or _direction_caps(state, state.ac_mode), allocation.target,
            possible_power, allocation.measured_limits,
        )
        previous_power = allocation.allocated_power
        if (
            sum(possible_power) == sum(previous_power)
            and sum(power > 0 for power in possible_power) >= sum(power > 0 for power in previous_power)
        ):
            return None
    props = state.last_post_payload.get("properties") or {}
    return {"properties": {key: value for key, value in props.items() if key in _POWER_KEYS}}


def _compensate_power_shortfall(
    state: ProxyState,
    cfg: Config,
    ac_mode: int,
    eligible: list[int],
    direction_caps: list[int],
    target: int,
    per_device: list[int],
    measured_limits: dict[int, int],
) -> int:
    missing = sum(max(0, per_device[idx] - watts) for idx, watts in measured_limits.items())
    if not missing:
        return 0

    allowed = (
        _low_soc_charge_priority_indices(state, eligible, cfg.soc_boundary_low_power_change_diff)
        if ac_mode == 1 else set(eligible)
    )
    recipients = [
        idx for idx in eligible
        if idx in allowed and idx not in measured_limits
        and direction_caps[idx] > per_device[idx]
        and _device_can_accept_direction_power(state, idx, ac_mode)
    ]
    remaining = max(0, target - sum(per_device) + missing)
    available = remaining
    active = [idx for idx in recipients if per_device[idx] > 0]
    additions = _weighted_capped_int_distribution(
        remaining,
        _soc_boundary_weights(state, ac_mode, active),
        [direction_caps[idx] - per_device[idx] for idx in active],
    )
    for idx, addition in zip(active, additions):
        per_device[idx] += addition
        remaining -= addition

    idle = sorted(
        (idx for idx in recipients if per_device[idx] == 0),
        key=lambda idx: (
            not _same_direction_power_command(state.devices[idx].latest_power_cmd, ac_mode),
            state.devices[idx].electric_level if ac_mode == 1 else -state.devices[idx].electric_level,
        ),
    )
    for idx in idle:
        if remaining <= 0:
            break
        power = min(remaining, direction_caps[idx])
        if (
            power < MIN_ADDITIONAL_DEVICE_WATTS
            and not _same_direction_power_command(state.devices[idx].latest_power_cmd, ac_mode)
        ):
            continue
        per_device[idx] = power
        remaining -= power

    # A previous recipient may still supply part of its command even if it is now limited.
    for idx, measured in measured_limits.items():
        if remaining <= 0:
            break
        if idx not in allowed or not _device_can_accept_direction_power(state, idx, ac_mode):
            continue
        cap = min(direction_caps[idx], abs(state.devices[idx].latest_power_cmd), target)
        useful = min(measured, cap) - per_device[idx]
        if useful <= 0:
            continue
        addition = min(remaining, useful)
        per_device[idx] = cap if addition == useful else per_device[idx] + addition
        remaining -= addition
    return available - remaining


def _soc_boundary_weights(
    state: ProxyState,
    ac_mode: int,
    active_idx: list[int],
) -> list[float]:
    levels = [state.devices[idx].electric_level for idx in active_idx]
    if not levels:
        return []
    if ac_mode == 1:
        target = max(levels)
        return [max(0.0, target - level) + 1.0 for level in levels]
    if ac_mode == 2:
        target = min(levels)
        return [max(0.0, level - target) + 1.0 for level in levels]
    return [1.0] * len(active_idx)


def _weighted_capped_int_distribution(
    total_power: int,
    weights: list[float],
    capacities: list[int],
) -> list[int]:
    n = len(weights)
    if n == 0 or total_power <= 0:
        return [0] * n

    capacities = [max(0, _int(capacity)) for capacity in capacities]
    total_capacity = sum(capacities)
    target_total = min(total_power, total_capacity)
    if target_total <= 0:
        return [0] * n

    weights = [max(0.0, float(weight)) for weight in weights]
    allocation = [0.0] * n
    remaining = float(target_total)

    for _ in range(n + 1):
        open_idx = [
            idx for idx, capacity in enumerate(capacities)
            if allocation[idx] < capacity
        ]
        if not open_idx or remaining < 0.5:
            break
        open_weight = sum(weights[idx] for idx in open_idx)
        use_equal_weight = open_weight <= 0
        if open_weight <= 0:
            open_weight = float(len(open_idx))

        distributed = 0.0
        for idx in open_idx:
            weight = 1.0 if use_equal_weight else weights[idx]
            addition = remaining * (weight / open_weight)
            actual = min(addition, capacities[idx] - allocation[idx])
            allocation[idx] += actual
            distributed += actual
        if distributed < 0.5:
            break
        remaining -= distributed

    result = [min(int(value), capacities[idx]) for idx, value in enumerate(allocation)]
    remainder = target_total - sum(result)
    order = sorted(
        range(n),
        key=lambda idx: (
            allocation[idx] - int(allocation[idx]),
            weights[idx],
            -idx,
        ),
        reverse=True,
    )
    while remainder > 0:
        changed = False
        for idx in order:
            if result[idx] >= capacities[idx]:
                continue
            result[idx] += 1
            remainder -= 1
            changed = True
            if remainder <= 0:
                break
        if not changed:
            break
    return result


def _direction_caps(state: ProxyState, ac_mode: int) -> list[int]:
    caps: list[int] = []
    for dev in state.devices:
        if ac_mode == 1:
            caps.append(max(0, _int(getattr(dev, "effective_charge_max_watts", 0))))
        elif ac_mode == 2:
            caps.append(max(0, _int(getattr(dev, "effective_discharge_max_watts", 0))))
        else:
            caps.append(0)
    return caps


def _split_aggregate_limit(command: int, caps: list[int]) -> list[int]:
    if not caps:
        return []
    per = max(0, _int(command)) // len(caps)
    result = [min(per, max(0, _int(cap))) for cap in caps]
    surplus = (per * len(caps)) - sum(result)
    while surplus > 0:
        open_indices = [
            idx for idx, cap in enumerate(caps)
            if result[idx] < max(0, _int(cap))
        ]
        if not open_indices:
            break
        share = max(1, surplus // len(open_indices))
        distributed = 0
        for idx in open_indices:
            room = max(0, _int(caps[idx])) - result[idx]
            addition = min(share, room, surplus - distributed)
            if addition <= 0:
                continue
            result[idx] += addition
            distributed += addition
            if distributed >= surplus:
                break
        if distributed <= 0:
            break
        surplus -= distributed
    return result


def _limit_split_caps(command: int, devs: list, direction: str) -> list[int]:
    """Return the highest share of an aggregate limit that each device may receive.

    A device reports the limit that the proxy wrote earlier, so a reported limit
    says nothing about what the hardware can do. Without a configured cap a device
    gets at most an equal share. Unavailable devices keep their share, so the
    remaining devices never receive a higher limit because one is missing.
    """
    equal_share = command // max(1, len(devs))
    configured = [
        dev.configured_charge_max_watts
        if direction == "charge"
        else dev.configured_discharge_max_watts
        for dev in devs
    ]
    return [equal_share if cap is None else cap for cap in configured]


def _device_can_accept_direction_power(
    state: ProxyState,
    idx: int,
    ac_mode: int,
) -> bool:
    if idx < 0 or idx >= len(state.devices):
        return False
    dev = state.devices[idx]
    if dev.soc_status == 1:
        return False
    if ac_mode == 1:
        return (
            dev.soc_limit != 1
            and dev.electric_level < state.soc_set / 10.0
            and dev.effective_charge_max_watts > 0
        )
    if ac_mode == 2:
        return (
            dev.soc_limit != 2
            and dev.electric_level > effective_min_soc_pct(state)
            and dev.effective_discharge_max_watts > 0
        )
    return False


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
