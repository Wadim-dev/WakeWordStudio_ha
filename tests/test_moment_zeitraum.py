"""1.0.54: the same moment on several devices, time range and version filters, bulk answer for a time range,
devices renamed in ESPHome."""

from __future__ import annotations

import os

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest

from custom_components.sprachmodell.const import DOMAIN

from .conftest import wav


@pytest.fixture
async def api(hass: HomeAssistant, eintrag):
    assert await async_setup_component(hass, "http", {})
    eintrag.add_to_hass(hass)
    assert await hass.config_entries.async_setup(eintrag.entry_id)
    await hass.async_block_till_done()
    yield eintrag.runtime_data
    await hass.config_entries.async_unload(eintrag.entry_id)


@pytest.fixture
async def gast(hass: HomeAssistant, hass_client, hass_read_only_access_token):
    return await hass_client(hass_read_only_access_token)


def _neu(sp, aid: str, echo: str, zeit: str, score: float, art: str = "nearmiss", ton: int = 500, **mehr) -> dict:
    a = sp.aufnahme_neu({"id": aid, "quelle": "echo", "echo": echo, "knoten": echo.lower(), "art": art,
                         "zeit": zeit, "score": score}, wav(ton=ton))
    a.update(mehr)
    return a


async def test_gleicher_moment(api, gast) -> None:
    """One spoken word kept by three devices: each recording names the others, loudest first."""
    w = await api.wort_neu({"wort": "Hey Lumi"})
    sp = w.speicher
    _neu(sp, "k1", "Kitchen", "2026-12-01T20:00:00+00:00", 0.97, "wake", 500)
    _neu(sp, "w1", "Living", "2026-12-01T20:00:02+00:00", 0.93, ton=510)
    _neu(sp, "b1", "Office", "2026-12-01T20:00:03.500+00:00", 0.88, ton=520)
    _neu(sp, "k2", "Kitchen", "2026-12-01T20:00:03+00:00", 0.60, ton=530)   # same device again: not "also heard"
    _neu(sp, "w2", "Living", "2026-12-01T20:00:09+00:00", 0.70, ton=540)    # too late for k1, close to nothing else
    sp.aufnahme_neu({"id": "h1", "quelle": "hochgeladen", "art": "aufnahme", "zeit": "2026-12-01T20:00:01+00:00"}, wav(ton=550))
    d = await (await gast.get("/api/sprachmodell/liste?wort=hey_lumi&filter=alle")).json()
    e = {x["id"]: x for x in d["eintraege"]}
    assert [(x["id"], x["echo"], x["score"]) for x in e["k1"]["auch"]] == [("w1", "Living", 0.93), ("b1", "Office", 0.88)]
    assert [x["id"] for x in e["w1"]["auch"]] == ["k1", "b1", "k2"]
    assert "auch" not in e["w2"] and "auch" not in e["h1"]
    assert "auch" not in sp.daten["aufnahmen"]["k1"]                       # the stored recording is not changed
    # the others carry their answers, so a different answer in the same moment can be shown
    await gast.post("/api/sprachmodell/urteil", json={"wort": "hey_lumi", "ids": ["w1", "b1"], "urteil": "kein_wort"})
    await gast.post("/api/sprachmodell/urteil", json={"wort": "hey_lumi", "ids": ["k1"], "urteil": "wort"})
    d = await (await gast.get("/api/sprachmodell/liste?wort=hey_lumi&filter=bewertet")).json()
    k1 = next(x for x in d["eintraege"] if x["id"] == "k1")
    assert {x["id"]: x["urteil"] for x in k1["auch"]} == {"w1": "kein_wort", "b1": "kein_wort"}
    # only this moment: the recording and what the other devices kept
    d = await (await gast.get("/api/sprachmodell/liste?wort=hey_lumi&filter=offen&moment=k1")).json()
    assert {x["id"] for x in d["eintraege"]} == {"k1", "w1", "b1"} and d["gesamt"] == 3
    d = await (await gast.get("/api/sprachmodell/liste?wort=hey_lumi&moment=gibtsnicht")).json()
    assert d["gesamt"] == 0


async def test_zeitraum_und_version(api, gast) -> None:
    w = await api.wort_neu({"wort": "Hey Lumi"})
    sp = w.speicher
    _neu(sp, "a", "Kitchen", "2026-11-30T19:00:00+00:00", 0.60, ton=500)
    _neu(sp, "b", "Kitchen", "2026-12-01T19:30:00+00:00", 0.70, ton=510)
    _neu(sp, "c", "Living", "2026-12-01T21:00:00+00:00", 0.99, "wake", 520)
    _neu(sp, "d", "Kitchen", "2026-12-02T08:00:00+00:00", 0.80, ton=530)
    sp.daten["einspielungen"] = [{"nr": 3, "zeit": "2026-11-29T00:00:00+00:00"}, {"nr": 4, "zeit": "2026-12-01T20:00:00+00:00"}]
    sp.daten["laeufe"].append({"start": "2026-12-01T18:00:00+00:00", "ende": "2026-12-01T19:45:00+00:00", "ergebnis": "gleich"})
    url = "/api/sprachmodell/liste?wort=hey_lumi&filter=alle"

    async def ids(q: str) -> list[str]:
        return sorted(x["id"] for x in (await (await gast.get(url + q)).json())["eintraege"])

    assert await ids("") == ["a", "b", "c", "d"]
    assert await ids("&ab=2026-12-01T00:00:00%2B01:00&bis_zeit=2026-12-02T00:00:00%2B01:00") == ["b", "c"]
    assert await ids("&ab=2026-12-01T20:00:00Z") == ["c", "d"]
    assert await ids("&bis_zeit=2026-12-01T19:30:00Z") == ["a"]            # the end is not included
    assert await ids("&lauf=1") == ["c", "d"]                              # since the last training run ended
    assert await ids("&version=3") == ["a", "b"] and await ids("&version=4") == ["c", "d"]
    assert await ids("&version=4&echo=Kitchen") == ["d"]
    d = await (await gast.get(url + "&echo=Kitchen")).json()
    assert d["versionen"] == {"3": 2, "4": 1}                              # counts after the other filters
    for schlecht in ("&ab=gestern", "&bis_zeit=<b>", "&version=x"):
        assert (await gast.get(url + schlecht)).status == 400
    # the table on the quality page takes the same filters
    for a in sp.daten["aufnahmen"].values():
        a["urteil"] = "kein_wort"
    alle = await (await gast.get("/api/sprachmodell/tabelle?wort=hey_lumi")).json()
    assert sum(alle["zeilen"][""]["kein_wort"]) == 4 and alle == sp.tabelle()
    v4 = await (await gast.get("/api/sprachmodell/tabelle?wort=hey_lumi&version=4")).json()
    assert sum(v4["zeilen"][""]["kein_wort"]) == 2 and sum(v4["zeilen"]["Living"]["kein_wort"]) == 1
    tag = await (await gast.get("/api/sprachmodell/tabelle?wort=hey_lumi&ab=2026-12-02T00:00:00Z")).json()
    assert sum(tag["zeilen"][""]["kein_wort"]) == 1
    # which version was on the devices: the log, and before the log the last rollout of each version
    assert sp.version_zur_zeit("2026-11-28T00:00:00+00:00") is None and sp.version_zur_zeit("2026-12-01T20:00:00+00:00") == 4
    del sp.daten["einspielungen"]
    sp.daten["versionen"] = [{"nr": 1, "eingespielt": "2026-11-30T00:00:00+00:00"}, {"nr": 2, "eingespielt": None},
                             {"nr": 3, "eingespielt": "2026-12-02T00:00:00+00:00"}]
    assert [e["nr"] for e in sp.einspielungen()] == [1, 3] and sp.version_zur_zeit("2026-12-01T00:00:00+00:00") == 1
    sp._einspielung_merken(2)
    assert [e["nr"] for e in sp.daten["einspielungen"]] == [1, 3, 2]


async def test_sammel_antwort_zeitraum(api, gast) -> None:
    """"We only watched TV between 8 and 10": everything unanswered in that range becomes "not said", except what
    is worth a listen."""
    w = await api.wort_neu({"wort": "Hey Lumi"})
    sp = w.speicher
    _neu(sp, "vor", "Kitchen", "2026-12-01T19:59:00+00:00", 0.60, ton=500)
    _neu(sp, "n1", "Kitchen", "2026-12-01T20:10:00+00:00", 0.60, ton=510)                    # not listened yet
    _neu(sp, "n2", "Living", "2026-12-01T20:20:00+00:00", 0.70, ton=520, gehoert="guten abend")
    _neu(sp, "wort", "Kitchen", "2026-12-01T20:30:00+00:00", 0.80, ton=530, gehoert="hey lumi licht an")
    _neu(sp, "aehnlich", "Kitchen", "2026-12-01T20:40:00+00:00", 0.80, ton=540, gehoert="hey lumy")
    _neu(sp, "wach", "Kitchen", "2026-12-01T20:50:00+00:00", 0.99, "wake", 550, gehoert="und jetzt das wetter")
    _neu(sp, "wach_neu", "Kitchen", "2026-12-01T21:00:00+00:00", 0.99, "wake", 560)          # not listened yet
    _neu(sp, "fertig", "Kitchen", "2026-12-01T21:10:00+00:00", 0.70, ton=570, urteil="wort")
    _neu(sp, "nach", "Kitchen", "2026-12-01T22:00:00+00:00", 0.60, ton=580)
    url = "/api/sprachmodell/aktion"
    bereich = {"wort": "hey_lumi", "filter": "alle", "ab": "2026-12-01T20:00:00Z", "bis_zeit": "2026-12-01T22:00:00Z"}
    r = await (await gast.post(url, json={**bereich, "aktion": "zeitraum_vorschau", "urteil": "kein_wort"})).json()
    assert (r["n"], r["bleiben"], r["vorher"]) == (3, 3, {})
    assert all(not a.get("urteil") for k, a in sp.daten["aufnahmen"].items() if k != "fertig")   # a preview changes nothing
    # "unusable" never takes a wake
    r = await (await gast.post(url, json={**bereich, "aktion": "zeitraum_vorschau", "urteil": "verworfen"})).json()
    assert (r["n"], r["bleiben"]) == (2, 4)
    # per device
    r = await (await gast.post(url, json={**bereich, "aktion": "zeitraum_vorschau", "urteil": "kein_wort", "echo": "Living"})).json()
    assert (r["n"], r["bleiben"]) == (1, 0)
    # without a time range, or with another answer: refused
    for schlecht in ({"wort": "hey_lumi", "aktion": "zeitraum_urteil", "urteil": "kein_wort"},
                     {**bereich, "aktion": "zeitraum_urteil", "urteil": "wort"},
                     {**bereich, "aktion": "zeitraum_urteil", "urteil": "kein_wort", "ab": "x"}):
        assert (await gast.post(url, json=schlecht)).status == 400
    r = await (await gast.post(url, json={**bereich, "aktion": "zeitraum_urteil", "urteil": "kein_wort"})).json()
    assert r["n"] == 3 and set(r["vorher"]) == {"n1", "n2", "wach"}
    A = sp.daten["aufnahmen"]
    assert {k for k, a in A.items() if a.get("urteil") == "kein_wort"} == {"n1", "n2", "wach"}
    assert A["fertig"]["urteil"] == "wort" and not A["vor"].get("urteil") and not A["nach"].get("urteil")
    # one undo takes all of it back
    r = await (await gast.post("/api/sprachmodell/urteil", json={"wort": "hey_lumi", "zurueck": r["vorher"]})).json()
    assert r["geaendert"] == 3 and not any(A[k].get("urteil") for k in ("n1", "n2", "wach"))


async def test_umbenanntes_geraet(hass: HomeAssistant, geladen, geraet) -> None:
    """A device renamed in ESPHome keeps its config entry: word, room sound and recordings follow, no repair."""
    z = geladen.runtime_data
    g, andere = geraet("show8", "Show 8"), geraet("flur", "Hall")
    wort = await z.wort_neu({"wort": "Hey Lumi", "geraete": {"show8": "1", "flur": "2"}})
    g.clip("c1", zeit="2026-12-01T20:00:00+00:00")
    assert await z.sammler.holen() == 1
    await hass.async_add_executor_job(z.raeume.hinzufuegen, "show8", wav(ton=300), 0.4, "sofa")
    assert await z.geraete_umzug() == []                                   # first look: the studio remembers both
    assert z.daten["geraete_ids"] == {"show8": g.eintrag.entry_id, "flur": andere.eintrag.entry_id}

    def umbenennen(geraet_, neu: str) -> None:
        hass.config_entries.async_update_entry(geraet_.eintrag, data={**geraet_.eintrag.data, "device_name": neu})
        alt = geraet_.knoten
        for dienst in ("_wake_clips", "_wake_clip_audio"):
            hass.services.async_remove("esphome", alt + dienst)
        geraet_.knoten = neu.replace("-", "_")
        from homeassistant.core import SupportsResponse
        hass.services.async_register("esphome", geraet_.knoten + "_wake_clips", geraet_._liste, supports_response=SupportsResponse.ONLY)
        hass.services.async_register("esphome", geraet_.knoten + "_wake_clip_audio", geraet_._audio, supports_response=SupportsResponse.ONLY)

    umbenennen(g, "ha-kitchen-show-8")
    assert await z.geraete_umzug() == [("show8", "ha_kitchen_show_8")]
    assert wort.geraete == {"ha_kitchen_show_8": "1", "flur": "2"}
    assert next(iter(wort.speicher.daten["aufnahmen"].values()))["knoten"] == "ha_kitchen_show_8"
    assert z.raeume.zustand("ha_kitchen_show_8") and z.raeume.zustand("show8") is None
    assert await hass.async_add_executor_job(os.path.isdir, os.path.join(z.raeume.ordner, "ha_kitchen_show_8"))
    assert z.daten["geraete_ids"] == {"ha_kitchen_show_8": g.eintrag.entry_id, "flur": andere.eintrag.entry_id}
    # the clip the device still holds is not stored a second time under the new name, new ones arrive
    g.clip("c2", zeit="2026-12-02T20:00:00+00:00")
    assert await z.sammler.holen() == 1 and len(wort.speicher.daten["aufnahmen"]) == 2
    assert "ha_kitchen_show_8" not in z.sammler.fehler
    assert await z.geraete_umzug() == []
    # a device that is really gone stays missing and is reported after its grace time
    hass.config_entries.async_update_entry(andere.eintrag, data={"host": "flur", "device_name": ""})
    for dienst in ("_wake_clips", "_wake_clip_audio"):
        hass.services.async_remove("esphome", "flur" + dienst)
    assert await z.geraete_umzug() == [] and wort.geraete == {"ha_kitchen_show_8": "1", "flur": "2"}
    from datetime import UTC, datetime, timedelta
    z._fehlt_seit[(wort.id, "flur")] = datetime.now(UTC) - timedelta(days=2)
    z.reparaturen_pruefen()
    reg = ir.async_get(hass)
    assert reg.async_get_issue(DOMAIN, f"device_missing_{wort.id}_flur")
    assert reg.async_get_issue(DOMAIN, f"device_missing_{wort.id}_ha_kitchen_show_8") is None
    assert reg.async_get_issue(DOMAIN, f"device_missing_{wort.id}_show8") is None


async def test_umbenannt_vor_dem_update(hass: HomeAssistant, geladen, geraet) -> None:
    """Renamed before the studio remembered config entries: the one unused device with the word selected on the
    same slot is taken; with two such devices nothing is guessed."""
    z = geladen.runtime_data
    neu = geraet("ha_kitchen_show_8", "Show 8")
    geraet("flur", "Hall")
    wort = await z.wort_neu({"wort": "Hey Lumi", "geraete": {"show8": "1"}})
    wort.speicher.aufnahme_neu({"id": "show8-1", "quelle": "echo", "echo": "Show 8", "art": "wake"}, wav())
    hass.states.async_set("select.ha_kitchen_show_8_wake_word", wort.anzeige, {"options": ["Okay Nabu", wort.anzeige]})
    assert await z.geraete_umzug() == [("show8", "ha_kitchen_show_8")]
    assert wort.geraete == {"ha_kitchen_show_8": "1"}
    assert wort.speicher.daten["aufnahmen"]["show8-1"]["knoten"] == "ha_kitchen_show_8"   # found by its id
    assert z.daten["geraete_ids"]["ha_kitchen_show_8"] == neu.eintrag.entry_id
    # second word on a missing device, two devices have it selected: no guess
    w2 = await z.wort_neu({"wort": "Okay Atlas", "geraete": {"weg": "2"}})
    z.daten["geraete_ids"] = {}
    for k in ("flur", "ha_kitchen_show_8"):
        hass.states.async_set(f"select.{k}_wake_word_2", w2.anzeige, {"options": [w2.anzeige]})
    assert await z.geraete_umzug() == [] and w2.geraete == {"weg": "2"}
