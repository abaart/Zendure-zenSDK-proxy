---
title: "Zendure proxy v0.1.36"
summary: "Use one Zendure for a low power when Zendures are more than 90 percent full."
---

**Important:** Keep AppDaemon `production_mode: true` in `appdaemon.yaml`.
After updating through HACS, restart the AppDaemon add-on manually.

## Problem statement

With one Zendure above 90 percent SoC, the proxy divided every command over as
many Zendures as possible, with at least 100 W per Zendure. A command of about
300 W then used three Zendures. Every active Zendure has a fixed conversion
loss, so the round-trip efficiency became lower.

## Solution

A high SoC no longer changes the number of active Zendures. The proxy uses the
same selection above 90 percent SoC as below 90 percent SoC. A command of 317 W
with Zendures at 97, 72 and 97 percent SoC now uses one Zendure. Discharging
starts with the fullest Zendures and charging starts with the emptiest Zendure.

## Implementation notes

- `soc_boundary_lockstep_active()` only returns `True` when a Zendure is at or
  below `minSoc`, with a minimum boundary of 10 percent. The behavior at a low
  SoC is unchanged.
- `soc_boundary_min_device_power_watts` and `soc_boundary_low_power_change_diff`
  no longer affect commands above 90 percent SoC.
- Relay saver can now also work above 90 percent SoC.
- `single_mode_upperlimit_percent` and `single_mode_lowerlimit_percent` decide
  when another Zendure starts or stops.

## Verification

- `python3 -m compileall -q apps/Zendure-zenSDK-proxy`
- `PYTHONPATH=apps/Zendure-zenSDK-proxy python3 -c 'import zendure_proxy; print(zendure_proxy.ZendureProxy, zendure_proxy.PROXY_VERSION)'` (with a stub for `appdaemon`)
- `python3 -m unittest discover -s tests` (105 passed)
- `python3 -m pytest -q` (231 passed)
- `git diff --cached --check`
