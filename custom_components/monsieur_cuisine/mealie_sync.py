"""Run the Mealie sync inside Home Assistant (engine: ``mcbridge/sync.py``).

Mealie is read every minute through the login of Home Assistant's own Mealie integration,
so no second token is needed. A change there starts a sync a few seconds later. The
account is compared every five minutes, or when the planner that the account coordinator
reads anyway has changed. The sync is off until its switch is turned on.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
import time
from typing import Any, Callable

import aiohttp
from yarl import URL

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .mcbridge.client import McApiError
from .mcbridge.sync import PLAN_DAYS, MealieMissing, SyncAborted, SyncEngine, SyncReport, new_state

_LOGGER = logging.getLogger(__name__)

MEALIE_DOMAIN = "mealie"
POLL_INTERVAL = timedelta(minutes=1)
FULL_INTERVAL = timedelta(minutes=5)
# Mealie saves a recipe or a week in several steps. Wait until it has been quiet for this long.
SETTLE_SECONDS = 10
# A short outage of either side is normal. Report it when it lasts.
QUIET_FAILURES = 3
MAX_CHANGES = 15

EVENT_MEALIE_CHANGED = f"{DOMAIN}_mealie_changed"
EVENT_SYNC_NOTICE = f"{DOMAIN}_mealie_sync"

# Notices that a person should see. Everything else is only listed at the sensor.
_NOTIFY = {"conflict", "plan_restored", "restored_in_account", "kept_in_account"}

TEXTS = {
    "de": {
        "title": "Abgleich Mealie und Monsieur Cuisine",
        "conflict": "„{name}“ wurde in Mealie und im Monsieur-Cuisine-Konto geändert. Die Fassung aus Mealie gilt.",
        "pulled": "„{name}“: Änderung aus der Monsieur-Cuisine-App in Mealie übernommen.",
        "imported": "„{name}“ aus der Monsieur-Cuisine-App in Mealie angelegt.",
        "deleted_in_account": "„{name}“ im Monsieur-Cuisine-Konto gelöscht, weil es in Mealie fehlt.",
        "kept_in_account": "„{name}“ fehlt in Mealie. Es stammt aus der Monsieur-Cuisine-App und bleibt dort stehen.",
        "restored_in_account": "„{name}“ fehlte im Monsieur-Cuisine-Konto und wurde dort wieder angelegt.",
        "plan_added": "{day}: „{name}“ aus der Monsieur-Cuisine-App in den Mealie-Plan übernommen.",
        "plan_removed": "{day}: „{name}“ aus dem Mealie-Plan entfernt, weil es in der App entfernt wurde.",
        "plan_moved": "„{name}“ im Mealie-Plan auf {day} verschoben, wie in der App.",
        "plan_restored": "Im Monsieur-Cuisine-Wochenplan fehlten {count} Gerichte auf einmal. Sie wurden aus Mealie "
                         "wieder eingetragen. Zum Entfernen bitte in Mealie löschen.",
        "deletions_held": "In Mealie fehlen {count} Rezepte auf einmal ({names}). Im Monsieur-Cuisine-Konto wurde "
                          "nichts gelöscht. „Jetzt abgleichen“ bestätigt das Löschen.",
        "recipe_failed": "„{name}“ ließ sich nicht abgleichen: {reason}",
        "plan_blocked": "{count} Gerichte kamen im Monsieur-Cuisine-Wochenplan nicht an. Weitere Versuche erst nach "
                        "„Jetzt abgleichen“.",
        "incomplete_times": "„{name}“: In Mealie fehlt die Vorbereitungs- oder Gesamtzeit.",
        "incomplete_ingredients": "„{name}“: In Mealie fehlen die Zutaten.",
        "incomplete_steps": "„{name}“: In Mealie fehlt die Anleitung.",
        "unreachable": "Seit {minutes} Minuten kein Abgleich möglich: {reason}",
    },
    "en": {
        "title": "Mealie and Monsieur Cuisine sync",
        "conflict": "“{name}” was changed in Mealie and in the Monsieur Cuisine account. The Mealie version is used.",
        "pulled": "“{name}”: change from the Monsieur Cuisine app copied to Mealie.",
        "imported": "“{name}” from the Monsieur Cuisine app added to Mealie.",
        "deleted_in_account": "“{name}” deleted from the Monsieur Cuisine account because Mealie no longer has it.",
        "kept_in_account": "“{name}” is gone from Mealie. It came from the Monsieur Cuisine app and stays there.",
        "restored_in_account": "“{name}” was missing from the Monsieur Cuisine account and was saved there again.",
        "plan_added": "{day}: “{name}” from the Monsieur Cuisine app added to the Mealie plan.",
        "plan_removed": "{day}: “{name}” removed from the Mealie plan because it was removed in the app.",
        "plan_moved": "“{name}” moved to {day} in the Mealie plan, as in the app.",
        "plan_restored": "{count} dishes were missing from the Monsieur Cuisine planner at once. They were added again "
                         "from Mealie. To remove them, delete them in Mealie.",
        "deletions_held": "{count} recipes are gone from Mealie at once ({names}). Nothing was deleted from the Monsieur "
                          "Cuisine account. “Sync now” confirms the deletion.",
        "recipe_failed": "“{name}” could not be synced: {reason}",
        "plan_blocked": "{count} dishes did not arrive in the Monsieur Cuisine planner. The next attempt follows "
                        "“Sync now”.",
        "incomplete_times": "“{name}”: the preparation or total time is missing in Mealie.",
        "incomplete_ingredients": "“{name}”: the ingredients are missing in Mealie.",
        "incomplete_steps": "“{name}”: the instructions are missing in Mealie.",
        "unreachable": "No sync for {minutes} minutes: {reason}",
    },
}


def mealie_configured(hass: HomeAssistant) -> bool:
    return bool(hass.config_entries.async_entries(MEALIE_DOMAIN))


class MealieApi:
    """The Mealie calls of the sync, with address and login of the Mealie integration."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def _call(self, method: str, path: str, *, binary: bool = False, **options: Any) -> Any:
        entries = self._hass.config_entries.async_loaded_entries(MEALIE_DOMAIN)
        client = getattr(entries[0].runtime_data, "client", None) if entries else None
        if client is None or client.session is None:
            raise SyncAborted("Mealie integration not loaded")
        headers = {"Authorization": f"Bearer {client.token}"}
        async with client.session.request(method, URL(client.api_host).joinpath(path), headers=headers,
                                          timeout=aiohttp.ClientTimeout(total=30), **options) as response:
            if response.status == 404:
                raise MealieMissing(path)
            if response.status >= 400:
                raise ValueError(f"Mealie: HTTP {response.status}")
            if binary:
                return await response.read()
            return await response.json(content_type=None) if response.status != 204 else None

    @staticmethod
    def _items(data: Any) -> list[dict[str, Any]]:
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise SyncAborted("Unexpected answer from Mealie")
        return data["items"]

    async def recipes(self) -> list[dict[str, Any]]:
        return self._items(await self._call("GET", "api/recipes", params={"page": "1", "perPage": "-1"}))

    async def recipe(self, key: str) -> dict[str, Any]:
        return await self._call("GET", f"api/recipes/{key}")

    async def create_recipe(self, name: str) -> str:
        return await self._call("POST", "api/recipes", json={"name": name})

    async def patch_recipe(self, slug: str, patch: dict[str, Any]) -> None:
        await self._call("PATCH", f"api/recipes/{slug}", json=patch)

    async def image(self, recipe_id: str) -> bytes | None:
        try:
            return await self._call("GET", f"api/media/recipes/{recipe_id}/images/original.webp", binary=True)
        except MealieMissing:
            return None

    async def put_image(self, slug: str, image: bytes) -> None:
        form = aiohttp.FormData()
        form.add_field("image", image, filename="cover.jpg", content_type="image/jpeg")
        form.add_field("extension", "jpg")
        await self._call("PUT", f"api/recipes/{slug}/image", data=form)

    async def plan(self, first: date, last: date) -> list[dict[str, Any]]:
        return self._items(await self._call("GET", "api/households/mealplans", params={
            "page": "1", "perPage": "-1", "start_date": first.isoformat(), "end_date": last.isoformat()}))

    async def add_plan(self, day: date, meal: str, *, recipe_id: str | None = None, title: str = "",
                       text: str = "") -> dict[str, Any]:
        return await self._call("POST", "api/households/mealplans", json={
            "date": day.isoformat(), "entryType": meal, "recipeId": recipe_id, "title": title, "text": text})

    async def move_plan(self, entry: dict[str, Any], day: date) -> None:
        kept = {k: entry[k] for k in ("id", "entryType", "title", "text", "recipeId", "groupId", "userId") if k in entry}
        await self._call("PUT", f"api/households/mealplans/{entry['id']}", json={**kept, "date": day.isoformat()})

    async def delete_plan(self, entry_id: Any) -> None:
        try:
            await self._call("DELETE", f"api/households/mealplans/{entry_id}")
        except MealieMissing:
            pass


class MealieSync:
    """Timing, saved state and messages of the sync for one account."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client, coordinator, account) -> None:
        self.hass, self.entry = hass, entry
        self._client, self._coordinator, self._account = client, coordinator, account
        self.mealie = MealieApi(hass)
        self._store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.mealie_sync.{entry.entry_id}")
        self._lock = asyncio.Lock()
        self._listeners: list[Callable[[], None]] = []
        self._stop: list[Callable[[], None]] = []
        self._again: Callable[[], None] | None = None
        self._texts = TEXTS["de" if (hass.config.language or "").startswith("de") else "en"]
        self._signature: str | None = None
        self._planner: str | None = None
        self._pending = False
        self._visible = False  # the regular comparison without a change does not flip the state
        self._last_full = 0.0
        self._failures = 0
        self._shown: str | None = None
        self.enabled = False
        self.state: dict[str, Any] = new_state()
        self.last_success: str | None = None
        self.problems: list[str] = []
        self.hints: list[str] = []
        self.changes: list[dict[str, str]] = []
        self.planned = 0

    # --- For the entities ---------------------------------------------------
    @property
    def status(self) -> str:
        if self._lock.locked() and self._visible:
            return "running"
        if not self.enabled:
            return "off"
        return "problem" if self.problems else "ok"

    @callback
    def async_add_listener(self, update: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(update)
        return lambda: self._listeners.remove(update)

    @callback
    def _tell(self) -> None:
        for update in list(self._listeners):
            update()

    # --- Start and stop -----------------------------------------------------
    async def async_load(self) -> None:
        saved = await self._store.async_load() or {}
        self.enabled = bool(saved.get("enabled"))
        self.state = {**new_state(), **(saved.get("state") or {})}
        self.last_success = saved.get("last_success")
        self.changes = saved.get("changes") or []
        self.planned = len(self.state["plan"])

    @callback
    def async_start(self) -> None:
        self._stop = [async_track_time_interval(self.hass, self._tick, POLL_INTERVAL),
                      self._account.async_add_listener(self._account_updated)]
        self._account_updated()

    @callback
    def async_stop(self) -> None:
        for stop in self._stop:
            stop()
        self._stop = []
        if self._again:
            self._again()
            self._again = None

    async def async_set_enabled(self, enabled: bool) -> None:
        self.enabled = enabled
        if not enabled:
            self.problems = []
            self._show_problems()
        await self._save()
        self._tell()
        if enabled:
            self._pending = True
            self._tick()

    async def _save(self) -> None:
        await self._store.async_save({"enabled": self.enabled, "state": self.state, "last_success": self.last_success,
                                      "changes": self.changes})

    # --- When to sync ---------------------------------------------------------
    @callback
    def _tick(self, _now: datetime | None = None) -> None:
        self._again = None
        if self.enabled and not self._lock.locked():
            self.entry.async_create_background_task(self.hass, self._poll(), f"{DOMAIN} mealie sync")

    @callback
    def _account_updated(self) -> None:
        """A dish was planned, moved or removed in the app."""
        planner = (self._account.data or {}).get("planner")
        if planner is None:
            return
        seen = json.dumps(sorted((str(row.get("id")), str(row.get("plannedTime"))) for row in planner))
        if self._planner is not None and seen != self._planner:
            self._pending = True
            self._soon()
        self._planner = seen

    @callback
    def _soon(self) -> None:
        if self._again is None and self.enabled:
            self._again = async_call_later(self.hass, SETTLE_SECONDS, self._tick)

    async def _read_signature(self) -> str:
        today = dt_util.now().date()
        recipes = [(r["id"], r.get("updatedAt"), r.get("image")) for r in await self.mealie.recipes()]
        plan = [(e["id"], e["date"], e["entryType"], e.get("recipeId"), e.get("title"), e.get("text"))
                for e in await self.mealie.plan(today, today + timedelta(days=PLAN_DAYS - 1))]
        text = json.dumps([sorted(recipes), sorted(plan, key=lambda e: str(e[0]))], default=str)
        return hashlib.sha256(text.encode()).hexdigest()

    async def _poll(self) -> None:
        try:
            signature = await self._read_signature()
        except (SyncAborted, MealieMissing, ValueError, KeyError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Mealie could not be read: %s", err)
            if time.monotonic() - self._last_full >= FULL_INTERVAL.total_seconds():
                self._last_full = time.monotonic()
                self._failed(f"Mealie ({err or type(err).__name__})")
            return
        if signature != self._signature:
            if self._signature is not None:
                self.hass.bus.async_fire(EVENT_MEALIE_CHANGED)
            self._signature = signature
            self._pending = True
            self._soon()
            return
        if self._pending or time.monotonic() - self._last_full >= FULL_INTERVAL.total_seconds():
            try:
                await self.async_run()
            except Exception:  # keep the timer alive; the reason is at the sensor
                _LOGGER.exception("Mealie sync failed")
                self._failed("unexpected error, see log")

    # --- One run --------------------------------------------------------------
    async def _covers(self, raw: dict[str, Any], photo: bytes | None) -> dict[str, Any]:
        from .mcbridge.cover_art import cover_pair
        names = [str(i.get("display") or i.get("note") or "") for i in raw.get("recipeIngredient") or []]
        return await self.hass.async_add_executor_job(cover_pair, raw["name"], names, photo)

    async def async_run(self, *, manual: bool = False, dry_run: bool = False) -> SyncReport | None:
        """Sync now. Returns None when one side was not reachable."""
        async with self._lock:
            self._visible = manual or dry_run or self._pending
            self._tell()
            engine = SyncEngine(self.mealie, self._client, self.state, covers=self._covers, save=self._save,
                                today=lambda: dt_util.now().date(), zone=dt_util.DEFAULT_TIME_ZONE,
                                language=self._client.language)
            if not dry_run:
                self._pending, self._last_full = False, time.monotonic()
            report = None
            try:
                report = await engine.run(dry_run=dry_run, manual=manual)
            except (SyncAborted, MealieMissing, McApiError, ValueError, KeyError, aiohttp.ClientError,
                    TimeoutError) as err:
                _LOGGER.warning("Mealie sync interrupted: %s", err or type(err).__name__)
                self._failed(str(err) or type(err).__name__)
            else:
                if not dry_run:
                    await self._finished(report)
            partial = engine.report
        self._tell()
        if not dry_run and partial.actions:
            if partial.mealie_changed:
                self.hass.bus.async_fire(EVENT_MEALIE_CHANGED)
            await self._account.async_request_refresh()
            await self._coordinator.async_request_refresh()
        return report

    def text(self, item: tuple[str, dict[str, Any]]) -> str:
        key, values = item
        if "day" in values:
            day = date.fromisoformat(values["day"])
            values = {**values, "day": f"{day:%d.%m.}" if self._texts is TEXTS["de"] else values["day"]}
        return self._texts[key].format(**values)

    async def _finished(self, report: SyncReport) -> None:
        now = dt_util.now().isoformat(timespec="seconds")
        self._failures, self.last_success, self.planned = 0, now, report.planned
        self.problems = [self.text(item) for item in report.problems]
        self.hints = [self.text(item) for item in report.hints]
        notices = [self.text(item) for item in report.notices]
        self.changes = ([{"time": now, "text": text} for text in notices] + self.changes)[:MAX_CHANGES]
        await self._save()
        if important := [self.text(item) for item in report.notices if item[0] in _NOTIFY]:
            persistent_notification.async_create(self.hass, "\n\n".join(important), self._texts["title"],
                                                 f"{DOMAIN}_mealie_notice")
        if notices or report.problems:
            self.hass.bus.async_fire(EVENT_SYNC_NOTICE, {"changes": notices, "problems": self.problems})
        self._show_problems()

    @callback
    def _failed(self, reason: str) -> None:
        """One side is not reachable. Keep quiet about short outages."""
        self._failures += 1
        if self._failures >= QUIET_FAILURES:
            minutes = round(self._failures * FULL_INTERVAL.total_seconds() / 60)
            self.problems = [self._texts["unreachable"].format(minutes=minutes, reason=reason)]
            self._show_problems(self._texts["unreachable"])
        self._tell()

    @callback
    def _show_problems(self, marker: str | None = None) -> None:
        """One notification for the open problems, replaced only when they change."""
        marker = marker or "\n\n".join(self.problems) or None
        if marker == self._shown:
            return
        self._shown = marker
        if marker:
            persistent_notification.async_create(self.hass, "\n\n".join(self.problems), self._texts["title"],
                                                 f"{DOMAIN}_mealie_problem")
        else:
            persistent_notification.async_dismiss(self.hass, f"{DOMAIN}_mealie_problem")
