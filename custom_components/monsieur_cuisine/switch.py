"""Switch: keep Mealie and the account in step."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DATA_MEALIE, DOMAIN
from .entity import McMealieEntity, main_device_id


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    if sync := runtime.get(DATA_MEALIE):
        add([McMealieSwitch(sync, main_device_id(runtime["coordinator"]))])


class McMealieSwitch(McMealieEntity, SwitchEntity):
    _attr_icon = "mdi:sync"

    def __init__(self, sync, device_id: str | None) -> None:
        super().__init__(sync, device_id, "mealie_sync")

    @property
    def is_on(self) -> bool:
        return self._sync.enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._sync.async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._sync.async_set_enabled(False)
