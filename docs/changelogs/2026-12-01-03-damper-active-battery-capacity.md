---
title: "Zendure proxy v0.1.34"
summary: "Let the active Zendure use its available discharge capacity during the dual-mode damper period."
---

**Important:** Keep AppDaemon `production_mode: true` in `appdaemon.yaml`.
After updating through HACS, restart the AppDaemon add-on manually.

## Problem statement

Home Assistant users who enable the dual-mode damper can see avoidable grid
import during a brief power peak. The proxy limited the active battery to the
threshold used to decide when to bring another battery online. With an 85%
threshold and an 800 W battery, that left 120 W of available output unused.

## Solution

During the damper period, the active Zendure can cover the request up to its
effective discharge capacity. An 800 W battery can cover a 750 W request or
supply 800 W toward a larger request while the damper holds the selection.

## Implementation notes

`execute_post()` uses the configured percentage to start the damper timer.
During the hold, it caps the request at the active device's effective limit
and keeps that device selected for normal power allocation. Confirmed
underdelivery can still trigger the existing shortfall compensation.

## Verification

- `python3 -m compileall -q apps/Zendure-zenSDK-proxy`
- `PYTHONPATH=apps/Zendure-zenSDK-proxy python3 -c 'import zendure_proxy; print(zendure_proxy.ZendureProxy, zendure_proxy.PROXY_VERSION)'`
- `python3 -m unittest discover -s tests` (103 passed)
- `python3 -m pytest -q` (230 passed)
- `git diff --cached --check`
