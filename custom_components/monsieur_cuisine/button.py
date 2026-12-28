"""Button: sync with Mealie now, also confirms held deletions."""
from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DATA_MEALIE, DOMAIN
from .entity import McMealieEntity, main_device_id


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, add: AddEntitiesCallback) -> None:
    runtime = hass.data[DOMAIN][entry.entry_id]
    if sync := runtime.get(DATA_MEALIE):
        add([McMealieButton(sync, entry, main_device_id(runtime["coordinator"]))])


class McMealieButton(McMealieEntity, ButtonEntity):
    _attr_icon = "mdi:cloud-sync-outline"

    def __init__(self, sync, entry: ConfigEntry, device_id: str | None) -> None:
        super().__init__(sync, device_id, "mealie_sync_now")
        self._entry = entry

    async def async_press(self) -> None:
        # A first sync takes minutes. The sensor shows the progress.
        self._entry.async_create_background_task(self.hass, self._sync.async_run(manual=True),
                                                 f"{DOMAIN} mealie sync now")
