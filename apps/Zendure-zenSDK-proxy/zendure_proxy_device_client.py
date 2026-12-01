"""
DeviceClient: persistent HTTP sessions and outgoing queues per device.

With separate_get_post_connections=True, one GET worker/session and one POST
worker/session are used per physical Zendure device. That allows at most one
in-flight GET and at most one in-flight POST for the same Zendure device.

With separate_get_post_connections=False, GET and POST share one worker/session.
That legacy mode allows at most one in-flight request for the same Zendure
device.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from functools import cache
import json
import math
import time
from typing import Callable, Optional

import aiohttp

from zendure_proxy_health import POST_ERROR_KEY, POST_FAILED_KEY, post_failure_response


# Match the metrics dashboard's five-minute diagnostic window.
FAILURE_LOG_INTERVAL_SECONDS = 300


# Fields used in proxy arithmetic, comparisons, or power-control state.
_NUMERIC_REPORT_FIELDS = (
    "electricLevel", "minSoc", "socSet", "socStatus", "socLimit",
    "smartMode", "gridOffMode", "acMode", "chargeMaxLimit", "inverseMaxPower",
    "hyperTmp", "rssi", "is_error", "pvStatus", "acStatus", "dcStatus",
    "inputLimit", "outputLimit", "outputPackPower", "packInputPower",
    "gridInputPower", "outputHomePower", "solarInputPower", "gridOffPower",
    "BatVolt", "remainOutTime", "packNum", "gridReverse",
)


def _normalize_report_numbers(values: dict, fields: tuple[str, ...], path: str) -> dict:
    normalized = values.copy()
    for field in fields:
        if field not in values:
            continue
        value = values[field]
        if value is None and field in ("rssi", "gridOffMode", "maxTemp"):
            normalized.pop(field)
            continue
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            number = math.nan
        if not math.isfinite(number):
            raise ValueError(f"HTTP 200 report {path}.{field} must be a finite number")
        if isinstance(value, str):
            normalized[field] = int(number) if number.is_integer() else number
    return normalized


def _normalize_device_report(result: object) -> dict:
    if not isinstance(result, dict):
        raise ValueError(f"HTTP 200 report must be an object, got {type(result).__name__}")
    properties = result.get("properties")
    if not isinstance(properties, dict):
        raise ValueError("HTTP 200 report properties must be an object")
    packs = result.get("packData", [])
    if not isinstance(packs, list) or not all(isinstance(pack, dict) for pack in packs):
        raise ValueError("HTTP 200 report packData must be an array of objects")

    normalized = _normalize_report_numbers(properties, _NUMERIC_REPORT_FIELDS, "properties")
    for field in ("pass", "batCalTime"):
        value = normalized.get(field)
        if (
            (value is not None and not isinstance(value, (str, int, float)))
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            raise ValueError(f"HTTP 200 report properties.{field} must be a scalar")

    report = {**result, "properties": normalized}
    if "packData" in result:
        report["packData"] = [
            _normalize_report_numbers(pack, ("maxTemp",), f"packData[{idx}]")
            for idx, pack in enumerate(packs)
        ]
    serial = result.get("sn")
    if serial is not None and not isinstance(serial, (str, int)):
        raise ValueError("HTTP 200 report sn must be a string or integer")
    return report


def build_device_url(ip: str, endpoint: str, local_proxy_url: str = "") -> str:
    """Build Zendure device URL, including Node-RED testdevice loopback URLs."""
    endpoint = endpoint.strip("/")
    if str(ip).startswith("testdevice") and local_proxy_url:
        proxy_url = str(local_proxy_url).strip()
        if not proxy_url.startswith(("http://", "https://")):
            proxy_url = f"http://{proxy_url}"
        endpoint_suffix = f"/{endpoint}"
        if proxy_url.endswith(endpoint_suffix):
            proxy_url = proxy_url[: -len(endpoint_suffix)]
        return f"{proxy_url.rstrip('/')}/{ip}/{endpoint}"
    return f"http://{ip}/{endpoint}"


def _power_command_body(payload: dict, on_sent: Callable[[int], None]) -> dict:
    props = payload.get("properties") or {}
    if "inputLimit" not in props and "outputLimit" not in props:
        return {"json": payload}
    try:
        charge = max(0, int(props.get("inputLimit", 0)))
        discharge = max(0, int(props.get("outputLimit", 0)))
        mode = int(props.get("acMode", 0))
    except (TypeError, ValueError, OverflowError):
        return {"json": payload}
    if charge and discharge and mode not in (1, 2):
        return {"json": payload}
    watts = charge if mode == 1 else -discharge if mode == 2 else charge - discharge

    return {"data": _power_command_body_type()(payload, lambda: on_sent(watts))}


@cache
def _power_command_body_type():
    class PowerCommandBody(aiohttp.payload.JsonPayload):
        def __init__(self, value: dict, on_sent: Callable[[], None]) -> None:
            super().__init__(value)
            self._on_sent = on_sent

        async def write(self, writer):
            await super().write(writer)
            self._on_sent()

        async def write_with_length(self, writer, content_length):
            await super().write_with_length(writer, content_length)
            if content_length is None or content_length >= self.size:
                self._on_sent()

    return PowerCommandBody


def _exception_message(exc: Exception) -> str:
    message = str(exc).strip()
    return message if message else "POST returned no response"


@dataclass
class DeviceRequest:
    method: str
    payload: Optional[dict]
    future: asyncio.Future
    reason: str = "ha_call"


class DeviceClient:
    """Thin wrapper around aiohttp with a per-device outgoing queue."""

    def __init__(
        self,
        ip: str,
        logger: Callable,
        metrics=None,
        device_idx: int = 0,
        request_timeout: float = 60.0,
        separate_get_post_connections: bool = True,
        idle_connection_close_seconds: float = 600.0,
        on_power_command_sent: Callable[[int], None] | None = None,
    ):
        self.ip = ip
        self._log = logger
        self._metrics = metrics
        self._on_power_command_sent = on_power_command_sent
        self._device_idx = device_idx
        self._last_post_payload_json: str | None = None
        self._failure_streaks: dict[str, tuple[float, int, int]] = {}
        self._local_proxy_url = ""
        self._request_timeout = request_timeout
        self._separate_get_post_connections = separate_get_post_connections
        self._idle_connection_close_seconds = idle_connection_close_seconds
        self._queues: dict[str, asyncio.Queue[DeviceRequest]] = {}
        self._sessions: dict[str, Optional[aiohttp.ClientSession]] = {}
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._active_requests: dict[str, int] = {}
        self._last_activity_ts: dict[str, float] = {}

        session_keys = ["GET", "POST"] if separate_get_post_connections else ["SHARED"]
        for key in session_keys:
            self._sessions[key] = self._create_session()
            self._session_locks[key] = asyncio.Lock()
            self._active_requests[key] = 0
            self._last_activity_ts[key] = time.monotonic()

        self._queues["GET"] = asyncio.Queue()
        self._queues["POST"] = (
            asyncio.Queue()
            if separate_get_post_connections
            else self._queues["GET"]
        )
        worker_queues = [self._queues["GET"]]
        if separate_get_post_connections:
            worker_queues.append(self._queues["POST"])
        self._worker_tasks = [
            asyncio.ensure_future(self._worker(queue)) for queue in worker_queues
        ]
        self._idle_task = (
            asyncio.ensure_future(self._idle_session_cleanup())
            if idle_connection_close_seconds > 0
            else None
        )

    async def get(self) -> Optional[dict]:
        """Queue GET /properties/report and await the worker result."""
        return await self._enqueue("GET", None)

    async def post(self, payload: dict, *, reason: str = "ha_call") -> dict:
        """Queue POST /properties/write and await the worker result."""
        return await self._enqueue("POST", payload, reason)

    def set_local_proxy_url(self, local_proxy_url: str) -> None:
        """Store the last proxy URL for testdevice loopback requests."""
        self._local_proxy_url = local_proxy_url

    async def _enqueue(self, method: str, payload: Optional[dict], reason: str = "ha_call"):
        fut: asyncio.Future = asyncio.get_event_loop().create_future()
        await self._queues[method].put(
            DeviceRequest(method=method, payload=payload, future=fut, reason=reason)
        )
        self._set_queue_depth()
        return await fut

    async def _worker(self, queue: asyncio.Queue[DeviceRequest]) -> None:
        while True:
            request = await queue.get()
            self._set_queue_depth()
            try:
                if request.future.cancelled():
                    if request.method == "POST" and self._metrics is not None:
                        self._metrics.record_device_post_result(
                            self._device_idx, request.reason, "before_dispatch_cancelled", False
                        )
                    continue
                if request.method == "GET":
                    result = await self._execute_get()
                else:
                    result = await self._execute_post(request.payload or {}, reason=request.reason)
                if not request.future.done():
                    request.future.set_result(result)
            except asyncio.CancelledError:
                if not request.future.done():
                    request.future.cancel()
                raise
            except Exception as exc:
                if not request.future.done():
                    if request.method == "GET":
                        request.future.set_result(None)
                    else:
                        request.future.set_result(post_failure_response(
                            _exception_message(exc)
                        ))
                self._log(
                    f"Device {self.ip} queue worker error: {exc}",
                    level="WARNING",
                )
            finally:
                queue.task_done()
                self._set_queue_depth()

    def _log_failure(self, method: str, started_at: float, detail: str) -> None:
        finished_at = time.monotonic()
        last_logged_at, total, pending = self._failure_streaks.get(method, (0.0, 0, 0))
        total += 1
        pending += 1
        if total == 1 or finished_at - last_logged_at >= FAILURE_LOG_INTERVAL_SECONDS:
            subject = f"Zendure slot {self._device_idx + 1} ({self.ip}) {method}"
            summary = f" failures_since_last_log={pending} failures_in_streak={total}"
            self._log(
                f"{subject} failed: {detail} duration_ms={(finished_at - started_at) * 1000:.1f}"
                + summary,
                level="WARNING",
            )
            last_logged_at, pending = finished_at, 0
        self._failure_streaks[method] = (last_logged_at, total, pending)

    def _log_recovery(self, method: str, started_at: float) -> None:
        streak = self._failure_streaks.pop(method, None)
        if streak is not None:
            _, total, pending = streak
            self._log(
                f"Zendure slot {self._device_idx + 1} ({self.ip}) {method} recovered "
                f"duration_ms={(time.monotonic() - started_at) * 1000:.1f} "
                f"failures_since_last_log={pending} failures_in_streak={total}",
                level="INFO",
            )

    async def _execute_get(self) -> Optional[dict]:
        start = time.monotonic()
        if self._metrics is not None:
            self._metrics.start_outgoing(self._device_idx, "GET")
        success = False
        timeout = False
        session = None
        try:
            session = await self._start_request("GET")
            async with session.get(
                build_device_url(self.ip, "properties/report", self._local_proxy_url)
            ) as resp:
                if resp.status == 200:
                    result = _normalize_device_report(await resp.json(content_type=None))
                    success = True
                    self._log_recovery("GET", start)
                    return result
                self._log_failure("GET", start, f"HTTP {resp.status}")
                return None
        except Exception as exc:
            timeout = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
            self._log_failure("GET", start, f"{type(exc).__name__} {exc}".rstrip())
            return None
        finally:
            if self._metrics is not None:
                self._metrics.finish_outgoing(
                    self._device_idx,
                    "GET",
                    (time.monotonic() - start) * 1000.0,
                    success,
                    timeout,
                )
            if session is not None:
                await self._finish_request("GET")

    async def _execute_post(self, payload: dict, *, reason: str = "ha_call") -> dict:
        start = time.monotonic()
        if self._metrics is not None:
            self._metrics.start_outgoing(self._device_idx, "POST")
        success = False
        timeout = False
        session = None
        identical = False
        outcome = "before_dispatch_error"
        http_status = None
        try:
            session = await self._start_request("POST")
            payload_json = json.dumps(payload, sort_keys=True) if self._metrics is not None else None
            request_body = (
                _power_command_body(payload, self._on_power_command_sent)
                if self._on_power_command_sent is not None else {"json": payload}
            )
            request = session.post(
                build_device_url(self.ip, "properties/write", self._local_proxy_url),
                **request_body,
            )
            identical = payload_json is not None and payload_json == self._last_post_payload_json
            self._last_post_payload_json = payload_json
            outcome = "transport_error"
            async with request as resp:
                http_status = resp.status
                if http_status == 200:
                    result = await resp.json(content_type=None)
                    outcome = "unrecognized_reply"
                    if isinstance(result, dict):
                        acknowledged = result.get("success")
                        code = result.get("code")
                        if acknowledged is False:
                            outcome = "rejected"
                        elif acknowledged is True and (code is None or (type(code) is int and code == 0)):
                            outcome = "confirmed"
                    success = outcome != "rejected"
                    if success:
                        self._log_recovery("POST", start)
                    else:
                        error = "HTTP 200 device rejected the command"
                        self._log_failure("POST", start, error)
                        return {**result, POST_FAILED_KEY: True, POST_ERROR_KEY: error}
                    return result
                outcome = "http_error"
                self._log_failure("POST", start, f"HTTP {resp.status}")
                return post_failure_response(f"POST HTTP {resp.status}")
        except asyncio.CancelledError:
            outcome = "cancelled" if outcome != "before_dispatch_error" else "before_dispatch_cancelled"
            raise
        except Exception as exc:
            timeout = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
            if timeout and outcome == "transport_error":
                outcome = "timeout"
            elif http_status == 200 and isinstance(exc, (ValueError, UnicodeError)):
                outcome = "decode_error"
            self._log_failure("POST", start, f"{type(exc).__name__} {exc}".rstrip())
            return post_failure_response(_exception_message(exc))
        finally:
            if self._metrics is not None:
                self._metrics.finish_outgoing(
                    self._device_idx,
                    "POST",
                    (time.monotonic() - start) * 1000.0,
                    success,
                    timeout,
                )
                self._metrics.record_device_post_result(
                    self._device_idx, reason, outcome, identical, http_status,
                )
            if session is not None:
                await self._finish_request("POST")

    async def close_post_connection(self) -> None:
        """Close the POST HTTP session so the next POST creates a fresh socket."""
        await self._close_session(self._session_key("POST"))

    async def close_get_connection(self) -> None:
        """Close the GET HTTP session so sleeping devices keep no open socket."""
        await self._close_session(self._session_key("GET"))

    async def close_idle_connections(self, current_ts: float | None = None) -> None:
        """Close HTTP sessions that have been idle longer than the configured limit."""
        if self._idle_connection_close_seconds <= 0:
            return
        ts = time.monotonic() if current_ts is None else current_ts
        for key in list(self._sessions):
            if self._active_requests.get(key, 0) > 0:
                continue
            last_activity = self._last_activity_ts.get(key, ts)
            if ts - last_activity >= self._idle_connection_close_seconds:
                await self._close_session(key)

    async def close(self):
        if self._idle_task is not None:
            self._idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._idle_task
        for task in self._worker_tasks:
            task.cancel()
        for task in self._worker_tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        for queue in self._unique_queues():
            while not queue.empty():
                request = queue.get_nowait()
                if not request.future.done():
                    request.future.cancel()
                queue.task_done()
        self._set_queue_depth()
        for key in list(self._sessions):
            await self._close_session(key, force=True)

    def _set_queue_depth(self) -> None:
        if self._metrics is not None:
            depth = sum(queue.qsize() for queue in self._unique_queues())
            self._metrics.set_outgoing_queue_depth(self._device_idx, depth)

    def _session_key(self, method: str) -> str:
        return method if self._separate_get_post_connections else "SHARED"

    def _create_session(self) -> aiohttp.ClientSession:
        kwargs = {
            "timeout": aiohttp.ClientTimeout(total=self._request_timeout),
        }
        connector_cls = getattr(aiohttp, "TCPConnector", None)
        if connector_cls is not None:
            connector_kwargs = {"limit": 1, "limit_per_host": 1}
            if self._idle_connection_close_seconds > 0:
                connector_kwargs["keepalive_timeout"] = (
                    self._idle_connection_close_seconds
                )
            kwargs["connector"] = connector_cls(**connector_kwargs)
        return aiohttp.ClientSession(**kwargs)

    async def _start_request(self, method: str) -> aiohttp.ClientSession:
        key = self._session_key(method)
        async with self._session_locks[key]:
            session = self._sessions.get(key)
            if session is None:
                session = self._create_session()
                self._sessions[key] = session
            self._active_requests[key] += 1
            return session

    async def _finish_request(self, method: str) -> None:
        key = self._session_key(method)
        async with self._session_locks[key]:
            self._active_requests[key] = max(0, self._active_requests[key] - 1)
            self._last_activity_ts[key] = time.monotonic()

    async def _close_session(self, key: str, *, force: bool = False) -> None:
        session = None
        async with self._session_locks[key]:
            if not force and self._active_requests.get(key, 0) > 0:
                return
            session = self._sessions.get(key)
            self._sessions[key] = None
        if session is not None:
            await session.close()

    async def _idle_session_cleanup(self) -> None:
        interval = min(max(self._idle_connection_close_seconds / 2.0, 1.0), 60.0)
        while True:
            await asyncio.sleep(interval)
            await self.close_idle_connections()

    def _unique_queues(self) -> list[asyncio.Queue[DeviceRequest]]:
        queues = []
        seen = set()
        for queue in self._queues.values():
            if id(queue) in seen:
                continue
            seen.add(id(queue))
            queues.append(queue)
        return queues
