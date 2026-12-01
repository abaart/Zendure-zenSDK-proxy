---
title: "Zendure proxy v0.1.33"
summary: "Recover missing power with available helpers and inspect the commands and replies for each battery."
---

**Important:** Keep AppDaemon `production_mode: true` in `appdaemon.yaml`.
After updating through HACS, restart the AppDaemon add-on manually.

## Problem statement

A battery could recover while a fixed power target stayed short. Home Assistant
could also show an older reported limit in place of a new zero command, making
it difficult to tell what the proxy sent and how the battery replied.

## Solution

Home Assistant users can compare the last power command sent with the limit
reported by each battery. The new POST diagnostics show the reason for each
type of write, counts of repeated identical attempts and the device reply.
Overlapping reads and writes now both count as active until each finishes.

## Implementation notes

- The proxy recalculates helper output when available capacity can change the
  allocation. A residual of 1–4 W can be left uncovered to keep an idle battery
  asleep. The measured shortfall threshold remains 25 W for 60 seconds.
- A malformed reading such as a null state of charge fails the affected
  device's read. Other slots can still supply fresh data.
- The sent-command sensor starts as unknown after a restart. It records
  transmission, including 0 W. The reported-limit sensor tracks the device's
  last usable report. An explicit rejection leaves the previous standby or wake
  state intact.

## Verification

- `python3 -m compileall -q apps/Zendure-zenSDK-proxy`
- `PYTHONPATH=apps/Zendure-zenSDK-proxy python3 -c 'import zendure_proxy; print(zendure_proxy.ZendureProxy, zendure_proxy.PROXY_VERSION)'`
- `python3 -m unittest discover -s tests` (103 passed)
- `python3 -m pytest -q` (230 passed)
- `git diff --cached --check`
