"""Keep the recipes and the meal plan of Mealie and a Monsieur Cuisine account in step.

No Home Assistant dependency: the caller passes the Mealie access, the account client,
the picture source and the saved state (see ``mealie_sync.py``).

The state holds both sides as they were after the last sync. A side has changed when it
differs from its own saved copy, so the engine never has to guess which one is newer:

* changed in Mealie only: the account copy is updated in place.
* changed in the account only: the changed fields are written to Mealie.
* changed on both sides: Mealie wins and a notice is reported.
* deleted in Mealie: the account copy is deleted, but only copies made from Mealie and
  never more than MAX_DELETIONS at once without confirmation.
* deleted in the account: the recipe is saved there again.

The planner of the account knows days, not meals. A recipe that is planned twice on one
day in Mealie is therefore one entry there.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import hashlib
import json
import logging
import time
from typing import Any, Awaitable, Callable, Protocol

import aiohttp

from .account import plan_date, planner_windows
from .client import McApiError
from .mealie import (RecipeIncomplete, content, content_from_api, keep_account_steps, patch_for_mealie,
                     recipe_from_mealie, same_title)
from .payload import STATUS_PRIVATE
from .private import SaveUnverified, has_images, save_private

_LOGGER = logging.getLogger(__name__)

MAX_DELETIONS = 2
PLAN_DAYS = 30
# Waiting times after a failed recipe, so that a refused recipe is not sent every few minutes.
_RETRY_SECONDS = (600, 3600, 6 * 3600, 24 * 3600)
_ITEM_ERRORS = (McApiError, SaveUnverified, ValueError, KeyError, TypeError, aiohttp.ClientError, TimeoutError)
_MEALS = (("breakfast", ("frühstück", "breakfast")), ("snack", ("snack",)), ("dessert", ("dessert", "nachtisch")),
          ("lunch", ("mittag", "lunch")))


class MealieMissing(Exception):
    """Mealie does not know this recipe any more."""


class SyncAborted(Exception):
    """One side gave no usable answer; nothing was changed because of it."""


class MealieAccess(Protocol):
    async def recipes(self) -> list[dict[str, Any]]: ...
    async def recipe(self, key: str) -> dict[str, Any]: ...
    async def create_recipe(self, name: str) -> str: ...
    async def patch_recipe(self, slug: str, patch: dict[str, Any]) -> None: ...
    async def image(self, recipe_id: str) -> bytes | None: ...
    async def put_image(self, slug: str, image: bytes) -> None: ...
    async def plan(self, first: date, last: date) -> list[dict[str, Any]]: ...
    async def add_plan(self, day: date, meal: str, *, recipe_id: str | None = None, title: str = "",
                       text: str = "") -> Any: ...
    async def move_plan(self, entry: dict[str, Any], day: date) -> None: ...
    async def delete_plan(self, entry_id: Any) -> None: ...


@dataclass
class SyncReport:
    """What one run did. ``notices`` and ``problems`` are (key, placeholders) for translation."""

    actions: list[str] = field(default_factory=list)
    notices: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    problems: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    hints: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    recipes: int = 0
    planned: int = 0
    mealie_changed: bool = False


def new_state() -> dict[str, Any]:
    return {"links": {}, "ignored": [], "failed": {}, "plan": {}, "notes": {}, "plan_blocked": False}


def _rev(row: dict[str, Any]) -> str:
    """The change marker of a recipe in the account's list."""
    if marker := row.get("lastUpdated"):
        return str(marker)
    return hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _stamp(row: dict[str, Any]) -> str:
    """Mealie's change time. Lists and single recipes may write UTC differently."""
    return str(row.get("updatedAt") or "").replace("Z", "+00:00")


def _title(row: dict[str, Any]) -> str:
    return row.get("title") or row.get("name") or ""


def _pair(day: date, key: Any) -> str:
    return f"{day.isoformat()}|{key}"


def _split(pair: str) -> tuple[date, str]:
    day, _, key = pair.partition("|")
    return date.fromisoformat(day), key


class SyncEngine:
    """One sync run at a time; the caller holds the lock and keeps ``state`` between runs."""

    def __init__(self, mealie: MealieAccess, account, state: dict[str, Any], *,
                 covers: Callable[[dict[str, Any], bytes | None], Awaitable[dict[str, Any]]],
                 save: Callable[[], Awaitable[None]], today: Callable[[], date], zone,
                 language: str = "de-DE", now: Callable[[], float] = time.time) -> None:
        self.mealie, self.account, self.state = mealie, account, state
        for key, value in new_state().items():
            state.setdefault(key, value)
        self.covers, self.save, self.today, self.zone = covers, save, today, zone
        self.language, self.now = language, now
        self.report = SyncReport()
        self.dry_run = False

    async def run(self, *, dry_run: bool = False, manual: bool = False) -> SyncReport:
        """Sync once. ``manual`` confirms held deletions and retries what failed before."""
        self.report, self.dry_run = SyncReport(), dry_run
        if manual and not dry_run:
            self.state["failed"] = {}
            self.state["plan_blocked"] = False
        listed = {row["id"]: row for row in await self.mealie.recipes()}
        if not listed and self.state["links"]:
            raise SyncAborted("Mealie returned no recipes")
        await self._sync_recipes(listed, manual)
        await self._sync_plan(listed)
        self.report.recipes = len(self.state["links"])
        for item in self.state["failed"].values():
            self.report.problems.append(("recipe_failed", {"name": item["name"], "reason": item["reason"]}))
        await self._save()
        return self.report

    async def _save(self) -> None:
        if not self.dry_run:
            await self.save()

    def _act(self, text: str) -> bool:
        """Record an action. False means dry run: report only."""
        self.report.actions.append(text)
        return not self.dry_run

    # --- Recipes ----------------------------------------------------------
    async def _own_recipes(self) -> dict[int, dict[str, Any]]:
        rows: dict[int, dict[str, Any]] = {}
        page, total = 1, None
        while total is None or len(rows) < total:
            data = await self.account.list_own_recipes(page=page, size=50)
            batch = data.get("recipes") if isinstance(data, dict) else None
            if not isinstance(batch, list) or not isinstance(data.get("total"), int):
                raise SyncAborted("Unexpected recipe list from the account")
            total = data["total"]
            before = len(rows)
            rows.update({row["id"]: row for row in batch if row.get("status") != "trash"})
            if not batch or len(rows) == before:
                break
            page += 1
        return rows

    async def _is_gone(self, recipe_id: int) -> bool:
        """True only when the account confirms that a recipe missing from the list is deleted."""
        try:
            stored = await self.account.get_own_recipe(recipe_id)
        except McApiError as err:
            if err.status in (401, 403) or err.status >= 500:
                raise
            return True
        return stored.get("status") == "trash"

    def _content(self, raw: dict[str, Any]):
        try:
            recipe = recipe_from_mealie(raw, language=self.language)
        except RecipeIncomplete as err:
            return None, {"incomplete": str(err)}
        return recipe, content(recipe)

    async def _sync_recipes(self, listed: dict[str, dict[str, Any]], manual: bool) -> None:
        own = await self._own_recipes()
        links = self.state["links"]
        await self._delete_missing(listed, own, manual)
        for mealie_id, row in sorted(listed.items(), key=lambda item: item[1].get("name") or ""):
            failed = self.state["failed"].get(mealie_id)
            if failed and failed["rev"] == _stamp(row) and self.now() < failed["next"]:
                continue
            try:
                await self._sync_recipe(mealie_id, row, own)
            except _ITEM_ERRORS as err:
                if isinstance(err, McApiError) and err.status == 401:
                    raise
                _LOGGER.warning("Recipe %s could not be synced: %s", row.get("name"), err or type(err).__name__)
                tries = (failed or {}).get("tries", 0)
                try:  # Storing the drawn cover has moved Mealie's change time.
                    row = await self.mealie.recipe(mealie_id)
                except (MealieMissing, *_ITEM_ERRORS):
                    pass
                self.state["failed"][mealie_id] = {
                    "name": row.get("name"), "rev": _stamp(row), "tries": tries + 1,
                    "reason": (str(err) or type(err).__name__)[:160],
                    "next": self.now() + _RETRY_SECONDS[min(tries, len(_RETRY_SECONDS) - 1)]}
            else:
                self.state["failed"].pop(mealie_id, None)
            await self._save()
        for mealie_id in [key for key in self.state["failed"] if key not in listed and not key.startswith("mc:")]:
            del self.state["failed"][mealie_id]
        await self._import_new(listed, own)
        for link in links.values():
            if link.get("m", {}).get("incomplete"):
                self.report.hints.append(("incomplete_" + link["m"]["incomplete"], {"name": link["name"]}))

    async def _delete_missing(self, listed, own, manual: bool) -> None:
        links = self.state["links"]
        missing = []
        for mealie_id in [key for key in links if key not in listed]:
            try:
                await self.mealie.recipe(mealie_id)
            except MealieMissing:
                missing.append(mealie_id)
        if len(missing) > MAX_DELETIONS and not manual:
            self.report.problems.append(("deletions_held", {"count": len(missing), "names": ", ".join(
                links[key]["name"] for key in missing[:5])}))
            return
        for mealie_id in missing:
            link = links[mealie_id]
            if link.get("origin") == "account":
                # Someone created this recipe in the app. Leave it there and stop syncing it.
                self.report.notices.append(("kept_in_account", {"name": link["name"]}))
                if not self.dry_run:
                    self.state["ignored"].append(link["mc"])
                    del links[mealie_id]
                continue
            if self._act(f"delete in account: {link['name']}"):
                await self._forget_plan(mealie_id)
                if link["mc"] in own:
                    await self.account.trash_recipe(link["mc"])
                    own.pop(link["mc"], None)
                self.state["ignored"].append(link["mc"])
                del links[mealie_id]
                self.report.notices.append(("deleted_in_account", {"name": link["name"]}))
                await self._save()

    async def _forget_plan(self, mealie_id: str) -> None:
        """Drop planner entries of an account recipe that is being replaced or deleted."""
        plan = self.state["plan"]
        pairs = [pair for pair in plan if _split(pair)[1] == mealie_id]
        ids = [entry for pair in pairs for entry in plan.pop(pair)]
        try:
            await self.account.remove_planner_entries(ids)
        except McApiError as err:
            if err.status == 401:
                raise
            _LOGGER.debug("Planner entries %s were already gone: %s", ids, err)

    async def _sync_recipe(self, mealie_id: str, row: dict[str, Any], own: dict[int, dict[str, Any]]) -> None:
        links = self.state["links"]
        link = links.get(mealie_id)
        if link and link["mc"] not in own:
            if not await self._is_gone(link["mc"]):
                return
            self.report.notices.append(("restored_in_account", {"name": row["name"]}))
            link = None
            if not self.dry_run:
                await self._forget_plan(mealie_id)
                self.state["ignored"].append(links.pop(mealie_id)["mc"])
        if link is None:
            taken = {item["mc"] for item in links.values()}
            twins = [item for key, item in own.items() if key not in taken and same_title(_title(item), row["name"])]
            twins.sort(key=lambda item: (item.get("status") == STATUS_PRIVATE, _rev(item)), reverse=True)
            if twins:
                await self._adopt(mealie_id, row, twins[0])
            else:
                await self._create(mealie_id, row, own)
            return

        account_row = own[link["mc"]]
        raw = recipe = stored = None
        mealie_now, account_now = link["m"], link["c"]
        if link.get("m_rev") != _stamp(row) or link.get("image") != row.get("image"):
            raw = await self.mealie.recipe(mealie_id)
            recipe, mealie_now = self._content(raw)
        if link.get("c_rev") != _rev(account_row):
            stored = await self.account.get_own_recipe(link["mc"])
            account_now = content_from_api(stored)
        new_image = bool(raw) and raw.get("image") != link.get("image")
        mealie_changed = mealie_now != link["m"] or new_image
        account_changed = account_now != link["c"]

        if mealie_changed and recipe is not None:
            if account_changed:
                self.report.notices.append(("conflict", {"name": row["name"]}))
            if self._act(f"update in account: {row['name']}"):
                stored = stored or await self.account.get_own_recipe(link["mc"])
                await self._push(mealie_id, link, raw, recipe, stored, new_image=new_image, keep=not account_changed)
        elif account_changed:
            if self._act(f"update in Mealie: {row['name']}"):
                raw = raw or await self.mealie.recipe(mealie_id)
                await self._pull(mealie_id, link, raw, account_now)
        elif not self.dry_run:
            # Same content: remember the markers so that the next runs skip the details.
            link.update(m=mealie_now, m_rev=_stamp(row), c_rev=_rev(account_row), slug=row["slug"],
                        name=row["name"])

    async def _images(self, mealie_id: str, raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The cover pair for the account. A drawn cover is stored in Mealie as well."""
        source = await self.mealie.image(mealie_id) if raw.get("image") else None
        images = await self.covers(raw, source)
        drawn = (self.state["links"].get(mealie_id) or {}).get("drawn")
        if source is None:
            await self.mealie.put_image(raw["slug"], images["details"])
            raw = await self.mealie.recipe(mealie_id)
            drawn = raw.get("image")
            self.report.mealie_changed = True
        images["ai_generated"] = bool(drawn) and drawn == raw.get("image")
        return images, raw

    def _linked(self, mealie_id: str, raw: dict[str, Any], mealie_content, saved: dict[str, Any], *,
                origin: str, drawn: str | None) -> dict[str, Any]:
        # The markers come from the lists; None makes the next run read the details once.
        return {"mc": saved["id"], "slug": raw["slug"], "name": raw["name"], "origin": origin, "m": mealie_content,
                "m_rev": None, "image": raw.get("image"), "drawn": drawn, "c": content_from_api(saved), "c_rev": None}

    async def _create(self, mealie_id: str, row: dict[str, Any], own: dict[int, dict[str, Any]]) -> None:
        raw = await self.mealie.recipe(mealie_id)
        recipe, now = self._content(raw)
        if recipe is None:
            self.report.hints.append(("incomplete_" + now["incomplete"], {"name": row["name"]}))
            return
        if not self._act(f"create in account: {row['name']}"):
            return
        images, raw = await self._images(mealie_id, raw)
        saved = await save_private(self.account, recipe, images=images)
        own[saved["id"]] = saved
        self.state["links"][mealie_id] = self._linked(
            mealie_id, raw, now, saved, origin="mealie", drawn=raw.get("image") if images["ai_generated"] else None)

    async def _adopt(self, mealie_id: str, row: dict[str, Any], twin: dict[str, Any]) -> None:
        """Link two recipes of the same name instead of saving a duplicate."""
        raw = await self.mealie.recipe(mealie_id)
        recipe, now = self._content(raw)
        if recipe is None:
            self.report.hints.append(("incomplete_" + now["incomplete"], {"name": row["name"]}))
            return
        stored = await self.account.get_own_recipe(twin["id"])
        same = (stored.get("status") == STATUS_PRIVATE and has_images(stored)
                and content_from_api(stored) == now)
        if not self._act(f"link{'' if same else ' and update'} in account: {row['name']}"):
            return
        link = self._linked(mealie_id, raw, now, stored, origin="mealie", drawn=None)
        if same:
            self.state["links"][mealie_id] = link
        else:
            await self._push(mealie_id, link, raw, recipe, stored, new_image=not has_images(stored), keep=False)

    async def _push(self, mealie_id: str, link: dict[str, Any], raw: dict[str, Any], recipe, stored: dict[str, Any],
                    *, new_image: bool, keep: bool) -> None:
        images = None
        if new_image or not has_images(stored):
            images, raw = await self._images(mealie_id, raw)
        now = content(recipe)

        def adjust(payload):
            if keep:
                keep_account_steps(payload, link["m"].get("steps") or [], link["c"]["steps"], stored, now["steps"])

        saved = await save_private(self.account, recipe, images=images, stored=stored, adjust=adjust)
        drawn = link.get("drawn")
        if images:
            drawn = raw.get("image") if images["ai_generated"] else None
        self.state["links"][mealie_id] = self._linked(
            mealie_id, raw, now, saved, origin=link.get("origin", "mealie"), drawn=drawn)

    async def _pull(self, mealie_id: str, link: dict[str, Any], raw: dict[str, Any], account_now) -> None:
        patch = patch_for_mealie(link["c"], account_now, raw, language=self.language)
        if patch:
            await self.mealie.patch_recipe(raw["slug"], patch)
            raw = await self.mealie.recipe(mealie_id)
            self.report.mealie_changed = True
            self.report.notices.append(("pulled", {"name": raw["name"]}))
        _, now = self._content(raw)
        link.update(m=now, m_rev=None, c=account_now, c_rev=None, slug=raw["slug"], name=raw["name"],
                    image=raw.get("image"))

    async def _import_new(self, listed, own) -> None:
        """Private recipes that someone created in the app or on the website become Mealie recipes."""
        taken = {link["mc"] for link in self.state["links"].values()} | set(self.state["ignored"])
        for recipe_id, row in own.items():
            key = f"mc:{recipe_id}"
            failed = self.state["failed"].get(key)
            if (recipe_id in taken or row.get("status") != STATUS_PRIVATE
                    or any(same_title(item["name"], _title(row)) for item in listed.values())
                    or (failed and self.now() < failed["next"])):
                continue
            if not self._act(f"create in Mealie: {_title(row)}"):
                continue
            try:
                stored = await self.account.get_own_recipe(recipe_id)
                now = content_from_api(stored)
                slug = await self.mealie.create_recipe(now["title"])
                raw = await self.mealie.recipe(slug)
                await self.mealie.patch_recipe(slug, patch_for_mealie(None, now, raw, language=self.language))
                raw = await self.mealie.recipe(raw["id"])
            except _ITEM_ERRORS as err:
                if isinstance(err, McApiError) and err.status == 401:
                    raise
                tries = (failed or {}).get("tries", 0)
                self.state["failed"][key] = {
                    "name": _title(row), "rev": None, "tries": tries + 1,
                    "reason": (str(err) or type(err).__name__)[:160],
                    "next": self.now() + _RETRY_SECONDS[min(tries, len(_RETRY_SECONDS) - 1)]}
                continue
            self.state["failed"].pop(key, None)
            _, mealie_now = self._content(raw)
            self.state["links"][raw["id"]] = self._linked(raw["id"], raw, mealie_now, stored, origin="account",
                                                          drawn=None)
            listed[raw["id"]] = raw
            self.report.mealie_changed = True
            self.report.notices.append(("imported", {"name": raw["name"]}))
            await self._save()

    # --- Meal plan --------------------------------------------------------
    async def _planner(self, first: date) -> dict[tuple[date, int], dict[str, Any]]:
        """Entries of the account's planner as (day, recipe id) -> {"ids", "name", "url"}."""
        end = first + timedelta(days=PLAN_DAYS)
        found: dict[tuple[date, int], dict[str, Any]] = {}
        for lower, upper in planner_windows(first, end, self.zone):
            for row in (await self.account.get_weekly_planner(lower, upper))["weeklyPlanner"]:
                day, recipe = plan_date(row.get("plannedTime")), row.get("recipe") or {}
                recipe_id = recipe.get("id") or row.get("recipeId")
                if day is None or not first <= day < end or recipe_id is None or row.get("id") is None:
                    continue
                entry = found.setdefault((day, int(recipe_id)), {"ids": [], "name": "", "url": ""})
                entry["name"] = recipe.get("name") or recipe.get("title") or entry["name"]
                url = recipe.get("url")
                entry["url"] = url if isinstance(url, str) and url.startswith("https://") and "null" not in url else ""
                if row["id"] not in entry["ids"]:
                    entry["ids"].append(row["id"])
        return found

    async def _sync_plan(self, listed: dict[str, dict[str, Any]]) -> None:
        first = self.today()
        last = first + timedelta(days=PLAN_DAYS - 1)
        account_id = {key: link["mc"] for key, link in self.state["links"].items() if key in listed}
        mealie_id = {value: key for key, value in account_id.items()}
        base: dict[str, list] = {pair: ids for pair, ids in self.state["plan"].items()
                                 if _split(pair)[0] >= first and _split(pair)[1] in account_id}
        entries = await self.mealie.plan(first, last)
        planned: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            if entry.get("recipeId") in account_id:
                planned.setdefault(_pair(plan_date(entry["date"]), entry["recipeId"]), []).append(entry)

        def linked(found):
            return {_pair(day, mealie_id[key]): value["ids"] for (day, key), value in found.items() if key in mealie_id}

        found = await self._planner(first)
        account = linked(found)
        lost = [pair for pair in base if pair in planned and pair not in account]
        if lost and not self.dry_run:
            # An incomplete answer must not remove dishes from Mealie: ask a second time.
            found = await self._planner(first)
            account = linked(found)
            lost = [pair for pair in lost if pair not in account]

        # Moved to another day in the app: the entry keeps its id.
        for pair in list(lost):
            _, recipe = _split(pair)
            target = next((key for key, ids in account.items() if _split(key)[1] == recipe and key not in base
                           and key not in planned and set(ids) & set(base[pair])), None)
            if target is None:
                continue
            lost.remove(pair)
            day = _split(target)[0]
            if self._act(f"move in Mealie plan: {listed[recipe]['name']} -> {day}"):
                for entry in planned[pair]:
                    await self.mealie.move_plan(entry, day)
                planned[target] = planned.pop(pair)
                del base[pair]
                base[target] = account[target]
                self.report.mealie_changed = True
                self.report.notices.append(("plan_moved", {"name": listed[recipe]["name"], "day": day.isoformat()}))

        if len(lost) > MAX_DELETIONS:
            self.report.notices.append(("plan_restored", {"count": len(lost)}))
            for pair in lost:
                del base[pair]
        else:
            for pair in lost:
                day, recipe = _split(pair)
                if self._act(f"remove from Mealie plan: {day} {listed[recipe]['name']}"):
                    for entry in planned.pop(pair):
                        await self.mealie.delete_plan(entry["id"])
                    del base[pair]
                    self.report.mealie_changed = True
                    self.report.notices.append(("plan_removed", {"name": listed[recipe]["name"], "day": day.isoformat()}))

        # Removed in Mealie: take the entries that this sync knows out of the planner.
        surplus = []
        for pair in [key for key in base if key not in planned]:
            ids = account.pop(pair, None)
            if ids and self._act(f"remove from account planner: {_split(pair)[0]} {listed[_split(pair)[1]]['name']}"):
                surplus += ids
            if not self.dry_run:
                del base[pair]
        await self._catalogue_plan(found, mealie_id, entries, first, surplus)
        await self.account.remove_planner_entries(surplus)

        for pair in planned:
            if pair in account:
                base[pair] = account[pair]
        await self._store_plan(base)
        await self._add_to_planner([pair for pair in planned if pair not in account], base, account_id, listed,
                                   first, linked)
        for pair, ids in account.items():
            if pair in planned:
                continue
            day, recipe = _split(pair)
            if self._act(f"add to Mealie plan: {day} {listed[recipe]['name']}"):
                await self.mealie.add_plan(day, self._meal(listed[recipe]), recipe_id=recipe)
                base[pair] = ids
                self.report.mealie_changed = True
                self.report.notices.append(("plan_added", {"name": listed[recipe]["name"], "day": day.isoformat()}))
        await self._store_plan(base)
        self.report.planned = len(base)

    async def _store_plan(self, base: dict[str, list]) -> None:
        if not self.dry_run:
            self.state["plan"] = dict(sorted(base.items()))
            await self._save()

    async def _add_to_planner(self, missing: list[str], base, account_id, listed, first, linked) -> None:
        """Plan the missing dishes in the account and check that they arrived.

        After the first one the planner is read again. If the dish is not there, no more are
        sent: otherwise every run would add the same dishes again.
        """
        if self.state["plan_blocked"]:
            if missing:
                self.report.problems.append(("plan_blocked", {"count": len(missing)}))
            return
        sent: list[str] = []
        for pair in sorted(missing):
            day, recipe = _split(pair)
            if not self._act(f"add to account planner: {day} {listed[recipe]['name']}"):
                continue
            await self.account.add_planner_entry(account_id[recipe], day)
            sent.append(pair)
            if len(sent) == 1 or pair == max(missing):
                account = linked(await self._planner(first))
                arrived = [key for key in sent if key in account]
                base.update({key: account[key] for key in arrived})
                await self._store_plan(base)
                if len(arrived) < len(sent):
                    self.state["plan_blocked"] = True
                    self.report.problems.append(("plan_blocked", {"count": len(missing) - len(arrived)}))
                    return

    async def _catalogue_plan(self, found, mealie_id, entries, first: date, surplus: list) -> None:
        """Dishes planned in the app that are no own recipes appear in Mealie as a note with a link."""
        notes = {pair: entry for pair, entry in self.state["notes"].items() if _split(pair)[0] >= first}
        present = {str(entry["id"]) for entry in entries}
        foreign = {_pair(day, key): value for (day, key), value in found.items()
                   if key not in mealie_id and key not in self.state["ignored"]}
        for pair, note in list(notes.items()):
            if pair not in foreign:
                if str(note) in present and self._act(f"remove note from Mealie plan: {pair}"):
                    await self.mealie.delete_plan(note)
                    self.report.mealie_changed = True
                notes.pop(pair)
            elif str(note) not in present:
                if self._act(f"remove from account planner: {pair}"):
                    surplus += foreign[pair]["ids"]
                notes.pop(pair)
                foreign.pop(pair)
        for pair, value in foreign.items():
            if pair in notes or not value["name"]:
                continue
            day = _split(pair)[0]
            if self._act(f"add note to Mealie plan: {day} {value['name']}"):
                entry = await self.mealie.add_plan(day, "dinner", title=value["name"], text=value["url"])
                notes[pair] = entry["id"]
                self.report.mealie_changed = True
                self.report.notices.append(("plan_added", {"name": value["name"], "day": day.isoformat()}))
        if not self.dry_run:
            self.state["notes"] = notes

    @staticmethod
    def _meal(row: dict[str, Any]) -> str:
        names = " ".join(str(c.get("name") or "") for c in row.get("recipeCategory") or []).casefold()
        return next((meal for meal, words in _MEALS if any(word in names for word in words)), "dinner")
