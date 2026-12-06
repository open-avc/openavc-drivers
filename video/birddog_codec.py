"""
OpenAVC BirdDog Encoder/Decoder Driver.

Controls BirdDog NDI encoders and decoders via the REST API (port 8080).

Supported models: Mini, Flex (Encode/Decode), 4K HDMI, 4K SDI, Studio NDI,
PLAY, Quad, and newer converters with the same API.

Encoders convert HDMI/SDI input into an NDI source on the network.
Decoders receive an NDI source and output it to HDMI/SDI.
Some models (Mini, Studio, 4K, Quad) can switch between encode and decode mode.

REST API (port 8080, HTTP, JSON, no authentication):
  GET  /about           — Device info (hostname, firmware, format)
  GET  /List            — Available NDI sources on the network (JSON object)
  GET  /connectTo       — Current decode source {"sourceName": "..."}
  POST /connectTo       — Select decode source  {"sourceName": "SOURCE_NAME"}
  GET  /operationmode   — Current mode (text: "Encode" or "Decode")
  GET  /refresh         — Trigger NDI source list refresh
  GET  /reboot          — Reboot device
  GET  /restart         — Restart video engine

WebSocket (port 6790):
  Real-time status updates. Used for monitoring; not required for control.

Reference:
  - BirdDog REST API: https://birddog.tv/AV/API/index.html
  - Bitfocus Companion module: github.com/bitfocus/companion-module-birddog-converters
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from openavc.drivers.base import BaseDriver
from openavc.utils.logger import get_logger

log = get_logger(__name__)


class BirdDogCodecDriver(BaseDriver):
    """BirdDog NDI encoder/decoder driver via REST API."""

    DRIVER_INFO = {
        "id": "birddog_codec",
        "name": "BirdDog NDI Encoder/Decoder",
        "manufacturer": "BirdDog",
        "category": "video",
        "version": "1.5.6",
        # The connection lifecycle hooks this driver overrides landed in 0.24.0.
        "min_platform_version": "0.25.0",
        "author": "OpenAVC",
        "description": (
            "Controls BirdDog NDI encoders and decoders via REST API. "
            "Select NDI sources on decoders, monitor input/output status, "
            "reboot, and refresh source lists."
        ),
        "source_url": "https://birddog.tv/AV/API/index.html",
        "tags": ["ndi", "encoder", "decoder", "video-distribution"],
        "verified": False,
        "simulated": True,
        "ports": [8080],
        "compatible_models": [
            {
                "manufacturer": "BirdDog",
                "models": [
                    "Mini",
                    "Flex Encode",
                    "Flex Decode",
                    "4K HDMI",
                    "4K SDI",
                    "Studio NDI",
                    "PLAY",
                    "Quad",
                ],
                "confidence": "untested",
            },
        ],
        "transport": "http",
        "help": {
            "overview": (
                "Controls BirdDog NDI encoders and decoders — Mini, Flex, "
                "4K HDMI, 4K SDI, Studio NDI, PLAY, Quad, and similar models.\n\n"
                "For decoders: select which NDI source to display, cycle "
                "through available sources, and monitor the active source.\n\n"
                "For encoders: monitor input status and NDI source name.\n\n"
                "No external software, SDK, or runtime required."
            ),
            "setup": (
                "1. Enter the device's IP address (find it via BirdDog Central "
                "or your network's DHCP table).\n"
                "2. Default port is 8080.\n"
                "3. No authentication is required.\n"
                "4. For decoders, use 'select_source' with the full NDI source "
                "name (e.g., 'BIRDDOG-P200 (Camera)').\n"
                "5. Use 'refresh_sources' to update the available source list."
            ),
        },
        "default_config": {
            "host": "",
            "port": 8080,
            "poll_interval": 5,
        },
        "config_schema": {
            "host": {"type": "string", "required": True, "label": "IP Address"},
            "port": {"type": "integer", "default": 8080, "label": "REST API Port"},
            "poll_interval": {
                "type": "integer",
                "default": 5,
                "min": 0,
                "label": "Poll Interval (sec)",
            },
        },
        "state_variables": {
            "hostname": {"type": "string", "label": "Hostname"},
            "ndi_name": {"type": "string", "label": "NDI Source Name"},
            "firmware": {"type": "string", "label": "Firmware Version"},
            "model": {"type": "string", "label": "Model"},
            "operation_mode": {
                "type": "enum",
                "values": ["Encode", "Decode"],
                "label": "Operation Mode",
            },
            "decode_source": {
                "type": "string",
                "label": "Current NDI Source",
            },
            "source_count": {
                "type": "integer",
                "label": "Available NDI Sources",
            },
            "ndi_sources": {
                "type": "string",
                "label": "NDI Source List",
                "help": (
                    "JSON list of the NDI source names the device currently "
                    "sees — powers the Select NDI Source dropdown."
                ),
            },
        },
        "commands": {
            "select_source": {
                "label": "Select NDI Source",
                "params": {
                    "source_name": {
                        "type": "string",
                        "required": True,
                        "label": "NDI Source Name",
                        "options_state": "ndi_sources",
                        "help": (
                            "Full NDI source name as it appears on the network "
                            "(e.g., 'BIRDDOG-P200 (Camera)'). The dropdown lists "
                            "the sources the device currently sees; use "
                            "'refresh_sources' to update it."
                        ),
                    },
                },
                "help": "Switch the decoder to receive the specified NDI source.",
            },
            "next_source": {
                "label": "Next NDI Source",
                "params": {},
                "help": "Switch to the next available NDI source in the list.",
            },
            "previous_source": {
                "label": "Previous NDI Source",
                "params": {},
                "help": "Switch to the previous available NDI source in the list.",
            },
            "refresh_sources": {
                "label": "Refresh NDI Sources",
                "params": {},
                "help": "Trigger a refresh of the available NDI source list.",
            },
            "reboot": {
                "label": "Reboot Device",
                "params": {},
            },
            "restart_video": {
                "label": "Restart Video",
                "params": {},
                "help": "Restart the video engine without a full reboot.",
            },
        },
        "device_settings": {
            "ndi_name": {
                "type": "string",
                "label": "NDI Source Name",
                "help": (
                    "The name other devices use to subscribe to this NDI source. "
                    "Only applies when device is in Encode mode. Must be unique "
                    "across all NDI devices on the network."
                ),
                # Read-back comes from GET /encodesetup (NDIName), NOT /about
                # (HostName) — those are distinct values. The old state_key
                # pointed at hostname, so this setting showed the wrong value.
                "state_key": "ndi_name",
                "default": "BIRDDOG",
                "setup": True,
                "unique": True,
            },
            "hostname": {
                "type": "string",
                "label": "Device Hostname",
                "help": (
                    "The network hostname of this encoder/decoder. Shown in "
                    "BirdDog Central and mDNS/DNS-SD discovery."
                ),
                "state_key": "hostname",
                "default": "BIRDDOG",
                "setup": True,
                "unique": True,
            },
            "operation_mode": {
                "type": "enum",
                "label": "Operation Mode",
                "help": (
                    "Switch between Encode (HDMI/SDI in, NDI out) and Decode "
                    "(NDI in, HDMI/SDI out) mode. Only supported on dual-mode "
                    "models (Mini, Studio, 4K, Quad)."
                ),
                "values": ["Encode", "Decode"],
                "state_key": "operation_mode",
                "default": "Encode",
                "setup": False,
            },
        },
        # Quick Action strip: the decoder controls an operator reaches for,
        # plus the disruptive reboot/restart behind a confirm.
        "actions": [
            {"id": "select_source", "kind": "command", "icon": "list"},
            {"id": "next_source", "kind": "command", "icon": "chevron-right"},
            {"id": "previous_source", "kind": "command", "icon": "chevron-left"},
            {"id": "refresh_sources", "kind": "command", "icon": "refresh-cw"},
            {
                "id": "restart_video",
                "kind": "command",
                "icon": "rotate-ccw",
                "confirm": "Restart the video engine? Output drops briefly.",
            },
            {
                "id": "reboot",
                "kind": "command",
                "icon": "power",
                "confirm": "Reboot the device? It drops offline until it restarts.",
            },
        ],
        "discovery": {
            # An OUI written as an MA-M block is read as one from OpenAVC
            # 0.36.0; an older release skips this block and still runs the
            # driver.
            "requires": "0.36.0",
            # BirdDog NDI encoders/decoders advertise NDI on `_ndi._tcp`
            # (claimed by ndi_source) and expose the BirdDog REST API on
            # TCP 8080, but 8080 is too generic to use as a hint — every
            # web admin UI on the LAN opens it. OUI D4:20:00:A is BirdDog
            # Australia's MA-M block (the /24 around it is split among other
            # companies). Factory default hostname is
            # `birddog-<xxxxx>` per the Eyes P200 / BirdUI manuals.
            "oui": ["d4:20:00:a"],
            "hostname": ["^birddog-", "^BirdDog-"],
            "manufacturer_alias": ["birddog", "bird-dog", "bird dog"],
        },
    }

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._client: httpx.AsyncClient | None = None
        self._base_url: str = ""
        # Cached NDI source list: [source_name, ...]
        self._sources: list[str] = []

    async def _create_transport(self, transport_type: str) -> None:
        """Driver-owned session: REST over HTTP on the web UI port.

        No platform transport — the httpx client is the connection, so
        ``self.transport`` stays None and _link_alive()/_close_session()
        report and retire the client instead.
        """
        host = self.config.get("host", "")
        port = self.config.get("port", 8080)
        self._base_url = f"http://{host}:{port}"
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=5.0,
        )

    async def _post_connect(self) -> None:
        # Verify the device answers before `connected` is declared; the
        # /about read also fills the identity states.
        host = self.config.get("host", "")
        port = self.config.get("port", 8080)
        try:
            about = await self._api_get("about")
            if not about:
                raise ConnectionError("No response from device")

            # Handle both current and legacy firmware
            hostname = about.get("HostName") or about.get("MyHostName", "")
            if not hostname:
                raise ConnectionError("Unexpected response from device")

            self.set_state("hostname", hostname)
            self.set_state("model", about.get("Format", ""))
            self.set_state("firmware", about.get("FirmwareVersion", ""))
            log.info(
                f"[{self.device_id}] Connected to BirdDog "
                f"{about.get('Format', '')} at {host}:{port} ({hostname})"
            )
        except ConnectionError:
            raise
        except Exception as e:
            raise ConnectionError(
                f"Failed to connect to BirdDog at {host}:{port}: {e}"
            )

    async def _initial_sync(self) -> None:
        # Query operation mode, source list, and current source
        await self._refresh_state()

    def _link_alive(self) -> bool:
        return self._client is not None

    async def _close_session(self) -> None:
        client = self._client
        self._client = None
        if client is not None:
            await client.aclose()
        self._sources.clear()

    async def send_command(
        self, command: str, params: dict[str, Any] | None = None
    ) -> Any:
        """Execute a command on the encoder/decoder."""
        params = params or {}

        if not self._client:
            raise ConnectionError(f"[{self.device_id}] Not connected")

        match command:
            case "select_source":
                source_name = params.get("source_name", "")
                if not source_name:
                    log.warning(f"[{self.device_id}] select_source requires source_name")
                    return

                await self._api_post("connectTo", {"sourceName": source_name})
                self.set_state("decode_source", source_name)
                log.info(f"[{self.device_id}] Selected source: {source_name}")

            case "next_source":
                await self._cycle_source(1)

            case "previous_source":
                await self._cycle_source(-1)

            case "refresh_sources":
                await self._api_get("refresh")
                await self._update_source_list()
                log.info(
                    f"[{self.device_id}] Refreshed sources: "
                    f"{len(self._sources)} available"
                )

            case "reboot":
                await self._api_get("reboot")
                log.info(f"[{self.device_id}] Rebooting device")

            case "restart_video":
                await self._api_get("restart")
                log.info(f"[{self.device_id}] Restarting video engine")

            case _:
                log.warning(f"[{self.device_id}] Unknown command: {command}")

    async def set_device_setting(self, key: str, value: Any) -> Any:
        """Write a device setting to the encoder/decoder via REST API."""
        if not self._client:
            raise ConnectionError(f"[{self.device_id}] Not connected")

        match key:
            case "ndi_name":
                await self._api_post("encodesetup", {"NDIName": str(value)})
                self.set_state("ndi_name", str(value))
                log.info(f"[{self.device_id}] Set NDI name to '{value}'")

            case "hostname":
                await self._api_post("about", {"HostName": str(value)})
                self.set_state("hostname", str(value))
                log.info(f"[{self.device_id}] Set hostname to '{value}'")

            case "operation_mode":
                # Note: not all models support mode switching
                await self._api_post("operationmode", {"mode": str(value)})
                self.set_state("operation_mode", str(value))
                log.info(f"[{self.device_id}] Set operation mode to '{value}'")

            case _:
                raise ValueError(f"Unknown device setting: {key}")

    async def poll(self) -> None:
        """Query device status.

        Every transport error (a refused or reset connection, a reply cut
        off, a timeout) propagates so the platform's poll loop can take the
        device offline. Anything else, a body that is not JSON for one, is
        logged and the poll returns.
        """
        if not self._client:
            return

        try:
            await self._refresh_state()
        except httpx.TransportError as exc:
            raise ConnectionError(
                f"BirdDog codec at {self._base_url} not responding: {exc}"
            ) from exc
        except Exception:
            log.exception(f"[{self.device_id}] Poll error")

    # --- Internal helpers ---

    async def _refresh_state(self) -> None:
        """Query operation mode, current source, and source list."""
        # Operation mode
        mode_resp = await self._api_get_text("operationmode")
        if mode_resp:
            mode = mode_resp.strip().strip('"')
            self.set_state("operation_mode", mode)

        # Current decode source
        connect = await self._api_get("connectTo")
        if connect and "sourceName" in connect:
            old_source = self.get_state("decode_source")
            new_source = connect["sourceName"]
            self.set_state("decode_source", new_source)
            if new_source != old_source and new_source:
                log.info(f"[{self.device_id}] Current source: {new_source}")

        # NDI encode name — a separate value from the hostname, read from
        # GET /encodesetup (NDIName). Only meaningful in Encode mode; decoders
        # 404 the endpoint. This backs the ndi_name device_setting's read-back.
        if self.get_state("operation_mode") == "Encode":
            encode = await self._api_get("encodesetup")
            if encode and isinstance(encode, dict):
                ndi = encode.get("NDIName")
                if ndi is not None:
                    self.set_state("ndi_name", ndi)

        # Source list
        await self._update_source_list()

    async def _update_source_list(self) -> None:
        """Query and cache the available NDI source list."""
        sources = await self._api_get("List")
        if sources and isinstance(sources, dict):
            # The /List endpoint returns {"SourceName1": "addr", "SourceName2": "addr", ...}
            self._sources = list(sources.keys())
            self.set_state("source_count", len(self._sources))
            # Publish the names as a JSON list so select_source can offer them
            # as a dropdown (options_state: ndi_sources).
            self.set_state("ndi_sources", json.dumps(self._sources))

    async def _cycle_source(self, direction: int) -> None:
        """Cycle to the next or previous NDI source."""
        if not self._sources:
            await self._update_source_list()

        if not self._sources:
            log.warning(f"[{self.device_id}] No NDI sources available")
            return

        current = self.get_state("decode_source") or ""
        try:
            idx = self._sources.index(current)
            new_idx = (idx + direction) % len(self._sources)
        except ValueError:
            new_idx = 0

        new_source = self._sources[new_idx]
        await self._api_post("connectTo", {"sourceName": new_source})
        self.set_state("decode_source", new_source)
        log.info(f"[{self.device_id}] Switched to source: {new_source}")

    async def _api_get(self, endpoint: str) -> dict | None:
        """Send a GET request, return parsed JSON.

        Transport errors propagate so the BaseDriver watchdog can react.
        """
        if not self._client:
            return None
        resp = await self._client.get(f"/{endpoint}")
        if resp.status_code == 200:
            return resp.json()
        return None

    async def _api_get_text(self, endpoint: str) -> str | None:
        """Send a GET request, return raw text.

        Transport errors propagate so the BaseDriver watchdog can react.
        """
        if not self._client:
            return None
        resp = await self._client.get(f"/{endpoint}")
        if resp.status_code == 200:
            return resp.text
        return None

    async def _api_post(self, endpoint: str, body: dict) -> dict | None:
        """Send a POST request with JSON body.

        Transport errors propagate so the BaseDriver watchdog can react.
        """
        if not self._client:
            return None
        resp = await self._client.post(
            f"/{endpoint}",
            json=body,
            headers={"Content-Type": "application/json"},
        )
        if resp.status_code == 200 and resp.text:
            # Not every endpoint answers with JSON — /operationmode echoes the
            # mode as plain text, for one. Tolerate that instead of crashing
            # the caller (e.g. the operation_mode device-setting write).
            try:
                return resp.json()
            except (json.JSONDecodeError, ValueError):
                return None
        return None
