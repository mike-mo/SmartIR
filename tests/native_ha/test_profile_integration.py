"""Opt-in full SmartIR setup on HA 2026.9.3, with synthetic Broadlink hardware.

No package shells, extracted HA methods or tests.support imports. Socket/HTTP
egress is forbidden. The native Broadlink remote, service schemas, entity
platforms, restore store and SmartIR integration are real. This is not appliance
acceptance, Google cloud acceptance, or a Broadlink discovery/config-flow test.
"""

import asyncio
from base64 import b64decode
from collections import deque
from copy import deepcopy
import importlib
from importlib.metadata import version
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from tests.profile_fixtures import native_profile

ENABLED = os.environ.get("SMARTIR_PROFILE_HA") == "1"
ROOT = Path(__file__).resolve().parents[2]
ENTITY_ID = "climate.synthetic_profile"
REMOTE_ID = "remote.synthetic"

if ENABLED:
    if sys.platform != "linux" or sys.version_info < (3, 14, 2):
        raise RuntimeError("Candidate integration tests require Linux and Python >=3.14.2")
    if version("homeassistant") != "2026.9.3" or version("broadlink") != "0.19.0":
        raise RuntimeError("Install the exact requirements-candidate.txt runtime")

    from homeassistant.components import climate, remote
    from homeassistant.components.broadlink.remote import BroadlinkRemote
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import frame
    from homeassistant.helpers.storage import Store
    from homeassistant.setup import async_setup_component
    from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM


@unittest.skipUnless(ENABLED, "Set SMARTIR_PROFILE_HA=1 on the pinned Linux runtime")
class NativeProfileIntegration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix=".smartir-profile-ha-", dir=ROOT))
        self.addCleanup(shutil.rmtree, self.directory)
        destination = self.directory / "custom_components" / "smartir"
        shutil.copytree(ROOT / "custom_components" / "smartir", destination,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        codes = destination / "codes" / "climate"
        codes.mkdir(parents=True, exist_ok=True)
        self.profile = native_profile()
        (codes / "1.json").write_text(json.dumps(self.profile), encoding="utf-8")
        legacy = deepcopy(self.profile)
        del legacy["profileVersion"]
        del legacy["modeCapabilities"]
        legacy["operationModes"] = ["cool"]
        legacy["commands"] = {key: legacy["commands"][key] for key in ("off", "cool")}
        (codes / "2.json").write_text(json.dumps(legacy), encoding="utf-8")
        sys.path.insert(0, str(self.directory))
        self.addCleanup(sys.path.remove, str(self.directory))
        self._clear_custom_imports()
        self.addCleanup(self._clear_custom_imports)
        for target in ("socket.socket.connect", "socket.socket.connect_ex",
                       "socket.socket.sendto", "requests.sessions.Session.request"):
            blocker = patch(target, side_effect=AssertionError("Network forbidden in offline tests"))
            blocker.start()
            self.addCleanup(blocker.stop)
        blocker = patch("aiohttp.ClientSession._request",
                        new=AsyncMock(side_effect=AssertionError("HTTP forbidden")))
        blocker.start()
        self.addCleanup(blocker.stop)
        self.payloads = []
        self.outcomes = deque()
        self.started = asyncio.Queue()
        self.hass_instances = []
        self.addAsyncCleanup(self.stop_instances)
        await self.start_hass(US_CUSTOMARY_SYSTEM)

    def _clear_custom_imports(self):
        for name in list(sys.modules):
            if name == "custom_components" or name.startswith("custom_components.smartir"):
                del sys.modules[name]
        importlib.invalidate_caches()

    async def stop_instances(self):
        for hass in reversed(self.hass_instances):
            if not hass.is_stopping:
                await hass.async_stop(force=True)

    async def start_hass(self, units):
        self.hass = HomeAssistant(str(self.directory))
        self.hass_instances.append(self.hass)
        frame.async_setup(self.hass)
        self.hass.config.units = units
        self.hass.config.skip_pip = True  # All real dependencies are preinstalled and pinned.
        self.assertTrue(await async_setup_component(self.hass, "homeassistant", {}))
        self.assertTrue(await async_setup_component(self.hass, "remote", {}))

        async def request(function, packet):
            self.payloads.append(packet)
            self.started.put_nowait(packet)
            result = self.outcomes.popleft() if self.outcomes else None
            if isinstance(result, asyncio.Future):
                await result
            elif isinstance(result, Exception):
                raise result

        coordinator = SimpleNamespace(
            data=None, last_update_success=True,
            async_add_listener=Mock(return_value=lambda: None),
            async_request_refresh=AsyncMock(),
        )
        device = SimpleNamespace(
            unique_id="synthetic-offline", name="Synthetic offline remote",
            mac_address="00:00:00:00:00:00", fw_version=None, available=True,
            api=SimpleNamespace(manufacturer="Synthetic", model="Test", send_data=Mock()),
            update_manager=SimpleNamespace(coordinator=coordinator),
            async_request=request,
        )
        self.native_remote = BroadlinkRemote(
            device, Store(self.hass, 1, "synthetic_codes"), Store(self.hass, 1, "synthetic_flags"))
        self.native_remote.entity_id = REMOTE_ID
        await self.hass.data[remote.DATA_COMPONENT].async_add_entities([self.native_remote])
        self.config = {
            "smartir": {"check_updates": False},
            "climate": [
                {"platform": "smartir", "name": "Synthetic profile", "unique_id": "synthetic-1",
                 "device_code": 1, "controller_data": REMOTE_ID, "delay": 0.01},
                {"platform": "smartir", "name": "Synthetic legacy", "unique_id": "synthetic-2",
                 "device_code": 2, "controller_data": REMOTE_ID, "delay": 0.01},
            ],
        }
        (self.directory / "configuration.yaml").write_text(
            json.dumps(self.config), encoding="utf-8")
        self.assertTrue(await async_setup_component(self.hass, "smartir", self.config))
        self.assertTrue(await async_setup_component(self.hass, "climate", self.config))
        await self.hass.async_start()
        await self.hass.async_block_till_done()
        self.assertIsNotNone(self.state())
        self.assertTrue(self.hass.services.has_service("smartir", "set_climate_state"))
        component = importlib.import_module("custom_components.smartir")
        self.assertEqual(Path(component.__file__).parent,
                         self.directory / "custom_components" / "smartir")

    def state(self):
        return self.hass.states.get(ENTITY_ID)

    async def call(self, service, *, domain="climate", entity_id=ENTITY_ID, **data):
        await self.hass.services.async_call(
            domain, service, {"entity_id": entity_id, **data}, blocking=True)

    async def initialize_cool(self, target=72, fan="medium"):
        await self.call("set_climate_state", domain="smartir", hvac_mode="cool",
                        temperature=target, fan_mode=fan)

    async def rejected(self, service, **data):
        before = self.state()
        packets = len(self.payloads)
        with self.assertRaises(HomeAssistantError):
            await self.call(service, **data)
        self.assertIs(self.state(), before)
        self.assertEqual(len(self.payloads), packets)

    async def test_real_startup_unknown_state_and_explicit_initialization(self):
        self.assertEqual(self.state().state, "unknown")
        self.assertEqual(self.payloads, [])
        await self.rejected("turn_on")
        await self.rejected("set_hvac_mode", hvac_mode="cool")
        await self.initialize_cool()
        self.assertEqual(self.state().state, "cool")
        self.assertEqual(self.state().attributes["temperature"], 72)
        self.assertEqual(self.payloads, [b64decode(self.profile["commands"]["cool"]["medium"]["72"])])

    async def test_normal_services_resume_across_modes_and_hide_unsupported_selectors(self):
        await self.initialize_cool()
        for mode in ("auto", "dry", "fan_only"):
            await self.call("set_hvac_mode", hvac_mode=mode)
            self.assertNotIn("temperature", self.state().attributes)
            self.assertNotIn("target_temp_step", self.state().attributes)
            if mode != "fan_only":
                self.assertNotIn("fan_mode", self.state().attributes)
                self.assertNotIn("fan_modes", self.state().attributes)
                await self.rejected("set_fan_mode", fan_mode="auto")
            await self.rejected("set_temperature", temperature=74, hvac_mode="cool")
            await self.call("set_hvac_mode", hvac_mode="cool")
            self.assertEqual(self.state().attributes["temperature"], 72)
            self.assertEqual(self.state().attributes["fan_mode"], "medium")
        await self.call("set_temperature", temperature=74)
        await self.call("set_fan_mode", fan_mode="low")
        await self.call("turn_off")
        await self.call("turn_on")
        self.assertEqual(self.state().attributes["temperature"], 74)
        self.assertEqual(self.state().attributes["fan_mode"], "low")
        packets = len(self.payloads)
        await self.call("turn_on")
        self.assertEqual(len(self.payloads), packets)

    async def test_atomic_service_rejects_legacy_and_invalid_fixed_mode_settings(self):
        before = self.hass.states.get("climate.synthetic_legacy")
        await self.rejected("set_climate_state", domain="smartir",
                            entity_id="climate.synthetic_legacy", hvac_mode="cool", temperature=72)
        self.assertIs(self.hass.states.get("climate.synthetic_legacy"), before)
        for mode in ("auto", "dry", "fan_only"):
            await self.rejected("set_climate_state", domain="smartir",
                                hvac_mode=mode, temperature=72)
        for mode in ("auto", "dry"):
            await self.rejected("set_climate_state", domain="smartir",
                                hvac_mode=mode, fan_mode="auto")
        await self.rejected("set_climate_state", domain="smartir",
                            hvac_mode="fan_only", fan_mode="auto")
        await self.rejected("set_climate_state", domain="smartir", hvac_mode="heat")

    async def test_real_native_remote_preserves_all_synthetic_packets(self):
        expected = []
        for fan in ("auto", "high", "medium", "low"):
            for target in range(61, 90):
                await self.initialize_cool(target, fan)
                expected.append(b64decode(self.profile["commands"]["cool"][fan][str(target)]))
        for fan in ("high", "medium", "low"):
            await self.call("set_climate_state", domain="smartir", hvac_mode="fan_only", fan_mode=fan)
            expected.append(b64decode(self.profile["commands"]["fan_only"][fan]))
        for mode in ("auto", "dry", "off"):
            await self.call("set_hvac_mode", hvac_mode=mode)
            expected.append(b64decode(self.profile["commands"][mode]))
        self.assertEqual(self.payloads, expected)

    async def test_native_ha_metric_conversion_and_displayed_endpoints(self):
        await self.initialize_cool()
        self.hass.config.units = METRIC_SYSTEM
        for value, selected, shown in ((16.1, 61, 16.1), (22.5, 73, 22.8), (31.7, 89, 31.7)):
            await self.call("set_temperature", temperature=value)
            self.assertEqual(self.state().attributes["temperature"], shown)
            self.assertEqual(self.payloads[-1],
                             b64decode(self.profile["commands"]["cool"]["medium"][str(selected)]))
        for target in (16, 31.8, 60):
            await self.rejected("set_temperature", temperature=target)
        await self.call("set_hvac_mode", hvac_mode="auto")
        await self.call("set_climate_state", domain="smartir", hvac_mode="cool", temperature=22.5)
        self.assertEqual(self.state().attributes["temperature"], 22.8)

    async def test_real_restore_store_survives_restart_and_changed_display_unit(self):
        await self.initialize_cool()
        await self.call("set_hvac_mode", hvac_mode="fan_only")
        await self.call("set_fan_mode", fan_mode="high")
        await self.call("set_hvac_mode", hvac_mode="dry")
        await self.call("turn_off")
        await self.hass.async_stop()
        storage = self.directory / ".storage" / "core.restore_state"
        self.assertIn("smartir_requested_settings", storage.read_text(encoding="utf-8"))
        packets = len(self.payloads)
        await self.start_hass(METRIC_SYSTEM)
        self.assertEqual(len(self.payloads), packets)
        self.assertEqual(self.state().state, "off")
        await self.call("turn_on")
        self.assertEqual(self.state().state, "dry")
        await self.call("set_hvac_mode", hvac_mode="cool")
        self.assertEqual(self.state().attributes["temperature"], 22.2)
        self.assertEqual(self.state().attributes["fan_mode"], "medium")
        await self.call("set_hvac_mode", hvac_mode="fan_only")
        self.assertEqual(self.state().attributes["fan_mode"], "high")

    async def test_entity_platform_reload_restores_without_ir(self):
        await self.initialize_cool()
        await self.call("turn_off")
        packets = len(self.payloads)
        component = self.hass.data[climate.DATA_COMPONENT]
        reloaded = await component.async_prepare_reload()
        await component.async_setup(reloaded)
        await self.hass.async_block_till_done()
        self.assertEqual(len(self.payloads), packets)
        self.assertEqual(self.state().state, "off")
        await self.call("turn_on")
        self.assertEqual(self.state().attributes["temperature"], 72)

    async def test_waited_failures_cancellation_and_queued_validation(self):
        await self.initialize_cool()
        while not self.started.empty():
            self.started.get_nowait()
        before = self.state()
        gate = asyncio.get_running_loop().create_future()
        self.outcomes.append(gate)
        first = asyncio.create_task(self.call("set_hvac_mode", hvac_mode="fan_only"))
        await asyncio.wait_for(self.started.get(), 5)
        self.assertIs(self.state(), before)
        second = asyncio.create_task(self.call("set_temperature", temperature=80))
        await asyncio.sleep(0)
        gate.set_result(None)
        await first
        with self.assertRaises(HomeAssistantError):
            await second
        self.assertEqual(self.state().state, "fan_only")
        before = self.state()
        self.outcomes.append(HomeAssistantError("synthetic surfaced error"))
        with self.assertRaises(HomeAssistantError):
            await self.call("set_hvac_mode", hvac_mode="cool")
        self.assertEqual(self.state().state, before.state)
        self.assertEqual(self.state().attributes, before.attributes)
        while not self.started.empty():
            self.started.get_nowait()
        gate = asyncio.get_running_loop().create_future()
        self.outcomes.append(gate)
        pending = asyncio.create_task(self.call("set_hvac_mode", hvac_mode="cool"))
        await asyncio.wait_for(self.started.get(), 5)
        pending.cancel()
        try:
            with self.assertRaises(asyncio.CancelledError):
                await pending
        finally:
            if not gate.done():
                gate.cancel()
            await self.hass.async_block_till_done()
        self.assertEqual(self.state().state, "fan_only")
        await self.call("set_hvac_mode", hvac_mode="cool")

    async def test_native_remote_off_preflight_and_swallowed_error_limit(self):
        await self.call("turn_off", domain="remote", entity_id=REMOTE_ID)
        await self.rejected("set_climate_state", domain="smartir", hvac_mode="cool", temperature=72)
        await self.call("turn_on", domain="remote", entity_id=REMOTE_ID)
        self.outcomes.append(OSError("synthetic native swallowed error"))
        with self.assertLogs("homeassistant.components.broadlink.remote", "ERROR"):
            await self.initialize_cool()
        # A normal native-handler return remains indistinguishable from success.
        self.assertEqual(self.state().state, "cool")

    async def test_google_trait_discovery_limitation_is_explicit(self):
        from homeassistant.components.google_assistant.helpers import supported_traits_for_state
        from homeassistant.components.google_assistant.trait import FanSpeedTrait, TemperatureSettingTrait

        await self.initialize_cool()
        config = SimpleNamespace()
        for mode in ("cool", "fan_only", "auto", "dry"):
            await self.call("set_hvac_mode", hvac_mode=mode)
            traits = supported_traits_for_state(self.state())
            self.assertIn(TemperatureSettingTrait, traits)
            self.assertEqual(FanSpeedTrait in traits, mode in ("cool", "fan_only"))
            if FanSpeedTrait in traits:
                sync = FanSpeedTrait(self.hass, self.state(), config).sync_attributes()
                self.assertEqual([s["speed_name"] for s in sync["availableFanSpeeds"]["speeds"]],
                                 self.profile["modeCapabilities"][mode]["fanModes"])

    async def test_google_traits_dispatch_normal_services_after_initialization(self):
        from homeassistant.components.google_assistant.trait import (
            COMMAND_SET_FAN_SPEED, COMMAND_THERMOSTAT_SET_MODE,
            COMMAND_THERMOSTAT_TEMPERATURE_SETPOINT, FanSpeedTrait, TemperatureSettingTrait,
        )

        await self.initialize_cool()
        config = SimpleNamespace(should_report_state=False)
        data = SimpleNamespace(context=Context())

        async def set_mode(mode):
            trait = TemperatureSettingTrait(self.hass, self.state(), config)
            await trait.execute(COMMAND_THERMOSTAT_SET_MODE, data,
                                {"thermostatMode": mode}, None)

        for mode in ("auto", "dry"):
            await set_mode(mode)
            await set_mode("cool")
            self.assertEqual(self.state().attributes["temperature"], 72)
            self.assertEqual(self.state().attributes["fan_mode"], "medium")
        temperature = TemperatureSettingTrait(self.hass, self.state(), config)
        await temperature.execute(COMMAND_THERMOSTAT_TEMPERATURE_SETPOINT, data,
                                  {"thermostatTemperatureSetpoint": 24}, None)
        self.assertEqual(self.state().attributes["temperature"], 75)
        fan = FanSpeedTrait(self.hass, self.state(), config)
        await fan.execute(COMMAND_SET_FAN_SPEED, data, {"fanSpeed": "low"}, None)
        self.assertEqual(self.state().attributes["fan_mode"], "low")
        await set_mode("off")
        await set_mode("on")
        self.assertEqual(self.state().attributes["temperature"], 75)
        self.assertEqual(self.state().attributes["fan_mode"], "low")
        await set_mode("fan-only")
        fan = FanSpeedTrait(self.hass, self.state(), config)
        await fan.execute(COMMAND_SET_FAN_SPEED, data, {"fanSpeed": "high"}, None)
        self.assertEqual(self.state().attributes["fan_mode"], "high")
        await set_mode("dry")
        before = self.state()
        packets = len(self.payloads)
        # A stale Google fan trait must still fail at HA/SmartIR's service boundary.
        with self.assertRaises(HomeAssistantError):
            await fan.execute(COMMAND_SET_FAN_SPEED, data, {"fanSpeed": "low"}, None)
        self.assertIs(self.state(), before)
        self.assertEqual(len(self.payloads), packets)
