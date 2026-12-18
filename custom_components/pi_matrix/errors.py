"""Translated Home Assistant errors."""

from typing import Any

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .const import DOMAIN


def ha_error(key: str, **placeholders: Any) -> HomeAssistantError:
    """A `HomeAssistantError` whose message is the `exceptions.<key>` translation."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()} or None,
    )


def invalid(key: str, **placeholders: Any) -> ServiceValidationError:
    """A `ServiceValidationError` for input the caller can fix."""
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=key,
        translation_placeholders={k: str(v) for k, v in placeholders.items()} or None,
    )
