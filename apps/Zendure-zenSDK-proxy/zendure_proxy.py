"""
ZendureProxy – AppDaemon entry point.

Responsibilities:
  * Load configuration and initialise shared state.
  * Start the aiohttp HTTP server.
  * Register AppDaemon HTTP API endpoints for Home Assistant automations.
  * Accept incoming HA requests, enqueue them, return futures to callers.
  * Run the background queue-processor loop that drives GET/POST execution.
  * Wire together all the other modules; contain no business logic itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import inspect
import json
import math
from pathlib import Path
import time
from typing import Any, Optional

import aiohttp
import aiohttp.web
import appdaemon.plugins.hass.hassapi as hass

from zendure_proxy_config import Config, load_config
from zendure_proxy_device_client import DeviceClient
from zendure_proxy_get_handler import (
    UpstreamReportPending,
    UpstreamReportUnavailable,
    build_combined_response,
    cached_get_response,
    execute_get,
)
from zendure_proxy_ha_sensors import build_proxy_ha_sensors
from zendure_proxy_anti_pingpong import (
    activation_mode,
    reserve_discharge_capacity_watts,
    smart_evaluate_window,
    smart_sample_grid_power,
)
from zendure_proxy_health import (
    eligible_device_indices,
)
from zendure_proxy_logging import ProxyFileLogger, render_log_dashboard
from zendure_proxy_metrics import MetricsRegistry, render_metrics_dashboard
from zendure_proxy_mqtt_discovery import mqtt_sensor_config, mqtt_sensor_topics
from zendure_proxy_publication import SensorPublications
from zendure_proxy_post_handler import (
    execute_post,
    power_control_repeat_payload,
    resume_power_command,
)
from zendure_proxy_power import POWER_REPORT_POLL_SECONDS, PROXY_VERSION, now
from zendure_proxy_queue import RequestQueue
from zendure_proxy_state import DeviceState, ProxyState
from zendure_proxy_standby import manage_standby


class ZendureProxy(hass.Hass):
    """AppDaemon app: async HTTP proxy between Home Assistant and Zendure devices."""

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    async def initialize(self) -> None:
        self._cfg: Config = load_config(self.args)
        self._file_logger: Optional[ProxyFileLogger] = self._create_file_logger()
        self._mqtt_api = await self._resolve_appdaemon_result(self._get_mqtt_api())
        self._mqtt_sensor_error_logged = False
        self._metrics = MetricsRegistry(len(self._cfg.device_ips))
        self._proxy_ha_sensor_owned_entities: set[str] = set()
        self._proxy_ha_health_states: dict[int, str] | None = None
        self._proxy_ha_sensor_refresh_in_progress = False
        self._sensor_publications = SensorPublications()
        self._sensor_publish_lock = asyncio.Lock()
        self._report_publish_lock = asyncio.Lock()
        self._mqtt_discovery_configs = {}
        self._mqtt_published_entities = set()
        self._mqtt_connected = None
        self._mqtt_connection_handle = None
        if self._mqtt_api is not None:
            try:
                self._mqtt_connection_handle = await self._resolve_appdaemon_result(
                    self._mqtt_api.listen_event(
                        self._mqtt_connection_changed, "MQTT_MESSAGE", state="Connected", topic=None
                    )
                )
            except Exception as exc:
                self._proxy_log(f"MQTT reconnect listener failed: {exc}", level="WARNING")
        await self._restore_metrics_counters_from_ha()

        self._state = ProxyState(
            device_count=len(self._cfg.device_ips),
            devices=[
                DeviceState(
                    ip=ip,
                    configured_charge_max_watts=(
                        self._cfg.device_power_limits[idx].charge_max_watts
                        if idx < len(self._cfg.device_power_limits)
                        else None
                    ),
                    configured_discharge_max_watts=(
                        self._cfg.device_power_limits[idx].discharge_max_watts
                        if idx < len(self._cfg.device_power_limits)
                        else None
                    ),
                )
                for idx, ip in enumerate(self._cfg.device_ips)
            ],
            equal_mode=self._cfg.equal_mode,
            always_dual_mode=self._cfg.always_dual_mode,
            dualmode_damper_enabled=self._cfg.damper_enable,
            startup_ts=now(),
        )
        self._clients: list[DeviceClient] = [
            DeviceClient(
                ip,
                self._proxy_log,
                self._metrics,
                idx,
                request_timeout=self._cfg.zendure_request_timeout,
                on_power_command_sent=self._state.devices[idx].record_sent_power_command,
                separate_get_post_connections=(
                    self._cfg.separate_get_post_connections
                ),
                idle_connection_close_seconds=(
                    self._cfg.idle_connection_close_seconds
                ),
            )
            for idx, ip in enumerate(self._cfg.device_ips)
        ]
        self._queue = RequestQueue()

        self._processor_task = asyncio.ensure_future(self._processor())
        if not self._cfg.proxy_ha_sensors_enabled:
            self._serial_init_task = asyncio.create_task(self._init_serial_numbers())

        self._report_endpoint_handle = await self._resolve_appdaemon_result(self.register_endpoint(
            self._api_report, "zendure_proxy_report"
        ))
        self._write_endpoint_handle = await self._resolve_appdaemon_result(self.register_endpoint(
            self._api_write, "zendure_proxy_write"
        ))
        self._gielz_endpoint_handle = await self._resolve_appdaemon_result(self.register_endpoint(
            self._api_gielz_compat, "zendure_proxy"
        ))
        if self._cfg.log_dashboard_enabled:
            self._logs_route_handle = await self._resolve_appdaemon_result(self.register_route(
                self._logs_dashboard, self._cfg.log_dashboard_route
            ))
        if self._cfg.metrics_enabled and self._cfg.metrics_dashboard_enabled:
            self._metrics_route_handle = await self._resolve_appdaemon_result(self.register_route(
                self._metrics_dashboard, self._cfg.metrics_dashboard_route
            ))
        if self._cfg.diagnostics_dashboard_enabled:
            self._diagnostics_route_handle = await self._resolve_appdaemon_result(self.register_route(
                self._diagnostics_dashboard, self._cfg.diagnostics_dashboard_route
            ))
        if self._cfg.metrics_enabled and self._cfg.metrics_ha_sensors_enabled:
            self._metrics_sensor_timer = await self._resolve_appdaemon_result(self.run_every(
                self._publish_metrics_sensors,
                "now",
                min(self._cfg.metrics_ha_sensors_interval, 10),
            ))
        if self._cfg.proxy_ha_sensors_enabled and self._cfg.device_ips:
            self._proxy_ha_sensor_refresh_timer = await self._resolve_appdaemon_result(self.run_every(
                self._refresh_proxy_ha_sensors,
                "now",
                300,
            ))
        if self._cfg.proxy_ha_sensors_enabled or self._cfg.metrics_ha_sensors_enabled:
            self._sensor_heartbeat_timer = await self._resolve_appdaemon_result(self.run_every(
                self._publish_sensor_heartbeats, "now", 60,
            ))
        if len(self._cfg.device_ips) > 1:
            self._standby_check_timer = await self._resolve_appdaemon_result(self.run_every(
                self._standby_check,
                "now",
                10,
            ))
        if (
            self._cfg.anti_pingpong_enable
            and activation_mode(self._cfg) == "smart"
        ):
            await self._resolve_anti_pingpong_grid_power_entity()
            self._anti_pingpong_sample_timer = await self._resolve_appdaemon_result(self.run_every(
                self._anti_pingpong_sample_grid_power,
                "now",
                self._cfg.anti_pingpong_smart_sample_interval_seconds,
            ))
            self._anti_pingpong_eval_timer = await self._resolve_appdaemon_result(self.run_every(
                self._anti_pingpong_evaluate_smart,
                "now",
                self._cfg.anti_pingpong_smart_evaluate_interval_seconds,
            ))
        await self._start_server()

        if not self._cfg.device_ips:
            self._proxy_log(
                "WARNING: no Zendure IPs configured - proxy will not function",
                level="WARNING",
            )
        else:
            for warning in self._cfg.config_warnings:
                self._proxy_log(f"Configuration warning: {warning}", level="WARNING")
            self._proxy_log(
                f"Zendure proxy {PROXY_VERSION} started | "
                f"port={self._cfg.server_port} | "
                "api_endpoints=['zendure_proxy_report', 'zendure_proxy_write', "
                "'zendure_proxy'] | "
                f"log_dashboard=/app/{self._cfg.log_dashboard_route} | "
                f"metrics_dashboard=/app/{self._cfg.metrics_dashboard_route} | "
                f"devices={self._cfg.device_ips}"
            )

    async def terminate(self) -> None:
        if getattr(self, "_mqtt_connection_handle", None):
            await self._resolve_appdaemon_result(
                self._mqtt_api.cancel_listen_event(self._mqtt_connection_handle)
            )
        if getattr(self, "_sensor_heartbeat_timer", None):
            await self._resolve_appdaemon_result(
                self.cancel_timer(self._sensor_heartbeat_timer, silent=True)
            )
        if getattr(self, "_anti_pingpong_eval_timer", None):
            await self.cancel_timer(self._anti_pingpong_eval_timer, silent=True)
        if getattr(self, "_anti_pingpong_sample_timer", None):
            await self.cancel_timer(self._anti_pingpong_sample_timer, silent=True)
        if getattr(self, "_standby_check_timer", None):
            await self.cancel_timer(self._standby_check_timer, silent=True)
        if getattr(self, "_metrics_sensor_timer", None):
            await self.cancel_timer(self._metrics_sensor_timer, silent=True)
        if getattr(self, "_proxy_ha_sensor_refresh_timer", None):
            await self.cancel_timer(
                self._proxy_ha_sensor_refresh_timer,
                silent=True,
            )
        if getattr(self, "_diagnostics_route_handle", None):
            await self.deregister_route(self._diagnostics_route_handle)
        if getattr(self, "_metrics_route_handle", None):
            await self.deregister_route(self._metrics_route_handle)
        if getattr(self, "_logs_route_handle", None):
            await self.deregister_route(self._logs_route_handle)
        if getattr(self, "_report_endpoint_handle", None):
            await self.deregister_endpoint(self._report_endpoint_handle)
        if getattr(self, "_write_endpoint_handle", None):
            await self.deregister_endpoint(self._write_endpoint_handle)
        if getattr(self, "_gielz_endpoint_handle", None):
            await self.deregister_endpoint(self._gielz_endpoint_handle)
        if hasattr(self, "_runner"):
            await self._runner.cleanup()
        serial_task = getattr(self, "_serial_init_task", None)
        if serial_task is not None:
            serial_task.cancel()
            await asyncio.gather(serial_task, return_exceptions=True)
        if hasattr(self, "_processor_task"):
            self._processor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._processor_task
        for device in getattr(self, "_state", ProxyState()).devices:
            if device.standby_task and not device.standby_task.done():
                device.standby_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await device.standby_task
                device.standby_task = None
        for client in self._clients:
            await client.close()
        self._proxy_log("Zendure proxy stopped")
        if self._file_logger is not None:
            self._file_logger.close()

    # -- Logging ---------------------------------------------------------------

    def _create_file_logger(self) -> Optional[ProxyFileLogger]:
        if not self._cfg.log_file_enabled:
            return None

        log_path = self._cfg.log_file_path or str(
            Path(__file__).resolve().parents[2] / "logs" / "zendure_proxy.log"
        )
        try:
            return ProxyFileLogger(
                log_path,
                self._cfg.log_file_max_bytes,
                self._cfg.log_file_backup_count,
            )
        except Exception as exc:
            self.log(f"Could not start Zendure proxy file logger: {exc}", level="WARNING")
            return None

    def _proxy_log(self, message: str, level: str = "INFO", **kwargs) -> None:
        self.log(message, level=level, **kwargs)
        if self._file_logger is not None:
            self._file_logger.log(message, level)

    def _debug_capture_payload(
        self,
        message_type: str,
        direction: str,
        payload: dict,
    ) -> None:
        if not self._cfg.debug_payload_capture_enabled:
            return
        captured = {
            "debug_message_type": message_type,
            "debug_direction": direction,
            "debug_timestamp": int(time.time()),
            "debug_payload": payload,
        }
        line = json.dumps(captured, ensure_ascii=False, sort_keys=True)
        if self._file_logger is not None:
            self._file_logger.log(line, "DEBUG")
        else:
            self.log(line, level="DEBUG")

    async def _get_mqtt_api(self):
        if not self._cfg.proxy_ha_sensors_mqtt_discovery_enabled:
            return None
        try:
            return await self._resolve_appdaemon_result(self.get_plugin_api("MQTT"))
        except Exception as exc:
            self.log(
                "Could not start MQTT discovery for Zendure proxy sensors; "
                f"falling back to AppDaemon set_state sensors: {exc}",
                level="WARNING",
            )
            return None

    async def _resolve_anti_pingpong_grid_power_entity(self) -> str:
        configured = self._cfg.anti_pingpong_grid_power_entity
        if configured:
            self._state.anti_pingpong_grid_power_entity_resolved = configured
            self._state.anti_pingpong_grid_power_entity_source = "config"
            return configured

        if not self._cfg.anti_pingpong_grid_power_autodiscover:
            return ""

        try:
            raw_entity = await self._resolve_appdaemon_result(
                self.get_state("input_text.afwijkende_p1_sensor")
            )
        except Exception:
            raw_entity = None
        candidate = str(raw_entity or "").strip()
        if self._valid_ha_entity_id(candidate) and await self._ha_entity_exists(candidate):
            self._state.anti_pingpong_grid_power_entity_resolved = candidate
            self._state.anti_pingpong_grid_power_entity_source = (
                "input_text.afwijkende_p1_sensor"
            )
            return candidate

        homewizard = "sensor.homewizard_p1_vermogen"
        if await self._ha_entity_exists(homewizard):
            self._state.anti_pingpong_grid_power_entity_resolved = homewizard
            self._state.anti_pingpong_grid_power_entity_source = homewizard
            return homewizard

        if not getattr(self, "_anti_pingpong_grid_warning_logged", False):
            self._proxy_log(
                "Reserve mode smart calculation could not find a P1 power entity; "
                "set anti_pingpong_grid_power_entity or configure "
                "input_text.afwijkende_p1_sensor / sensor.homewizard_p1_vermogen",
                level="WARNING",
            )
            self._anti_pingpong_grid_warning_logged = True
        return ""

    async def _ha_entity_exists(self, entity_id: str) -> bool:
        if not self._valid_ha_entity_id(entity_id):
            return False
        try:
            value = await self._resolve_appdaemon_result(self.get_state(entity_id))
        except Exception:
            return False
        return value is not None and value not in ("unknown", "unavailable", "")

    @staticmethod
    def _valid_ha_entity_id(value: str) -> bool:
        if value in ("", "unknown", "unavailable", "none"):
            return False
        return "." in value and " " not in value

    async def _anti_pingpong_sample_grid_power(self, _kwargs=None) -> None:
        if not self._cfg.anti_pingpong_enable or activation_mode(self._cfg) != "smart":
            return
        entity_id = self._state.anti_pingpong_grid_power_entity_resolved
        if not entity_id:
            entity_id = await self._resolve_anti_pingpong_grid_power_entity()
        if not entity_id:
            return
        try:
            raw_value = await self._resolve_appdaemon_result(self.get_state(entity_id))
            grid_power = float(raw_value)
        except Exception as exc:
            self._proxy_log(
                f"Reserve mode smart sample failed for {entity_id}: {exc}",
                level="WARNING",
            )
            return
        if not self._cfg.anti_pingpong_grid_power_import_positive:
            grid_power *= -1
        smart_sample_grid_power(self._state, self._cfg, grid_power, now())

    async def _anti_pingpong_evaluate_smart(self, _kwargs=None) -> None:
        if not self._cfg.anti_pingpong_enable or activation_mode(self._cfg) != "smart":
            return
        eligible = eligible_device_indices(self._state, self._cfg)
        reserve_capacity = reserve_discharge_capacity_watts(
            self._state, self._cfg, eligible
        )
        smart_evaluate_window(self._state, self._cfg, reserve_capacity, now())

    async def _logs_dashboard(
        self, request: aiohttp.web.Request, _kwargs
    ) -> aiohttp.web.Response:
        if self._file_logger is None:
            return aiohttp.web.Response(
                text="Zendure proxy file logging is disabled.",
                content_type="text/plain",
            )

        if request.query.get("download") == "1":
            return aiohttp.web.Response(
                text=self._file_logger.read_all(),
                content_type="text/plain",
                headers={
                    "Content-Disposition": 'attachment; filename="zendure_proxy.log"'
                },
            )

        html = render_log_dashboard(
            "Zendure proxy log",
            self._file_logger.read_tail(self._cfg.log_dashboard_lines),
            "?download=1",
        )
        return aiohttp.web.Response(text=html, content_type="text/html")

    async def _metrics_dashboard(
        self, _request: aiohttp.web.Request, _kwargs
    ) -> aiohttp.web.Response:
        html = render_metrics_dashboard(
            "Zendure proxy metrics",
            self._metrics.snapshot(),
            self._cfg.metrics_dashboard_refresh,
        )
        return aiohttp.web.Response(text=html, content_type="text/html")

    async def _diagnostics_dashboard(
        self, request: aiohttp.web.Request, _kwargs
    ) -> aiohttp.web.Response:
        if request.query.get("reset") == "1":
            self._reset_node_red_counters()
        self._log_diagnostics_warnings()
        page = self._render_diagnostics_dashboard()
        return aiohttp.web.Response(text=page, content_type="text/html")

    def _render_diagnostics_dashboard(self) -> str:
        snapshot = self._diagnostics_snapshot()
        warnings = self._diagnostics_warnings()
        warning_rows = "".join(
            f"<tr><td>{html.escape(text)}</td></tr>" for text in warnings
        ) or "<tr><td>No active warnings</td></tr>"
        counter_rows = "".join(
            f"<tr><td>{html.escape(name)}</td><td>{value}</td></tr>"
            for name, value in snapshot["counters"].items()
        )
        device_rows = "".join(
            "<tr>"
            f"<td>{device['idx']}</td>"
            f"<td>{html.escape(device['sn'])}</td>"
            f"<td>{html.escape(device['ip'])}</td>"
            f"<td>{device['electric_level']}</td>"
            f"<td>{device['soc_limit']}</td>"
            f"<td>{device['latest_power_cmd']}</td>"
            f"<td>{device['charge_max_limit']}</td>"
            f"<td>{device['inverse_max_power']}</td>"
            f"<td>{device['effective_charge_max_watts']}</td>"
            f"<td>{device['effective_discharge_max_watts']}</td>"
            f"<td>{device['missing_replies']}</td>"
            "</tr>"
            for device in snapshot["devices"]
        )
        reset_href = f"/app/{html.escape(self._cfg.diagnostics_dashboard_route)}?reset=1"
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Zendure proxy diagnostics</title>
  <style>
    body {{ margin: 0; font-family: system-ui, sans-serif; background: #111827; color: #e5e7eb; }}
    header {{ padding: 16px 20px; border-bottom: 1px solid #374151; background: #0f172a; }}
    h1 {{ margin: 0; font-size: 18px; }}
    main {{ padding: 16px 20px; display: grid; gap: 16px; }}
    section {{ border: 1px solid #374151; border-radius: 8px; overflow: hidden; background: #020617; }}
    h2 {{ margin: 0; padding: 12px 14px; font-size: 15px; background: #1f2937; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
    th, td {{ padding: 9px 12px; border-top: 1px solid #1f2937; text-align: right; }}
    th:first-child, td:first-child {{ text-align: left; }}
    th {{ color: #93c5fd; font-weight: 650; }}
    a {{ color: #bfdbfe; }}
  </style>
</head>
<body>
  <header><h1>Zendure proxy diagnostics</h1></header>
  <main>
    <section>
      <h2>Proxy Info</h2>
      <table>
        <tr><th>Field</th><th>Value</th></tr>
        <tr><td>Version</td><td>{html.escape(PROXY_VERSION)}</td></tr>
        <tr><td>Device count</td><td>{snapshot['proxy']['device_count']}</td></tr>
        <tr><td>Active indices</td><td>{html.escape(str(snapshot['proxy']['devices_active_idx']))}</td></tr>
        <tr><td>Active count</td><td>{snapshot['proxy']['device_active_count']}</td></tr>
        <tr><td>latestPowerCmd</td><td>{snapshot['proxy']['latest_power_cmd']}</td></tr>
      </table>
    </section>
    <section>
      <h2>Node-RED Counters</h2>
      <table><tr><th>Counter</th><th>Value</th></tr>{counter_rows}</table>
      <p style="padding:0 12px 12px;margin:0;"><a href="{reset_href}">Reset counters to zero</a></p>
    </section>
    <section>
      <h2>Active Warnings</h2>
      <table><tr><th>Warning</th></tr>{warning_rows}</table>
    </section>
    <section>
      <h2>Devices</h2>
      <table>
        <tr><th>Device</th><th>SN</th><th>IP</th><th>SoC</th><th>socLimit</th><th>latestPowerCmd</th><th>chargeMaxLimit</th><th>inverseMaxPower</th><th>effectiveChargeMax</th><th>effectiveInverseMaxPower</th><th>Missing GET</th></tr>
        {device_rows}
      </table>
    </section>
  </main>
</body>
</html>"""

    def _diagnostics_snapshot(self) -> dict[str, Any]:
        state = self._state
        return {
            "proxy": {
                "device_count": state.device_count,
                "devices_active_idx": state.devices_active_idx,
                "device_active_count": state.device_active_count,
                "latest_power_cmd": state.latest_power_cmd,
            },
            "counters": {
                "GET received": state.counter_get_received,
                "GET replies sent": state.counter_get_replies,
                "GET timeout": state.counter_get_timeouts,
                "Config drop": state.counter_config_drop,
                "Serial missing drop": state.counter_serial_missing_drop,
                "POST received": state.counter_post_received,
            },
            "devices": [
                {
                    "idx": idx + 1,
                    "sn": device.sn,
                    "ip": device.ip,
                    "electric_level": device.electric_level,
                    "soc_limit": device.soc_limit,
                    "latest_power_cmd": device.latest_power_cmd,
                    "charge_max_limit": device.charge_max_limit,
                    "inverse_max_power": device.inverse_max_power,
                    "effective_charge_max_watts": device.effective_charge_max_watts,
                    "effective_discharge_max_watts": (
                        device.effective_discharge_max_watts
                    ),
                    "configured_charge_max_watts": (
                        device.configured_charge_max_watts
                    ),
                    "configured_discharge_max_watts": (
                        device.configured_discharge_max_watts
                    ),
                    "missing_replies": (
                        state.counter_missing[idx]
                        if idx < len(state.counter_missing)
                        else 0
                    ),
                }
                for idx, device in enumerate(state.devices)
            ],
        }

    def _diagnostics_warnings(self) -> list[str]:
        state = self._state
        warnings: list[str] = []
        devices = state.devices
        for attr, label in (
            ("charge_max_limit", "chargeMaxLimit"),
            ("inverse_max_power", "inverseMaxPower"),
        ):
            values = [getattr(device, attr) for device in devices]
            if values and len(set(values)) > 1:
                warnings.append(f"{label} differs between devices: {values}")

        min_soc_values = []
        soc_set_values = []
        for device in devices:
            response = device.last_response or {}
            props = response.get("properties", {})
            if "minSoc" in props:
                min_soc_values.append(props["minSoc"])
            if "socSet" in props:
                soc_set_values.append(props["socSet"])
        if min_soc_values and len(set(min_soc_values)) > 1:
            warnings.append(f"minSoc differs between devices: {min_soc_values}")
        if soc_set_values and len(set(soc_set_values)) > 1:
            warnings.append(f"socSet differs between devices: {soc_set_values}")

        if state.latest_get_ts <= 0 or now() - state.latest_get_ts > 10:
            warnings.append("No recent GET within 10 seconds")
        return warnings

    def _log_diagnostics_warnings(self) -> None:
        logged = getattr(self, "_diagnostics_logged_warnings", set())
        for warning in self._diagnostics_warnings():
            if warning in logged:
                continue
            self._proxy_log(f"Diagnostics warning: {warning}", level="WARNING")
            logged.add(warning)
        self._diagnostics_logged_warnings = logged

    def _reset_node_red_counters(self) -> None:
        self._state.counter_get_received = 0
        self._state.counter_get_replies = 0
        self._state.counter_get_timeouts = 0
        self._state.counter_config_drop = 0
        self._state.counter_serial_missing_drop = 0
        self._state.counter_post_received = 0
        self._state.counter_post_replies = 0
        self._state.counter_missing = [0] * self._state.device_count

    async def _publish_metrics_sensors(self, _kwargs=None) -> None:
        if not self._cfg.metrics_enabled or not self._cfg.metrics_ha_sensors_enabled:
            return

        self._ensure_publication_state()
        async with self._sensor_publish_lock:
            await self._publish_metrics_sensor_values()

    async def _publish_metrics_sensor_values(self, *, heartbeat_lead_seconds=0) -> None:
        for entity_id, (state, attributes) in self._metrics.flat_ha_sensors().items():
            sensor_attributes = {
                "friendly_name": entity_id.replace("sensor.zendure_proxy_", "Zendure proxy ")
                .replace("_", " ")
                .title(),
                **attributes,
            }
            ts = now()
            state = self._ha_sensor_state(state)
            if not self._sensor_publications.due(entity_id, state, sensor_attributes, ts,
                    heartbeat_lead_seconds=heartbeat_lead_seconds):
                continue
            sensor_attributes["proxy_updated_at"] = str(int(time.time()))
            try:
                await self._resolve_appdaemon_result(
                    self.set_state(
                        entity_id,
                        state=self._ha_sensor_state(state),
                        attributes=sensor_attributes,
                        replace=True,
                        check_existence=False,
                    )
                )
                self._sensor_publications.record(entity_id, state, sensor_attributes, ts)
            except Exception as exc:
                self._proxy_log(
                    "Metrics sensor publish failed: "
                    f"entity_id={entity_id} error={exc}",
                    level="WARNING",
                )

    async def _publish_report_sensors(
        self,
        response: dict,
        *,
        force_health_sensor_refresh: bool = False,
    ) -> None:
        await self._publish_health_transition_sensors(
            response,
            force_all=force_health_sensor_refresh,
        )
        await self._publish_proxy_ha_sensors(response)

    async def _refresh_proxy_ha_sensors(self, _kwargs=None) -> None:
        if not self._cfg.proxy_ha_sensors_enabled or not self._cfg.device_ips:
            return
        if self._proxy_ha_sensor_refresh_in_progress:
            return

        self._proxy_ha_sensor_refresh_in_progress = True
        try:
            await self._get_report()
            if self._report_publish_task is not None:
                await asyncio.shield(self._report_publish_task)
            await self._standby_check()
        except Exception as exc:
            self._proxy_log(f"Proxy sensor refresh failed: error={exc}", level="WARNING")
        finally:
            self._proxy_ha_sensor_refresh_in_progress = False

    async def _get_report(self) -> dict:
        task = getattr(self, "_report_task", None)
        if task is None or task.done():
            self._report_task = task = asyncio.create_task(self._run_report_round())
        return await asyncio.shield(task)

    async def _run_report_round(self) -> dict:
        if not hasattr(self, "_device_report_tasks"):
            self._device_report_tasks = {}
        self._state.get_refresh_in_progress = True
        try:
            response = await execute_get(
                self._clients, self._state, self._cfg, self._proxy_log,
                metrics=self._metrics, pending=self._device_report_tasks,
            )
            self._mark_passive_zero_timestamps()
            self._queue_report_publication(response)
            return response
        except UpstreamReportUnavailable:
            self._queue_report_publication(self._unavailable_report())
            raise
        finally:
            self._state.get_refresh_in_progress = any(
                not task.done() for task in self._device_report_tasks.values()
            )

    def _queue_report_publication(self, response: dict) -> None:
        self._pending_report_publication = response
        task = getattr(self, "_report_publish_task", None)
        if task is None or task.done():
            self._report_publish_task = asyncio.create_task(self._publish_latest_report())

    def _pending_device_slots(self) -> set[int]:
        return {
            idx for idx, task in getattr(self, "_device_report_tasks", {}).items()
            if not task.done()
        }

    def _unavailable_report(self) -> dict:
        return build_combined_response(
            [], self._state, self._cfg, reason="unavailable",
            pending_slots=self._pending_device_slots(),
        )

    async def _publish_latest_report(self) -> None:
        self._ensure_publication_state()
        while self._pending_report_publication is not None:
            async with self._report_publish_lock:
                response = self._pending_report_publication
                self._pending_report_publication = None
                try:
                    pending_slots = self._pending_device_slots()
                    usable = cached_get_response(
                        self._state, self._cfg, reason=response["proxyHealth"]["reason"],
                        refresh_in_progress=bool(pending_slots), pending_slots=pending_slots,
                    )
                    if usable is None:
                        response = self._unavailable_report()
                    elif usable["properties"] != response["properties"]:
                        response = usable
                    await self._publish_report_sensors(response)
                except Exception as exc:
                    self._proxy_log(f"Proxy report publication failed: {exc}", level="WARNING")

    async def _publish_sensor_heartbeats(self, _kwargs=None) -> None:
        self._ensure_publication_state()
        if self._cfg.proxy_ha_sensors_enabled and self._state.last_get_response:
            async with self._report_publish_lock:
                pending_slots = self._pending_device_slots()
                response = cached_get_response(
                    self._state, self._cfg, reason="publication_heartbeat",
                    refresh_in_progress=bool(pending_slots), pending_slots=pending_slots,
                ) or self._unavailable_report()
                await self._publish_health_transition_sensors(response)
                await self._publish_proxy_ha_sensors(response, heartbeat_lead_seconds=60)
        if self._cfg.metrics_enabled and self._cfg.metrics_ha_sensors_enabled:
            async with self._sensor_publish_lock:
                await self._publish_metrics_sensor_values(heartbeat_lead_seconds=60)

    async def _publish_proxy_ha_sensors(
        self,
        response: dict,
        *,
        entity_ids: set[str] | None = None,
        force_existing_entities: bool = False,
        heartbeat_lead_seconds: int = 0,
    ) -> None:
        if not self._cfg.proxy_ha_sensors_enabled:
            return

        self._ensure_publication_state()
        async with self._sensor_publish_lock:
            await self._publish_proxy_sensor_values(
                response, entity_ids=entity_ids,
                force_existing_entities=force_existing_entities,
                heartbeat_lead_seconds=heartbeat_lead_seconds,
            )

    def _ensure_publication_state(self) -> None:
        if not hasattr(self, "_sensor_publications"):
            self._sensor_publications = SensorPublications()
            self._sensor_publish_lock = asyncio.Lock()
        if not hasattr(self, "_report_publish_lock"):
            self._report_publish_lock = asyncio.Lock()
        if not hasattr(self, "_mqtt_discovery_configs"):
            self._mqtt_discovery_configs = {}
            self._mqtt_published_entities = set()

    async def _publish_proxy_sensor_values(
        self, response: dict, *, entity_ids: set[str] | None,
        force_existing_entities: bool,
        heartbeat_lead_seconds: int,
    ) -> None:
        mqtt_ready = await self._mqtt_ready()

        try:
            battery_order = await self._resolve_appdaemon_result(
                self.get_state("input_text.zendure_2400_ac_batterij_volgorde")
            )
        except Exception:
            battery_order = None

        for entity_id, (state, attributes) in build_proxy_ha_sensors(
            response, battery_order
        ).items():
            if entity_ids is not None and entity_id not in entity_ids:
                continue
            try:
                ts = now()
                state = self._ha_sensor_state(state)
                if not self._sensor_publications.due(entity_id, state, attributes, ts,
                        heartbeat_lead_seconds=heartbeat_lead_seconds):
                    continue
                existing_state = await self._get_entity_state(entity_id)
                existing_attributes = (existing_state or {}).get("attributes", {})
                # Restored registry placeholders have no active REST provider.
                # Keep their IDs through set_state instead of creating MQTT _2 IDs.
                restored_existing = (
                    self._ha_attribute_is_true(existing_attributes.get("restored"))
                    or self._ha_attribute_is_true(existing_attributes.get("proxy_restored_entity"))
                )
                owned = self._entity_is_proxy_managed(entity_id, existing_state)
                if (
                    self._cfg.proxy_ha_sensors_skip_existing
                    and not force_existing_entities
                    and entity_id not in self._proxy_ha_sensor_owned_entities
                    and existing_state is not None
                    and not owned
                    and not restored_existing
                ):
                    continue
                transient_existing_update = (
                    force_existing_entities
                    and existing_state is not None
                    and not owned
                    and not restored_existing
                )
                updated_at = str(int(time.time()))
                if mqtt_ready and not transient_existing_update and not restored_existing:
                    try:
                        await self._publish_proxy_mqtt_sensor(
                            entity_id, state, attributes, response, updated_at
                        )
                        self._proxy_ha_sensor_owned_entities.add(entity_id)
                        self._sensor_publications.record(entity_id, state, attributes, ts)
                        continue
                    except Exception as exc:
                        if not self._mqtt_sensor_error_logged:
                            self._proxy_log(
                                "MQTT discovery publish failed for Zendure proxy sensors; "
                                f"using AppDaemon set_state fallback: {exc}",
                                level="WARNING",
                            )
                            self._mqtt_sensor_error_logged = True
                        self._mqtt_discovery_configs.pop(entity_id, None)
                await self._resolve_appdaemon_result(
                    self.set_state(
                        entity_id,
                        state=self._ha_sensor_state(state),
                        attributes={
                            **attributes,
                            "proxy_updated_at": updated_at,
                            **({"proxy_restored_entity": True} if restored_existing else {}),
                            **(
                                {}
                                if transient_existing_update
                                else {"zendure_proxy_managed": True}
                            ),
                        },
                        replace=not transient_existing_update,
                        check_existence=False,
                    )
                )
                self._sensor_publications.record(entity_id, state, attributes, ts)
                if not transient_existing_update:
                    self._proxy_ha_sensor_owned_entities.add(entity_id)
            except Exception as exc:
                self._proxy_log(
                    "Proxy sensor publish failed: "
                    f"entity_id={entity_id} error={exc}",
                    level="WARNING",
                )

    async def _publish_health_transition_sensors(
        self,
        response: dict,
        *,
        force_all: bool = False,
    ) -> None:
        current_states = _health_transition_states(response)
        previous_states = getattr(self, "_proxy_ha_health_states", None)
        self._proxy_ha_health_states = current_states

        if previous_states is None:
            changed_slots = frozenset(current_states)
        else:
            changed_slots = _changed_health_slots(previous_states, current_states)
        refresh_slots = frozenset(current_states) if force_all else changed_slots
        if not refresh_slots:
            return

        if changed_slots:
            self._log_health_transitions(
                response,
                changed_slots,
                current_states,
                previous_states,
            )

        entity_ids = _health_transition_entity_ids(refresh_slots)
        await self._publish_proxy_ha_sensors(
            response,
            entity_ids=entity_ids,
            force_existing_entities=True,
        )

    def _log_health_transitions(
        self,
        response: dict,
        changed_slots: frozenset[int],
        current_states: dict[int, str],
        previous_states: dict[int, str] | None,
    ) -> None:
        for slot in sorted(changed_slots):
            previous_state = (
                previous_states.get(slot, "Healthy")
                if previous_states is not None
                else "Healthy"
            )
            current_state = current_states.get(slot, "Healthy")
            if previous_state == current_state:
                continue

            item = _health_item_for_slot(response, slot)
            serial = item.get("serialNumber") or f"slot-{slot}"
            ip_address = item.get("ipAddress") or "unknown"
            last_error = item.get("lastGetError") or "unknown"
            last_post_error = item.get("lastPostError") or "unknown"
            age = item.get("lastSuccessfulGetAgeSeconds")
            if current_state == "Healthy":
                self._proxy_log(
                    "Zendure pool recovered: "
                    f"slot={slot} serial={serial} ip={ip_address} "
                    f"previous_health_state={previous_state}",
                    level="INFO",
                )
                continue

            level = "WARNING"
            label = "dead" if current_state == "Dead" else "degraded"
            self._proxy_log(
                f"Zendure pool {label}: "
                f"slot={slot} serial={serial} ip={ip_address} "
                f"previous_health_state={previous_state} "
                f"last_successful_get_age_seconds={age} "
                f"last_get_error={last_error} "
                f"last_post_error={last_post_error}",
                level=level,
            )

    async def _publish_proxy_mqtt_sensor(
        self,
        entity_id: str,
        state,
        attributes: dict[str, Any],
        response: dict,
        updated_at: str,
    ) -> None:
        if self._mqtt_api is None:
            return

        sensor_attributes = {
            **attributes,
            "proxy_updated_at": updated_at,
            "proxy_version": response.get("proxyVersion", PROXY_VERSION),
            "zendure_proxy_managed": True,
        }
        discovery_topic, state_topic, attrs_topic = mqtt_sensor_topics(
            entity_id,
            self._cfg.proxy_ha_sensors_mqtt_discovery_prefix,
            self._cfg.proxy_ha_sensors_mqtt_state_prefix,
        )
        config = mqtt_sensor_config(
            entity_id,
            sensor_attributes,
            self._cfg.proxy_ha_sensors_mqtt_discovery_prefix,
            self._cfg.proxy_ha_sensors_mqtt_state_prefix,
        )
        retain = self._cfg.proxy_ha_sensors_mqtt_retain
        if not hasattr(self, "_mqtt_discovery_configs"):
            self._mqtt_discovery_configs = {}
            self._mqtt_published_entities = set()
        config_payload = json.dumps(config, ensure_ascii=False, sort_keys=True)
        if self._mqtt_discovery_configs.get(entity_id) != config_payload:
            await self._resolve_appdaemon_result(self._mqtt_api.mqtt_publish(
                discovery_topic, config_payload, retain=retain,
            ))
            self._mqtt_discovery_configs[entity_id] = config_payload
        await self._resolve_appdaemon_result(
            self._mqtt_api.mqtt_publish(
                state_topic,
                self._ha_sensor_state(state),
                retain=retain,
            )
        )
        await self._resolve_appdaemon_result(
            self._mqtt_api.mqtt_publish(
                attrs_topic,
                json.dumps(sensor_attributes, ensure_ascii=False),
                retain=retain,
            )
        )
        self._mqtt_published_entities.add(entity_id)

    async def _mqtt_connection_changed(self, _event, _data, _kwargs) -> None:
        self._ensure_publication_state()
        async with self._sensor_publish_lock:
            self._mqtt_discovery_configs.clear()
            for entity_id in self._mqtt_published_entities:
                self._sensor_publications.published.pop(entity_id, None)

    async def _mqtt_ready(self) -> bool:
        if self._mqtt_api is None:
            return False
        connected = True
        if hasattr(self._mqtt_api, "is_client_connected"):
            try:
                connected = await self._resolve_appdaemon_result(
                    self._mqtt_api.is_client_connected()
                )
            except Exception as exc:
                self._proxy_log(f"MQTT connection check failed: {exc}", level="WARNING")
                connected = False
        if connected and getattr(self, "_mqtt_connected", None) is False:
            self._mqtt_discovery_configs.clear()
            for entity_id in self._mqtt_published_entities:
                self._sensor_publications.published.pop(entity_id, None)
        self._mqtt_connected = connected
        return bool(connected)

    async def _get_entity_state(self, entity_id: str):
        try:
            state = await self._resolve_appdaemon_result(
                self.get_state(entity_id, attribute="all")
            )
        except Exception:
            return None
        if state is None:
            return None
        return state if isinstance(state, dict) else {"state": state, "attributes": {}}

    def _entity_is_proxy_managed(self, entity_id: str, state: dict | None) -> bool:
        if entity_id in self._proxy_ha_sensor_owned_entities:
            return True
        if state is None:
            return False
        attributes = state.get("attributes", {})
        return self._ha_attribute_is_true(attributes.get("zendure_proxy_managed"))

    @staticmethod
    def _ha_attribute_is_true(marker) -> bool:
        return marker is True or (isinstance(marker, str) and marker.lower() == "true")

    @staticmethod
    def _ha_sensor_state(value) -> str:
        if value is None:
            return "unknown"
        if isinstance(value, float) and not math.isfinite(value):
            return "unknown"
        return str(value)

    @staticmethod
    async def _resolve_appdaemon_result(value):
        if inspect.isawaitable(value):
            return await value
        return value

    async def _restore_metrics_counters_from_ha(self) -> None:
        if not self._cfg.metrics_enabled or not self._cfg.metrics_ha_sensors_enabled:
            return

        states = {}
        for entity_id in self._metrics.counter_sensor_entity_ids():
            try:
                states[entity_id] = await self._resolve_appdaemon_result(
                    self.get_state(entity_id)
                )
            except Exception as exc:
                self._proxy_log(
                    f"Could not restore metric counter {entity_id}: {exc}",
                    level="WARNING",
                )
        restored = self._metrics.restore_counters_from_sensors(states)
        for idx in range(len(self._metrics.devices)):
            entity_id = f"sensor.zendure_proxy_device_{idx + 1}_post_diagnostics"
            entity = await self._get_entity_state(entity_id)
            if entity and isinstance(entity.get("attributes"), dict):
                self._metrics.restore_device_post_diagnostics(idx, entity["attributes"])
        if restored:
            self._proxy_log(f"Restored {restored} metric counters from Home Assistant")

    # ── HTTP server ────────────────────────────────────────────────────────────

    async def _start_server(self) -> None:
        app = aiohttp.web.Application()
        for prefix in ("", "/endpoint"):
            app.router.add_get(f"{prefix}/properties/report", self._handle_get)
            app.router.add_post(f"{prefix}/properties/write", self._handle_post)
        self._runner = aiohttp.web.AppRunner(app)
        await self._runner.setup()
        site = aiohttp.web.TCPSite(
            self._runner, self._cfg.server_host, self._cfg.server_port
        )
        await site.start()

    # ── HTTP handlers ──────────────────────────────────────────────────────────

    async def _handle_get(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        self._remember_local_proxy_url(request)
        data, status = await self._execute_report_request()
        return aiohttp.web.json_response(data, status=status)

    async def _handle_post(self, request: aiohttp.web.Request) -> aiohttp.web.Response:
        self._remember_local_proxy_url(request)
        try:
            payload = await request.json()
        except Exception:
            return aiohttp.web.Response(status=400, text="Invalid JSON")

        data, status = await self._execute_write_request(payload)
        return aiohttp.web.json_response(data, status=status)

    # ── AppDaemon API endpoints ────────────────────────────────────────────────

    async def _api_report(self, _args, _kwargs) -> tuple[dict, int]:
        return await self._execute_report_request()

    async def _api_write(self, json_obj, _kwargs) -> tuple[dict, int]:
        if not isinstance(json_obj, dict):
            return {"error": "Invalid JSON"}, 400

        return await self._execute_write_request(json_obj)

    async def _api_gielz_compat(self, json_obj, kwargs) -> tuple[dict, int]:
        request = kwargs.get("request") if isinstance(kwargs, dict) else None
        method = str(getattr(request, "method", "")).upper()
        gielz_path = self._gielz_compat_path(json_obj, request)

        if method == "GET" and gielz_path in (
            "",
            "properties/report",
            "endpoint/properties/report",
        ):
            return await self._execute_report_request()

        if method == "POST" and gielz_path in (
            "",
            "properties/write",
            "endpoint/properties/write",
        ):
            if not isinstance(json_obj, dict):
                return {"error": "Invalid JSON"}, 400
            return await self._execute_write_request(json_obj)

        return {"error": f"Unsupported Zendure API path: {gielz_path}"}, 404

    @staticmethod
    def _gielz_compat_path(json_obj, request: Any) -> str:
        raw_path = ""
        if request is not None:
            query = getattr(request, "query", {})
            getter = getattr(query, "get", None)
            if getter is not None:
                raw_path = getter("path", "") or getter("zendure_path", "")

        if not raw_path:
            getter = getattr(json_obj, "get", None)
            if getter is not None:
                raw_path = getter("path", "") or getter("zendure_path", "")

        return str(raw_path or "").split("?", 1)[0].strip("/")

    def _remember_local_proxy_url(self, request: aiohttp.web.Request) -> None:
        host = request.headers.get("Host") if hasattr(request, "headers") else None
        path = getattr(request, "path", "")
        if not host or not path:
            return
        local_proxy_url = f"{host}{path}"
        for client in self._clients:
            setter = getattr(client, "set_local_proxy_url", None)
            if setter is not None:
                setter(local_proxy_url)

    # ── Request execution shared by aiohttp and AppDaemon API ──────────────────

    async def _execute_report_request(self) -> tuple[dict, int]:
        start = time.monotonic()
        self._metrics.start_incoming("GET")
        status = 500
        timeout = False
        self._state.counter_get_received += 1
        request_ts = now()

        try:
            if not self._cfg.device_ips:
                status = 503
                self._state.counter_config_drop += 1
                self._metrics.record_incoming_get_outcome("no_usable_response")
                return {"error": "No devices configured"}, status

            self._state.last_ha_get_ts = request_ts
            if (
                self._state.last_upstream_get_ts > 0
                and request_ts - self._state.last_upstream_get_ts
                <= self._cfg.get_rate_limit_window
                and (
                    getattr(self, "_report_task", None) is None
                    or self._report_task.done()
                )
            ):
                cached = cached_get_response(
                    self._state, self._cfg, reason="rate_limited",
                    refresh_in_progress=self._state.get_refresh_in_progress,
                    current_ts=request_ts, pending_slots=self._pending_device_slots(),
                )
                if cached is not None:
                    self._metrics.record_incoming_get_rate_limited_cache()
                    status = 200
                    self._debug_capture_payload("GET", "To Home Assistant", cached)
                    return cached, status

            fut = await self._queue.enqueue_get()
            await self._record_incoming_depths()
            try:
                data = await asyncio.wait_for(fut, timeout=self._cfg.ha_get_response_timeout)
                health = data.get("proxyHealth", {})
                if (
                    health.get("reason") == "upstream_partial"
                    and not health.get("servedFromCache")
                ):
                    self._metrics.record_incoming_get_outcome("partial_fresh")
                self._state.counter_get_replies += 1
                status = 200
                self._debug_capture_payload("GET", "To Home Assistant", data)
                return data, status
            except asyncio.TimeoutError:
                timeout = True
                self._state.counter_get_timeouts += 1
                cached = cached_get_response(
                    self._state, self._cfg, reason="ha_get_timeout",
                    refresh_in_progress=True,
                )
                if cached is not None:
                    self._metrics.record_incoming_get_outcome("timeout_cache")
                    status = 200
                    self._debug_capture_payload("GET", "To Home Assistant", cached)
                    return cached, status
                self._metrics.record_incoming_get_outcome("no_usable_response")
                status = 504
                return {"error": "Cached GET response expired"}, status
            except UpstreamReportPending as exc:
                self._metrics.record_incoming_get_outcome("no_usable_response")
                status = 504
                return {"error": str(exc)}, status
            except Exception as exc:
                cached = cached_get_response(
                    self._state, self._cfg, reason="upstream_partial",
                    refresh_in_progress=self._state.get_refresh_in_progress,
                )
                if cached is not None:
                    status = 200
                    return cached, status
                self._metrics.record_incoming_get_outcome("no_usable_response")
                status = 502
                return {"error": str(exc)}, status
        finally:
            self._metrics.finish_incoming(
                "GET", (time.monotonic() - start) * 1000.0, status, timeout
            )

    async def _execute_write_request(self, payload: dict) -> tuple[dict, int]:
        start = time.monotonic()
        self._metrics.start_incoming("POST")
        status = 500
        timeout = False
        self._state.counter_post_received += 1
        self._debug_capture_payload("POST", "From Home Assistant", payload)

        try:
            if not isinstance(payload, dict) or (
                payload.get("properties") is not None
                and not isinstance(payload["properties"], dict)
            ):
                status = 400
                return {"error": "Expected a JSON object with object-valued properties"}, status
            if not self._cfg.device_ips:
                self._metrics.record_incoming_post_unsent("no_devices")
                status = 200
                return {"ack": "pong"}, status

            fut = await self._queue.enqueue_post(payload)
            await self._record_incoming_depths()
            try:
                data = await asyncio.wait_for(fut, timeout=30.0)
                self._state.counter_post_replies += 1
                status = 200
                self._debug_capture_payload("POST", "To Home Assistant", data)
                return data, status
            except asyncio.TimeoutError:
                timeout = True
                status = 200
                return {"ack": "pong"}, status
            except Exception as exc:
                self._proxy_log(f"POST handler error: {exc}", level="ERROR")
                status = 200
                return {"ack": "pong"}, status
        finally:
            self._metrics.finish_incoming(
                "POST", (time.monotonic() - start) * 1000.0, status, timeout
            )

    async def _record_incoming_depths(self) -> None:
        get_depth, post_depth = await self._queue.depths()
        self._metrics.set_incoming_queue_depth(get_depth, post_depth)

    def _mark_passive_zero_timestamps(self) -> None:
        stamp = now()
        active = set(self._state.devices_active_idx)
        for idx, device in enumerate(self._state.devices):
            if (
                idx not in active
                and device.latest_power_cmd == 0
                and device.latest_power_cmd_zero_ts <= 0
            ):
                device.latest_power_cmd_zero_ts = stamp

    async def _standby_check(self, _kwargs=None) -> None:
        if self._state.device_count < 2:
            return
        lock = getattr(self, "_post_lock", None)
        if lock is None:
            lock = self._post_lock = asyncio.Lock()
        async with lock:
            await manage_standby(
                self._state, self._clients, self._state.ac_mode,
                [0] * self._state.device_count, self._cfg, self._proxy_log,
            )

    # ── Queue processor ────────────────────────────────────────────────────────

    async def _processor(self) -> None:
        """Run GET collection independently of serialized POST commands."""
        if not hasattr(self, "_post_lock"):
            self._post_lock = asyncio.Lock()
        self._state.standby_write_lock = self._post_lock
        workers = [
            asyncio.create_task(self._process_report_queue()),
            asyncio.create_task(self._process_write_queue()),
        ]
        try:
            await asyncio.gather(*workers)
        except asyncio.CancelledError:
            pass
        finally:
            for worker in workers:
                worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
            tasks = [
                task for name in ("_report_task", "_report_publish_task", "_repeat_task")
                if (task := getattr(self, name, None)) is not None
            ]
            tasks.extend(getattr(self, "_device_report_tasks", {}).values())
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._queue.cancel_pending()

    async def _process_report_queue(self) -> None:
        while True:
            try:
                if self._state.device_count > 1:
                    gets = await asyncio.wait_for(
                        self._queue.drain_gets(), timeout=POWER_REPORT_POLL_SECONDS
                    )
                else:
                    gets = await self._queue.drain_gets()
            except asyncio.TimeoutError:
                if not (
                    self._state.device_count > 1
                    and self._state.latest_power_cmd
                    and self._state.last_post_payload is not None
                ):
                    continue
                gets = []
            else:
                if not gets:
                    continue
            await self._record_incoming_depths()
            response = None
            error = None
            try:
                response = await self._get_report()
            except asyncio.CancelledError:
                for fut in gets:
                    fut.cancel()
                raise
            except Exception as exc:
                error = exc

            gets.extend(await self._queue.drain_gets_nowait())
            await self._record_incoming_depths()
            gets = [fut for fut in gets if not fut.done()]
            self._metrics.record_queue_batch(
                get_count=len(gets), post_group_count=0,
                coalesced_gets=max(0, len(gets) - 1),
                deduplicated_posts=0, deduplicated_groups=0,
            )
            if len(gets) > 1:
                self._proxy_log(
                    f"Queue cleanup: coalesced {len(gets)} queued GET requests into 1 upstream GET",
                    level="WARNING",
                )
            for fut in gets:
                if error is None:
                    fut.set_result(response)
                else:
                    fut.set_exception(error)

            if response is not None and not response.get("proxyHealth", {}).get("servedFromCache"):
                resume_power_command(self._state, self._cfg, self._proxy_log)
                task = getattr(self, "_repeat_task", None)
                if (task is None or task.done()) and self._state.last_post_payload is not None:
                    self._repeat_task = asyncio.create_task(self._repeat_power_after_get(bool(gets)))

    async def _process_write_queue(self) -> None:
        while True:
            posts = await self._queue.drain_posts(
                lambda count: self._metrics.record_incoming_post_unsent(
                    "expired_before_dispatch", count
                )
            )
            await self._record_incoming_depths()
            skipped_count = sum(len(skipped) for _, _, skipped in posts)
            self._metrics.record_queue_batch(
                get_count=0, post_group_count=len(posts), coalesced_gets=0,
                deduplicated_posts=skipped_count,
                deduplicated_groups=sum(bool(skipped) for _, _, skipped in posts),
            )
            if skipped_count:
                self._proxy_log(
                    f"Queue cleanup: deduplicated {skipped_count} queued POST requests",
                    level="WARNING",
                )
            try:
                async with self._post_lock:
                    for payload, latest_fut, skipped_futs in posts:
                        for fut in skipped_futs:
                            if not fut.done():
                                fut.set_result({"ack": "pong"})
                        if latest_fut.done():
                            self._metrics.record_incoming_post_unsent("expired_before_dispatch")
                            continue
                        try:
                            response = await execute_post(
                                payload, self._clients, self._state, self._cfg, self._proxy_log,
                                record_no_dispatch=self._metrics.record_incoming_post_unsent,
                            )
                        except Exception as exc:
                            self._proxy_log(f"POST execution failed: {exc}", level="ERROR")
                            response = {"ack": "pong"}
                        if not latest_fut.done():
                            latest_fut.set_result(response)
            finally:
                for _, latest_fut, skipped_futs in posts:
                    for fut in (*skipped_futs, latest_fut):
                        if not fut.done():
                            fut.cancel()

    async def _repeat_power_after_get(self, had_get_requests: bool) -> None:
        # A new command has priority. Compute the repeat under the same lock
        # as explicit writes so a queued repeat cannot overwrite a newer write.
        if self._post_lock.locked() or self._queue.has_pending_posts():
            return
        async with self._post_lock:
            payload = power_control_repeat_payload(self._state, self._cfg, now())
            if payload is None and had_get_requests and should_repeat_last_power(self._state, self._cfg):
                payload = self._state.last_post_payload
            if payload is not None:
                try:
                    await execute_post(
                        payload, self._clients, self._state, self._cfg, self._proxy_log,
                        is_repeat=True,
                    )
                except Exception as exc:
                    self._proxy_log(f"Power command repeat failed: {exc}", level="WARNING")

    async def _init_serial_numbers(self) -> None:
        """Fetch serial numbers at startup using the shared report round."""
        await self._ensure_serial_numbers()

    async def _ensure_serial_numbers(self) -> bool:
        if not all(dev.sn for dev in self._state.devices):
            try:
                await self._get_report()
            except Exception as exc:
                self._proxy_log(f"Device serial discovery failed: {exc}", level="WARNING")
        return all(dev.sn for dev in self._state.devices)


def _health_transition_states(response: dict) -> dict[int, str]:
    health = response.get("proxyHealth") or {}
    configured_count = _int(health.get("configuredCount", 3), 3)
    degraded_slots = _health_slots(response, "degradedDevices")
    unhealthy_slots = _health_slots(response, "unhealthyDevices")
    dead_slots = _health_slots(response, "deadDevices")
    states: dict[int, str] = {}
    for slot in range(1, max(0, configured_count) + 1):
        if slot in dead_slots:
            states[slot] = "Dead"
        elif slot in degraded_slots or slot in unhealthy_slots:
            states[slot] = "Degraded"
        else:
            states[slot] = "Healthy"
    return states


def _health_slots(response: dict, key: str) -> frozenset[int]:
    health = response.get("proxyHealth") or {}
    slots: set[int] = set()
    for item in health.get(key, []) or []:
        if not isinstance(item, dict):
            continue
        slot = _int(item.get("slot", 0))
        if 1 <= slot <= 10:
            slots.add(slot)
    return frozenset(slots)


def _changed_health_slots(
    previous_states: dict[int, str],
    current_states: dict[int, str],
) -> frozenset[int]:
    slots = set(previous_states) | set(current_states)
    return frozenset(
        slot
        for slot in slots
        if previous_states.get(slot, "Healthy") != current_states.get(slot, "Healthy")
    )


def _health_item_for_slot(response: dict, slot: int) -> dict:
    health = response.get("proxyHealth") or {}
    for key in (
        "deadDevices",
        "degradedDevices",
        "unhealthyDevices",
        "excludedDevices",
        "recoveringDevices",
    ):
        for item in health.get(key, []) or []:
            if not isinstance(item, dict):
                continue
            if _int(item.get("slot", 0)) == slot:
                return item

    props = response.get("properties") or {}
    return {
        "slot": slot,
        "serialNumber": props.get(f"sn_{slot}") or response.get(f"sn_{slot}", ""),
        "ipAddress": props.get(f"ipAddress_{slot}", "unknown"),
    }


def _health_transition_entity_ids(slots: frozenset[int]) -> set[str]:
    entity_ids = {
        "sensor.proxy_zendure_pool_healthy",
        "sensor.vermogensopdracht",
        "sensor.zendure_actief_device",
    }
    slot_suffixes = (
        "health",
        "laadpercentage",
        "vermogen_aansturing",
        "modus",
        "relais_stand",
        "kalibratie_bezig",
        "opslagmodus",
        "deep_standby",
        "soc_limiet_status",
        "omvormer_temperatuur",
        "offgrid_modus",
        "serienummer",
        "ip_adres",
    )
    for slot in slots:
        entity_ids.add(f"sensor.vermogensopdracht_zendure_{slot}")
        for suffix in slot_suffixes:
            entity_ids.add(f"sensor.zendure_{slot}_{suffix}")
    return entity_ids


def should_repeat_last_power(
    state: ProxyState,
    cfg: Config,
    *,
    current_ts: float | None = None,
) -> bool:
    """Return True when Node-RED manual power-repeat conditions are satisfied."""
    ts = now() if current_ts is None else current_ts
    eligible = eligible_device_indices(state, cfg, current_ts=ts)
    if not cfg.manual_mode_repeat:
        return False
    if len(eligible) < 2:
        return False
    if state.last_post_payload is None:
        return False
    props = state.last_post_payload.get("properties") or {}
    if _repeat_payload_has_explicit_zero_power(props):
        return False
    payload_power_cmd = _repeat_payload_power_cmd(props, state.ac_mode)
    if payload_power_cmd == 0:
        return False
    if state.latest_power_message_ts <= 0 or ts - state.latest_power_message_ts < 30:
        return False
    if state.latest_power_repeat_ts > 0 and ts - state.latest_power_repeat_ts < 20:
        return False
    if state.latest_get_ts <= 0 or ts - state.latest_get_ts > 10:
        return False
    if state.latest_power_cmd == 0:
        return False
    if state.latest_power_cmd > 0 and all(state.devices[i].soc_limit == 1 for i in eligible):
        return False
    if state.latest_power_cmd < 0 and all(state.devices[i].soc_limit == 2 for i in eligible):
        return False
    return True


def _repeat_payload_has_explicit_zero_power(props: dict) -> bool:
    return any(
        key in props and _int(props.get(key)) == 0
        for key in ("inputLimit", "outputLimit")
    )


def _repeat_payload_power_cmd(props: dict, current_ac_mode: int) -> int:
    input_limit = _int(props.get("inputLimit", 0))
    output_limit = _int(props.get("outputLimit", 0))
    if "acMode" in props:
        ac_mode = _int(props["acMode"])
    else:
        ac_mode = current_ac_mode

    if ac_mode == 1:
        return max(0, input_limit)
    if ac_mode == 2:
        return -max(0, output_limit)
    return 0


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default
