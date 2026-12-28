"""Save a recipe privately in the account and check what the service stored."""
from __future__ import annotations

from typing import Any, Callable

from .cover import saved_as_reviewed
from .models import Recipe
from .payload import STATUS_PRIVATE, build_payload

_IMAGE_FIELDS = (("details", "detailsImage"), ("thumbnail", "thumbnail"))


class SaveUnverified(ValueError):
    """The service answered, but the stored recipe differs from the one that was sent."""


def _stored_image(stored: dict[str, Any], field: str) -> dict[str, Any] | None:
    """The write format for a picture that the recipe already has."""
    media = stored.get(field) or {}
    landscape = media.get("landscapeMedia") or {}
    media_id = landscape.get("id") or media.get("landscapeMediaId")
    if not media_id:
        return None
    generated = landscape.get("isAiGenerated", media.get("landscapeIsAiGenerated"))
    return {"landscapeMediaId": media_id, "portraitMediaId": None,
            "portraitIsAiGenerated": bool(generated), "landscapeIsAiGenerated": bool(generated)}


def has_images(stored: dict[str, Any]) -> bool:
    return all(_stored_image(stored, field) for _, field in _IMAGE_FIELDS)


async def save_private(client, recipe: Recipe, *, images: dict[str, Any] | None = None,
                       stored: dict[str, Any] | None = None,
                       adjust: Callable[[dict[str, Any]], Any] | None = None) -> dict[str, Any]:
    """Create a private recipe, or update ``stored`` in place. Returns the recipe as stored.

    images: {"details": jpeg, "thumbnail": jpeg, "ai_generated": bool}. Without it an update
    keeps the pictures that the stored recipe has.
    """
    pictures: dict[str, Any] = {}
    if images:
        for role, field in _IMAGE_FIELDS:
            media_id = await client.upload_cover(images[role], role)
            pictures[field] = {"landscapeMediaId": media_id, "portraitMediaId": None,
                               "portraitIsAiGenerated": images["ai_generated"],
                               "landscapeIsAiGenerated": images["ai_generated"]}
    else:
        pictures = {field: _stored_image(stored or {}, field) for _, field in _IMAGE_FIELDS}
        if not all(pictures.values()):
            raise ValueError("A private recipe needs a cover")

    def payload_for(existing):
        payload = build_payload(recipe, status=STATUS_PRIVATE, existing=existing)
        payload.update(pictures)
        if adjust:
            adjust(payload)
        return payload

    payload = payload_for(stored)
    if stored is None:
        recipe_id = (await client.create_recipe(payload))["id"]
        saved = await client.get_own_recipe(recipe_id)
        if saved.get("status") != STATUS_PRIVATE:
            # The service keeps a new recipe as a draft. Its own editor then saves
            # the same recipe once more as private (observed on 30 November 2026).
            await client.update_recipe(recipe_id, payload_for(saved))
            saved = await client.get_own_recipe(recipe_id)
    else:
        recipe_id = stored["id"]
        await client.update_recipe(recipe_id, payload)
        saved = await client.get_own_recipe(recipe_id)
    if not saved_as_reviewed(saved, payload):
        raise SaveUnverified(recipe_id)
    return saved
