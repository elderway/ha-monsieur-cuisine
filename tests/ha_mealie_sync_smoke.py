"""Mealie sync inside Home Assistant, against simulated HTTP servers for Mealie and the account.

Run separately from the stubbed unit suite, with Home Assistant Core and Pillow installed.
"""
import io
import json
import sys
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType, SimpleNamespace
from unittest import IsolatedAsyncioTestCase, main
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from custom_components.monsieur_cuisine import async_setup_entry, async_unload_entry  # noqa: E402
from custom_components.monsieur_cuisine.const import DATA_MEALIE, DOMAIN  # noqa: E402
from custom_components.monsieur_cuisine.mcbridge import client as client_module  # noqa: E402
from custom_components.monsieur_cuisine.mealie_sync import EVENT_MEALIE_CHANGED  # noqa: E402
from custom_components.monsieur_cuisine.sensor import McMealieStatus  # noqa: E402

RECIPE = {
    "id": "0b1c", "slug": "gemusesuppe", "name": "Gemüsesuppe", "description": "Mild.", "recipeServings": 3.0,
    "prepTime": "10 Min.", "performTime": "20 Min.", "totalTime": "30 Min.", "image": None, "updatedAt": "t1",
    "recipeCategory": [{"name": "Abendessen"}], "nutrition": {}, "extras": {},
    "recipeIngredient": [{"quantity": 3.0, "unit": None, "food": {"name": "Möhren"}, "note": "", "display": "3 Möhren"}],
    "recipeInstructions": [
        {"title": "", "summary": "Möhren zugeben", "text": "Möhren in den Mixtopf geben."},
        {"title": "", "summary": "Möhren zerkleinern", "text": "**5 Sek. / Stufe 5** zerkleinern."}]}


class MealieSyncInHomeAssistant(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hass = HomeAssistant(self.enterContext(TemporaryDirectory()))
        self.hass.config.language = "de"
        old_zone = dt_util.DEFAULT_TIME_ZONE
        dt_util.set_default_time_zone(ZoneInfo("Europe/Berlin"))
        self.addCleanup(dt_util.set_default_time_zone, old_zone)
        self.today = dt_util.now().date()
        self.recipe = json.loads(json.dumps(RECIPE))
        self.plan = [{"id": 5, "date": self.today.isoformat(), "entryType": "dinner", "recipeId": "0b1c", "title": "", "text": ""}]
        self.picture = None
        self.mealie_down = False
        self.stored, self.planner, self.uploads, self.writes = {}, [], [], []

        async def mealie(request):
            if self.mealie_down:
                return web.json_response({}, status=502)
            self.assertEqual(request.headers["Authorization"], "Bearer mealie-token")
            path = request.path
            if path == "/api/recipes":
                return web.json_response({"items": [self.recipe] if self.recipe else []})
            if path == "/api/recipes/gemusesuppe/image":
                form = await request.post()
                self.assertEqual(form["extension"], "jpg")
                self.picture = form["image"].file.read()
                self.recipe.update(image="p1", updatedAt="t2")
                return web.json_response({"image": "p1"})
            if path.startswith("/api/recipes/"):
                if request.method == "PATCH":
                    self.recipe.update(await request.json(), updatedAt="t3")
                return web.json_response(self.recipe)
            if path == "/api/households/mealplans":
                if request.method == "POST":
                    self.plan.append({"id": 90 + len(self.plan), **await request.json()})
                    return web.json_response(self.plan[-1], status=201)
                self.assertEqual(request.query["start_date"], self.today.isoformat())
                return web.json_response({"items": self.plan})
            raise web.HTTPNotFound()

        async def cloud(request):
            path, body = request.path, None
            if path == "/bucket":
                self.uploads.append(await request.read())
                return web.Response()
            if request.can_read_body:
                body = await request.json()
            if request.method != "GET":
                self.writes.append((request.method, path, body))
            data = None
            if path.endswith("/devices"):
                data = {"devices": []}
            elif path.endswith("/shoppingList"):
                data = {"shoppingListRecipes": [], "shoppingListCustomItems": []}
            elif "/weeklyPlanner/detail/" in path:
                data = {"weeklyPlanner": self.planner}
            elif path.endswith("/weeklyPlanner"):
                if request.method == "POST":
                    self.planner.append({"id": 700 + len(self.planner), "plannedTime": body["plannedTime"],
                                         "recipe": {"id": body["recipeId"], "name": "Gemüsesuppe"}})
                else:
                    gone = {row["id"] for row in body if row["status"] is False}
                    self.planner = [row for row in self.planner if row["id"] not in gone]
            elif path.endswith("/upload-url"):
                data = {"url": "https://bucket.invalid/put", "mediaId": 30 + len(self.uploads)}
            elif path.rstrip("/").endswith("/user/recipes"):
                if request.method == "POST":
                    self.stored = {**body, "id": 123, "status": "draft", "lastUpdated": "c1"}
                    data = {"recipe": self.stored}
                else:
                    rows = [self.stored] if self.stored.get("status") not in (None, "trash") else []
                    data = {"recipes": rows, "total": len(rows)}
            elif path.endswith("/user/recipes/123"):
                if request.method in ("PUT", "PATCH"):
                    self.stored.update(body, lastUpdated=f"c{len(self.writes)}")
                data = {"recipe": self.stored}
            else:
                raise web.HTTPNotFound()
            return web.json_response({"code": 0, "data": data})

        servers = []
        for handler in (mealie, cloud):
            app = web.Application(client_max_size=2 ** 24)
            app.router.add_route("*", "/{path:.*}", handler)
            servers.append(await self.enterAsyncContext(TestServer(app)))
        self.session = await self.enterAsyncContext(ClientSession())
        self.cloud = str(servers[1].make_url("")).rstrip("/")

        # The upload target must be https for the client; send it to the fixture instead.
        put = self.session.put
        self.enterContext(patch.object(self.session, "put", lambda url, **kw: put(self.cloud + "/bucket", **kw)))
        self.enterContext(patch.object(client_module, "API_BASE", self.cloud))
        self.enterContext(patch.object(client_module, "MIN_INTERVAL_S", 0))
        prefix = "custom_components.monsieur_cuisine"
        self.enterContext(patch(prefix + ".async_get_clientsession", return_value=self.session))
        self.enterContext(patch(prefix + ".McLiveCoordinator.async_start"))
        self.entry = ConfigEntry(domain=DOMAIN, title="DE fixture", source="user", unique_id="test",
                                 state=ConfigEntryState.SETUP_IN_PROGRESS,
                                 data={"region": "DE", "jwt": "fixture", "companion_app_id": "fixture"},
                                 options={}, version=2, minor_version=1,
                                 discovery_keys=MappingProxyType({}), subentries_data=[])
        mealie_entry = SimpleNamespace(runtime_data=SimpleNamespace(client=SimpleNamespace(
            api_host=str(servers[0].make_url("")), token="mealie-token", session=self.session)))
        self.hass.config_entries = Mock()
        self.hass.config_entries.async_entries = lambda domain=None: (
            [self.entry] if domain == DOMAIN else [mealie_entry] if domain == "mealie" else [])
        self.hass.config_entries.async_loaded_entries = lambda domain: [mealie_entry] if domain == "mealie" else []
        self.hass.config_entries.async_forward_entry_setups = AsyncMock()
        self.hass.config_entries.async_unload_platforms = AsyncMock(return_value=True)
        self.hass.data[DOMAIN] = {"view_registered": True}
        await async_setup_entry(self.hass, self.entry)
        self.addAsyncCleanup(async_unload_entry, self.hass, self.entry)
        self.sync = self.hass.data[DOMAIN][self.entry.entry_id][DATA_MEALIE]
        self.sensor = McMealieStatus(self.sync, None)

    async def poll(self, times=1):
        for _ in range(times):
            await self.sync._poll()

    async def test_first_sync_covers_plan_events_and_saved_state(self):
        events = []
        self.hass.bus.async_listen(EVENT_MEALIE_CHANGED, lambda event: events.append(event))
        self.assertEqual(self.sensor.native_value, "off")
        await self.sync.async_set_enabled(True)
        await self.hass.async_block_till_done(wait_background_tasks=True)
        await self.poll(2)  # first read, then quiet: sync
        await self.hass.async_block_till_done()
        self.assertEqual(self.sensor.native_value, "ok", self.sync.problems)
        self.assertEqual(self.stored["status"], "private-publish")
        self.assertEqual([Image.open(io.BytesIO(data)).size for data in self.uploads], [(1560, 945), (780, 473)])
        self.assertEqual(self.picture, self.uploads[0], "Mealie shows the same drawn cover")
        self.assertTrue(self.stored["thumbnail"]["landscapeIsAiGenerated"])
        self.assertEqual([row["plannedTime"] for row in self.planner], [f"{self.today} 00:00:00"])
        attributes = self.sensor.extra_state_attributes
        self.assertEqual((attributes["recipes"], attributes["planned_dishes"], attributes["recipe_ids"]),
                         (1, 1, {"gemusesuppe": 123}))
        self.assertTrue(events)

        # Nothing changed: the following runs write nothing, also after a restart.
        self.writes.clear()
        for _ in range(2):
            await self.sync.async_run()
        await self.sync.async_load()
        await self.sync.async_run()
        self.assertEqual(self.writes, [])

        # An edit in Mealie is picked up by polling and sent once.
        self.recipe.update(name="Möhrensuppe", updatedAt="t9")
        await self.poll(2)
        self.assertEqual([(method, path) for method, path, _ in self.writes], [("PUT", "/api/v3/auth/user/recipes/123")])
        self.assertEqual(self.stored["title"], "Möhrensuppe")

        # A dish planned in the app arrives in Mealie.
        self.planner.append({"id": 900, "plannedTime": f"{self.today + timedelta(days=2)} 00:00:00",
                             "recipe": {"id": 123, "name": "Möhrensuppe"}})
        await self.sync.async_run()
        self.assertEqual((self.plan[-1]["date"], self.plan[-1]["recipeId"]),
                         ((self.today + timedelta(days=2)).isoformat(), "0b1c"))
        self.assertIn("in den Mealie-Plan übernommen", self.sync.changes[0]["text"])

    async def test_service_preview_and_unreachable_mealie(self):
        result = await self.hass.services.async_call(DOMAIN, "sync_mealie", {"dry_run": True}, blocking=True,
                                                     return_response=True)
        self.assertEqual(result["actions"], ["create in account: Gemüsesuppe"])
        self.assertEqual((self.writes, self.sync.state["links"]), ([], {}))
        self.mealie_down = True
        with self.assertRaises(HomeAssistantError):
            await self.hass.services.async_call(DOMAIN, "sync_mealie", {}, blocking=True, return_response=True)
        self.sync.enabled = True
        self.assertEqual(self.sensor.native_value, "ok", "a short outage is not reported")
        for _ in range(3):
            self.sync._last_full = -1e9
            await self.poll()
        self.assertEqual(self.sensor.native_value, "problem")
        self.assertIn("kein Abgleich möglich", self.sync.problems[0])
        self.mealie_down = False
        await self.poll(2)
        self.assertEqual((self.sensor.native_value, self.sync.problems), ("ok", []))

    async def test_switched_off_sync_does_nothing(self):
        self.sync._tick()
        await self.hass.async_block_till_done(wait_background_tasks=True)
        self.assertEqual((self.writes, self.sync._signature), ([], None))


if __name__ == "__main__":
    main()
