---
title: "Zendure proxy v0.1.32"
summary: "Healthy batteries keep reporting during a slow read, fixed power targets retain helper output, and Home Assistant distinguishes three GET outcomes."
---

**Important:** Keep AppDaemon `production_mode: true` in `appdaemon.yaml`.
After updating through HACS, restart the AppDaemon add-on manually.

## Problem statement

A delayed read from one battery could hold up reports and writes for the whole
pool. At a fixed charge or discharge target, rotating the primary battery could
drop a working helper and start the deficit timer again. Cache and timeout
counts made these events difficult to diagnose.

## Solution

Home Assistant users can see which battery reports are fresh, keep sending
commands to healthy batteries during a slow read, and check how often the proxy
returned partial data, answered a timed-out request from cache, or had no usable
answer. A fixed power target carries measured helper output across a primary
battery change. Fresh AC measurements let the proxy reduce and retire support.

## Implementation notes

Incoming reports, periodic refreshes and startup discovery share one read per
device. Cached readings expire per device. Write commands, automatic power
repeats and standby actions share write ordering. The AppDaemon metrics page
lists the new counters under **Cache And Fallback**. Device logs give the slot,
HTTP method, failure type and duration, followed by periodic failure summaries
and a recovery message.

This release also packages the dashboard views, RSSI reporting, network
watchdog example and fixed-setpoint support added to main since v0.1.31.

## Verification

- `python3 -m compileall -q apps/Zendure-zenSDK-proxy`
- `PYTHONPATH=apps/Zendure-zenSDK-proxy python3 -c 'import zendure_proxy; print(zendure_proxy.ZendureProxy, zendure_proxy.PROXY_VERSION)'`
- `python3 -m unittest discover -s tests` (94 passed)
- `python3 -m pytest -q` (216 passed)
- `git diff --check`
