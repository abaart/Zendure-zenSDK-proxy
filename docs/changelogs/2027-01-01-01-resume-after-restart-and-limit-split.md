---
title: "Zendure proxy v0.1.35"
summary: "Resume the running power command after a proxy restart and let raised total limits reach every Zendure."
---

**Important:** Keep AppDaemon `production_mode: true` in `appdaemon.yaml`.
After updating through HACS, restart the AppDaemon add-on manually.

## Problem statement

After an AppDaemon restart, the proxy forgot the last power command. The
Zendures continued with their last limits, and Home Assistant sent nothing
because the reported total still matched the wanted total. The proxy could then
not move power to another Zendure. With a fixed charge command, one Zendure
could stay empty for hours while the other Zendures became full.

A temporary lower total `chargeMaxLimit` or `inverseMaxPower` also stayed in
effect. The proxy treated the lower limit per Zendure as the hardware maximum.
After a change from 1300 W to 3000 W for three Zendures, every Zendure stayed at
433 W while the proxy reported 3000 W (issue #2).

## Solution

After a restart, the proxy reads the command that the Zendures still execute and
continues to manage that command. A new command from Home Assistant always
replaces the resumed command.

When Home Assistant writes a new total limit, the proxy divides that total again
without using the earlier, lower limits. Three Zendures with a total of 3000 W
each receive 1000 W.

## Implementation notes

- `resume_power_command()` runs once, after every available Zendure has
  reported. The function resumes nothing when all Zendures are idle, when
  Zendures work in opposite directions, or when Home Assistant has already sent
  a command.
- `_limit_split_caps()` uses `charge_max_watts` and `discharge_max_watts` from
  `apps.yaml`. Without these settings, a Zendure receives at most an equal share
  of the total. An unavailable Zendure keeps its share.
- Set `charge_max_watts` and `discharge_max_watts` when your Zendures have
  different maximum powers.

## Verification

- `python3 -m compileall -q apps/Zendure-zenSDK-proxy`
- `PYTHONPATH=apps/Zendure-zenSDK-proxy python3 -c 'import zendure_proxy; print(zendure_proxy.ZendureProxy, zendure_proxy.PROXY_VERSION)'` (with a stub for `appdaemon`)
- `python3 -m unittest discover -s tests` (105 passed)
- `python3 -m pytest -q` (235 passed)
- `git diff --cached --check`
