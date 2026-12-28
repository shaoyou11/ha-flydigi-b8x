"""Confirmed automatic/manual mode selection."""
from homeassistant.components.select import SelectEntity
from .entity import B8XEntity
from .protocol import EFFECTS, NORMAL_MAX

MODES = {'自动调节': 0, '手动固定': 1}


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([B8XMode(entry.runtime_data), B8XEffect(entry.runtime_data)])


class B8XMode(B8XEntity, SelectEntity):
    _attr_options = list(MODES)
    _attr_icon = 'mdi:tune'

    def __init__(self, coordinator):
        super().__init__(coordinator, 'mode', '运行模式')

    @property
    def available(self):
        if not super().available:
            return False
        status = self.coordinator.data
        return status.mode_raw in (0, 1) and not status.overclock and status.wind_level <= NORMAL_MAX

    @property
    def current_option(self):
        if not self.coordinator.data:
            return None
        return next((name for name, value in MODES.items()
                     if value == self.coordinator.data.mode_raw), None)

    async def async_select_option(self, option):
        await self.coordinator.async_control('mode', MODES[option])


class B8XEffect(B8XEntity, SelectEntity):
    """Opt-in effect selector, independent of the light power switch."""

    _attr_entity_registry_enabled_default = False
    _attr_options = list(EFFECTS)
    _attr_icon = 'mdi:palette'

    def __init__(self, coordinator):
        super().__init__(coordinator, 'effect', '灯效（实验性）')

    @property
    def available(self):
        return super().available and self.coordinator.data.can_select_effect

    @property
    def current_option(self):
        return self.coordinator.data.effect_name if self.coordinator.data else None

    async def async_select_option(self, option):
        await self.coordinator.async_control('effect', EFFECTS[option])
