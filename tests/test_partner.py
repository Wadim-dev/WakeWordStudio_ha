"""Linked studios: a studio in another home forwards its recordings and takes new versions from the main studio."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest

from custom_components.sprachmodell import pruefung
from custom_components.sprachmodell.const import DOMAIN
from custom_components.sprachmodell.partner import basis, datei_sha
from custom_components.sprachmodell.speicher import _Momente

from .conftest import wav

MODELLE = os.path.join(os.path.dirname(__file__), "modelle")
ZIEL = "https://haupt.example/api/wake_word_studio"


def _tflite(name: str = "laeuft.tflite") -> bytes:
    with open(os.path.join(MODELLE, name), "rb") as datei:
        return datei.read()


@pytest.fixture
async def api(hass: HomeAssistant, eintrag):
    assert await async_setup_component(hass, "http", {})
    eintrag.add_to_hass(hass)
    assert await hass.config_entries.async_setup(eintrag.entry_id)
    await hass.async_block_till_done()
    z = eintrag.runtime_data
    w = await z.wort_neu({"wort": "Hey Lumi"})
    w.speicher.aufnahme_neu({"id": "a1", "quelle": "echo", "echo": "Kitchen", "knoten": "kueche", "art": "wake",
                             "zeit": "2026-12-20T10:00:00+00:00", "score": 0.97, "slot": "1"}, wav(ton=1001))
    w.speicher.aufnahme_neu({"id": "a2", "quelle": "echo", "echo": "Kitchen", "knoten": "kueche", "art": "mistake",
                             "zeit": "2026-12-20T11:00:00+00:00"}, wav(ton=1002))
    w.speicher.aufnahme_neu({"id": "b1", "quelle": "browser", "urteil": "wort"}, wav(ton=1003))
    yield z
    await hass.config_entries.async_unload(eintrag.entry_id)


@pytest.fixture
async def admin(hass, hass_client, api):
    return await hass_client()


async def _verbinden(admin, **extra) -> None:
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {
        "adresse": "https://haupt.example", "schluessel": "geheim-schluessel-123", "heim": "Eltern", **extra}})
    assert r.status == 200


def test_basis_und_pruefung() -> None:
    assert basis("") == ""
    assert basis("https://x.ui.nabu.casa/") == "https://x.ui.nabu.casa/api/wake_word_studio"
    assert basis("https://x/api/wake_word_studio") == "https://x/api/wake_word_studio"
    assert basis("https://x/api/wake_word_studio/api/clips") == "https://x/api/wake_word_studio"
    assert basis("http://x:8123/api/sprachmodell/api/model") == "http://x:8123/api/sprachmodell"
    assert pruefung.partner({"adresse": "", "heim": ""}) == {"adresse": "", "heim": ""}
    assert pruefung.partner({"adresse": "https://a.b/c", "heim": "Eltern", "schluessel": "abcdefgh12",
                             "loeschen": False, "neustart": True})["loeschen"] is False
    for falsch in ({"adresse": "ftp://a"}, {"adresse": "https://a b"}, {"adresse": "https://a", "heim": ""},
                   {"schluessel": "kurz"}, {"schluessel": "mit leer zeichen"}, {"loeschen": "ja"},
                   {"heim": "x" * 41}, "kein dict"):
        with pytest.raises(ValueError):
            pruefung.partner(falsch)  # type: ignore[arg-type]
    assert datei_sha("/gibt/es/nicht") is None


async def test_einstellen_und_daten(hass: HomeAssistant, admin, hass_client, hass_read_only_access_token, api) -> None:
    d = await (await admin.get("/api/sprachmodell/daten")).json()
    assert d["partner"]["aktiv"] is False and d["partner"]["heime"] == []
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {"adresse": "ftp://x"}})
    assert r.status == 400
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin)
        await hass.async_block_till_done()
    d = await (await admin.get("/api/sprachmodell/daten")).json()
    p = d["partner"]
    assert p["aktiv"] and p["heim"] == "Eltern" and p["adresse"] == "https://haupt.example"
    assert p["schluessel_gesetzt"] and "geheim-schluessel-123" not in json.dumps(d) and p["offen"] == 2
    # an empty key keeps the stored one
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {
            "adresse": "https://haupt.example", "schluessel": "", "heim": "Eltern", "loeschen": False}})
        await hass.async_block_till_done()
    assert api.partner.cfg["schluessel"] == "geheim-schluessel-123" and api.partner.cfg["loeschen"] is False
    # only administrators
    gast = await hass_client(hass_read_only_access_token)
    r = await gast.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {"adresse": ""}})
    assert r.status == 403
    d = await (await gast.get("/api/sprachmodell/daten")).json()
    assert d["partner"]["adresse"] == "" and d["partner"]["extern"] is None
    # no address: the link is off and forgets the key
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {"adresse": "", "heim": ""}})
    assert r.status == 200 and not api.partner.aktiv and api.partner.cfg["schluessel"] == ""


async def test_weiterleiten(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    w = api.woerter["hey_lumi"]
    assert await api.partner.senden() == 0  # not linked
    with patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        aioclient_mock.post(ZIEL + "/api/clips", json={"ok": True, "stored": "neu"})
        await _verbinden(admin)
        await hass.async_block_till_done()
    # only device recordings go, then they are deleted here and never fetched from the device again
    assert set(w.speicher.daten["aufnahmen"]) == {"b1"}
    assert w.speicher.bekannt("a1") and api.partner.stand["gesendet"] == 2 and api.partner.fehler is None
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == "Bearer geheim-schluessel-123"


async def test_weiterleiten_behalten_und_fehler(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    w = api.woerter["hey_lumi"]
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin, loeschen=False)
        await hass.async_block_till_done()
    for antwort, fehler in (({"status": 403}, "falscher_schluessel"), ({"status": 404}, "ziel_zu_alt"),
                            ({"status": 500, "text": "kaputt"}, "http_500"),
                            ({"json": {"ok": True, "stored": "kein_wort"}}, "kein_wort_im_ziel"),
                            ({"exc": aiohttp.ClientError()}, "nicht_erreichbar")):
        aioclient_mock.clear_requests()
        aioclient_mock.post(ZIEL + "/api/clips", **antwort)
        assert await api.partner.senden() == 0
        assert api.partner.fehler == fehler and api.partner.offen() == 2
    # a file the main studio can never take, and one that is gone, count as done
    aioclient_mock.clear_requests()
    aioclient_mock.post(ZIEL + "/api/clips", status=400, json={"ok": False, "error": "wav_format"})
    os.remove(w.speicher.pfad("aufnahmen", "a2.wav"))
    assert await api.partner.senden() == 0
    assert w.speicher.daten["aufnahmen"]["a1"]["weiter"] and api.partner.offen() == 0
    # the panel's "send now" reports what is left
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner_jetzt"})
    assert (await r.json())["offen"] == 0


async def test_verbindung_testen(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner_testen"})
    assert (await r.json()) == {"ok": False, "fehler": "partner_unvollstaendig"}
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin)
        await hass.async_block_till_done()
    aioclient_mock.get(ZIEL + "/api/clips/ping", json={"ok": True})
    aioclient_mock.get(ZIEL + "/api/words", status=404)  # a main studio before 1.0.57
    aioclient_mock.get(ZIEL + "/api/model", status=404, json={"ok": False, "error": "kein_modell"})
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner_testen"})
    assert (await r.json()) == {"ok": True, "woerter": [{"wort": "Hey Lumi", "nr": None, "fehler": "kein_modell"}]}
    aioclient_mock.clear_requests()
    aioclient_mock.get(ZIEL + "/api/clips/ping", status=403)
    assert (await api.partner.testen())["fehler"] == "falscher_schluessel"
    aioclient_mock.clear_requests()
    aioclient_mock.get(ZIEL + "/api/clips/ping", exc=TimeoutError())
    assert (await api.partner.testen())["fehler"] == "nicht_erreichbar"


async def test_neue_version_vom_hauptstudio(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    w = api.woerter["hey_lumi"]
    assert await api.partner.modelle_holen() == []  # not linked
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin)
        await hass.async_block_till_done()
    tflite = _tflite()
    sha = hashlib.sha256(tflite).hexdigest()
    aioclient_mock.get(ZIEL + "/api/words", status=404)  # a main studio before 1.0.57
    aioclient_mock.get(ZIEL + "/api/model", json={"ok": True, "wort": "Hey Lumi", "nr": 51, "sha256": sha, "cutoff": 0.93})
    aioclient_mock.get(ZIEL + "/api/model/file", content=tflite)
    assert await api.partner.modelle_holen() == ["Hey Lumi"]
    v = w.speicher.version(w.speicher.daten["aktiv"])
    assert v["sha256"] == sha and v["bericht"]["partner_nr"] == 51 and v["bericht"]["cutoff"] == 0.93
    assert "hey_lumi" in api.daten["nach_neustart"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, "restart_to_roll_out") is not None
    assert os.path.isfile(hass.config.path("custom_wake_words", "hey_lumi.tflite"))
    zustand = api.partner.zustand(True)
    assert zustand["modelle"][0]["nr"] == 51 and zustand["modell_geprueft"]
    assert zustand["modelle"][0]["haupt"] == 51 and zustand["modelle"][0]["wartet"] is True
    # the same version again: nothing new
    n = len(w.speicher.daten["versionen"])
    assert await api.partner.modelle_holen() == []
    assert len(w.speicher.daten["versionen"]) == n
    # at night this studio does not train, it restarts to read the new version
    neustarts: list[ServiceCall] = []
    hass.services.async_register("homeassistant", "restart", lambda c: neustarts.append(c))
    w.speicher.daten["training"]["phase"] = "bereit"
    await api._nachts()
    await hass.async_block_till_done()
    assert len(neustarts) == 1 and w.speicher.daten["auftrag"] is None
    api.partner.z.daten["partner"]["neustart"] = False
    await api._nachts()
    await hass.async_block_till_done()
    assert len(neustarts) == 1


async def test_neue_version_fehler(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin)
        await hass.async_block_till_done()
    tflite = _tflite()
    sha = hashlib.sha256(tflite).hexdigest()
    faelle = (
        ({"status": 404, "json": {"ok": False, "error": "kein_modell"}}, None, None),
        ({"status": 404, "json": {"ok": False, "error": "kein_wort_im_ziel"}}, None, "kein_wort_im_ziel"),
        ({"status": 403}, None, "falscher_schluessel"),
        ({"exc": aiohttp.ClientError()}, None, "nicht_erreichbar"),
        ({"json": {"sha256": sha, "nr": 2}}, {"status": 500}, "http_500"),
        ({"json": {"sha256": "falsch", "nr": 2}}, {"content": tflite}, "modell_kaputt"),
        ({"json": {"sha256": hashlib.sha256(b"x" * 100).hexdigest(), "nr": 2}}, {"content": b"x" * 100}, "modell_kaputt"),
        ({"json": {"sha256": hashlib.sha256(_tflite("mul.tflite")).hexdigest(), "nr": 2}},
         {"content": _tflite("mul.tflite")}, "modell_laeuft_nicht"),
    )
    for info, datei, fehler in faelle:
        aioclient_mock.clear_requests()
        aioclient_mock.get(ZIEL + "/api/words", status=404)
        aioclient_mock.get(ZIEL + "/api/model", **info)
        if datei:
            aioclient_mock.get(ZIEL + "/api/model/file", **datei)
        assert await api.partner.modelle_holen() == []
        assert api.partner.modell_fehler == fehler, info
    assert api.woerter["hey_lumi"].speicher.daten["versionen"] == []


async def test_empfang_von_anderem_zuhause(hass: HomeAssistant, hass_client_no_auth, admin, api) -> None:
    client = await hass_client_no_auth()
    kopf = {"Authorization": "Bearer " + api.schluessel}
    w = api.woerter["hey_lumi"]

    def form(meta: dict, audio: bytes) -> aiohttp.FormData:
        f = aiohttp.FormData()
        f.add_field("audio", audio, filename="clip.wav")
        f.add_field("meta", json.dumps(meta))
        return f

    meta = {"name": "a1", "device": "kueche", "device_name": "Echo Show", "kind": "wake", "home": "Eltern",
            "at": "2026-12-20T10:00:01+00:00", "model": "alisa", "word": "Hey Lumi", "slot": "1", "score": 0.96}
    r = await client.post("/api/wake_word_studio/api/clips", headers=kopf, data=form(meta, wav(ton=2001)))
    assert (await r.json()) == {"ok": True, "stored": "neu"}
    a = next(x for x in w.speicher.daten["aufnahmen"].values() if x.get("heim"))
    assert a["echo"] == "Eltern · Echo Show" and a["heim"] == "Eltern" and a["knoten"] == "heim_eltern_kueche"
    assert api.daten["heime"]["Eltern"]["anzahl"] == 1
    # a word the main studio does not have
    r = await client.post("/api/wake_word_studio/api/clips", headers=kopf,
                          data=form({**meta, "name": "x", "model": "nix", "word": "nix"}, wav(ton=2002)))
    assert (await r.json())["stored"] == "kein_wort"
    # the same moment in two homes is not "also heard by"
    w.speicher.aufnahme_neu({"id": "hier", "quelle": "echo", "echo": "Kitchen", "knoten": "kueche",
                             "zeit": "2026-12-20T10:00:00+00:00"}, wav(ton=2003))
    momente = _Momente(list(w.speicher.daten["aufnahmen"].values()))
    assert momente.andere(w.speicher.daten["aufnahmen"]["hier"]) == []
    # the home shows up in the settings
    d = await (await admin.get("/api/sprachmodell/daten")).json()
    assert d["partner"]["heime"][0]["name"] == "Eltern" and d["partner"]["heime"][0]["anzahl"] == 1

    # versions for the linked studio
    frage = "?word=alisa&alt=Hey%20Lumi&home=Eltern"
    r = await client.get("/api/wake_word_studio/api/model" + frage)
    assert r.status == 403
    r = await client.get("/api/wake_word_studio/api/model?word=nix", headers=kopf)
    assert r.status == 404 and (await r.json())["error"] == "kein_wort_im_ziel"
    r = await client.get("/api/wake_word_studio/api/model" + frage, headers=kopf)
    assert r.status == 404 and (await r.json())["error"] == "kein_modell"
    tflite = _tflite()
    v = w.speicher.version_neu(tflite, {"cutoff": 0.91})
    w.speicher.einspielen_dateien(v["nr"], hass.config.path("custom_wake_words"), "hey_lumi", "Hey Lumi", 0.91, "en")
    r = await client.get("/api/wake_word_studio/api/model" + frage, headers=kopf)
    d = await r.json()
    assert d == {"ok": True, "wort": "Hey Lumi", "nr": v["nr"], "sha256": hashlib.sha256(tflite).hexdigest(), "cutoff": 0.91}
    r = await client.get("/api/wake_word_studio/api/model/file" + frage, headers=kopf)
    assert r.status == 200 and await r.read() == tflite
    assert api.daten["heime"]["Eltern"]["modell"]


async def test_viele_heime(hass: HomeAssistant, api) -> None:
    for n in range(25):
        api.heim_gesehen(f"Heim {n:02d}")
    assert len(api.daten["heime"]) == 20 and "Heim 24" in api.daten["heime"]


async def test_ganzer_weg(hass: HomeAssistant, hass_client_no_auth, admin, api) -> None:
    """The format the linked studio sends is exactly what the receiver takes (here both are the same studio)."""
    client = await hass_client_no_auth()
    w = api.woerter["hey_lumi"]
    # a studio is never linked to itself: its recordings would come back as duplicates and be deleted
    r = await admin.post("/api/sprachmodell/aktion", json={"aktion": "partner", "partner": {
        "adresse": str(client.make_url("")), "schluessel": api.schluessel, "heim": "Eltern"}})
    assert r.status == 400 and (await r.json())["message"] == "partner_selbst" and not api.partner.aktiv
    api.daten["partner"] = {"adresse": str(client.make_url("")), "schluessel": api.schluessel, "heim": "Eltern"}
    # answered here before the link: the answer goes along. "Unusable" is not sent at all
    w.speicher.urteilen(["a1"], "wort", "Oma")
    w.speicher.aufnahme_neu({"id": "a3", "quelle": "echo", "knoten": "kueche", "urteil": "verworfen"}, wav(ton=1004))
    v = w.speicher.version_neu(_tflite(), {"partner_nr": 51})
    w.speicher.daten["einspielungen"] = [{"nr": v["nr"], "zeit": "2026-12-20T09:00:00+00:00"}]
    # the receiving side files into a second word, so the same audio is not a duplicate of the sender's own copy
    ziel = await api.wort_neu({"wort": "Ziel"})
    with patch.object(type(api), "wort_nach_namen", lambda _self, *namen: ziel if "hey_lumi" in namen else None):
        assert await api.partner.senden() == 2
    a, b = sorted(ziel.speicher.daten["aufnahmen"].values(), key=lambda x: x["zeit"])
    assert a["echo"] == "Eltern · Kitchen" and a["art"] == "wake" and a["score"] == 0.97 and a["slot"] == "1"
    assert a["urteil"] == "wort" and a["person"] == "Oma" and a["version"] == 51 and b["urteil"] is None
    assert set(w.speicher.daten["aufnahmen"]) == {"a3", "b1"}
    assert api.partner.offen() == 0  # what came from another home is never sent on again
    assert ziel.speicher.liste("alle", None, None, 0, version=51)["gesamt"] == 0  # no rollout known here yet
    ziel.speicher.daten["einspielungen"] = [{"nr": 7, "zeit": "2026-12-01T00:00:00+00:00"}]
    assert ziel.speicher.liste("alle", None, None, 0, version=51)["gesamt"] == 2
    assert ziel.speicher.liste("alle", None, None, 0, version=7)["gesamt"] == 0
    # per home: counts and filter; the threshold here ignores the other home
    st = ziel.speicher.statistik()
    assert st["heime"] == {"Eltern": {"aufnahmen": 2, "bewertet": 1, "wort": 1, "kein_wort": 0, "offen": 1}}
    assert st["schwelle_basis"] == {"wort": 0, "kein_wort": 0}
    assert ziel.speicher.liste("alle", None, None, 0, heim="Eltern")["gesamt"] == 2
    assert ziel.speicher.liste("alle", None, None, 0, heim="_hier")["gesamt"] == 0


async def test_lange_namen_und_mehrere_woerter(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    """Long names never make two recordings one, and one unknown word does not hold up the others."""
    basis_meta = {"device": "k" * 80, "home": "H" * 40, "word": "Hey Lumi"}
    for n in range(3):
        assert await api.sammler.annehmen({**basis_meta, "name": f"wake_{'x' * 40}_{n}"}, wav(ton=3000 + n)) == "neu"
    await api.wort_neu({"wort": "Zweites"})
    api.woerter["zweites"].speicher.aufnahme_neu({"id": "z1", "quelle": "echo", "knoten": "bad"}, wav(ton=3100))
    api.daten["partner"] = {"adresse": "https://haupt.example", "schluessel": "geheim-schluessel-123", "heim": "Eltern"}
    aufrufe: list[str] = []

    async def eine(wort, a):
        aufrufe.append(a["id"])
        return "kein_wort_im_ziel" if wort.id == "hey_lumi" else None

    with patch.object(api.partner, "_eine", eine):
        assert await api.partner.senden() == 1
    assert len(aufrufe) == 2 and api.partner.fehler == "kein_wort_im_ziel"
    aioclient_mock.post(ZIEL + "/api/clips", exc=TimeoutError())
    assert await api.partner.senden() == 0
    assert len(aioclient_mock.mock_calls) == 1  # unreachable: not every recording waits for its own timeout


async def test_version_kommt_in_stuecken(hass: HomeAssistant, api, socket_enabled) -> None:
    """Over the internet a file arrives in pieces: all of them are read, and a file that is too large is stopped."""
    tflite = _tflite()
    antwort = {"daten": tflite}

    async def info(_request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "nr": 51, "sha256": hashlib.sha256(tflite).hexdigest(), "cutoff": 0.93})

    async def datei(request: web.Request) -> web.StreamResponse:
        aus = web.StreamResponse()
        await aus.prepare(request)
        daten = antwort["daten"]
        stueck = len(daten) // 4 + 1
        for i in range(0, len(daten), stueck):
            await aus.write(daten[i:i + stueck])
            await asyncio.sleep(0.02)
        return aus

    app = web.Application()
    app.router.add_get("/api/wake_word_studio/api/model", info)
    app.router.add_get("/api/wake_word_studio/api/model/file", datei)
    async with TestServer(app) as server:
        api.daten["partner"] = {"adresse": str(server.make_url("")), "schluessel": "geheim-schluessel-123",
                                "heim": "Eltern"}
        antwort["daten"] = b"x" * (2 * 1024 * 1024 + 5)
        assert await api.partner.modelle_holen() == [] and api.partner.modell_fehler == "modell_kaputt"
        antwort["daten"] = tflite
        assert await api.partner.modelle_holen() == ["Hey Lumi"] and api.partner.modell_fehler is None
    sp = api.woerter["hey_lumi"].speicher
    with open(sp.modell_datei(sp.daten["aktiv"]), "rb") as gespeichert:
        assert gespeichert.read() == tflite


async def test_woerter_verknuepfen(hass: HomeAssistant, admin, api, aioclient_mock) -> None:
    """Each word goes to its counterpart only: the same name by itself, another one by choice, or none."""
    w = api.woerter["hey_lumi"]
    anderes = await api.wort_neu({"wort": "Computer"})
    anderes.speicher.aufnahme_neu({"id": "c1", "quelle": "echo", "knoten": "bad"}, wav(ton=3200))
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin)
        await hass.async_block_till_done()
    assert api.partner.offen() == 3  # the main studio's words are not known yet: it is asked for each
    ziele = [{"modell_id": "hey_lumi", "wort": "Hey Lumi", "anzeige": "Hey Lumi"},
             {"modell_id": "rechner", "wort": "Rechner", "anzeige": "Rechner"}, "kaputt", {"wort": "ohne id"}]
    aioclient_mock.get(ZIEL + "/api/clips/ping", json={"ok": True})
    aioclient_mock.get(ZIEL + "/api/words", json={"ok": True, "words": ziele})
    aioclient_mock.get(ZIEL + "/api/model", status=404, json={"ok": False, "error": "kein_modell"})
    aioclient_mock.post(ZIEL + "/api/clips", json={"ok": True, "stored": "neu"})
    r = await api.partner.testen()
    assert [x["fehler"] for x in r["woerter"]] == ["kein_modell", "nicht_verknuepft"]
    p = (await (await admin.get("/api/sprachmodell/daten")).json())["partner"]
    assert [z["modell_id"] for z in p["ziele"]] == ["hey_lumi", "rechner"] and p["offen"] == 2
    assert [(m["id"], m["gleiches"], m["verknuepft"]) for m in p["modelle"]] == [
        ("hey_lumi", "hey_lumi", True), (anderes.id, None, False)]
    # a word without a counterpart stays here and is no error
    assert await api.partner.senden() == 2 and api.partner.fehler is None
    assert "c1" in anderes.speicher.daten["aufnahmen"] and not anderes.speicher.daten["aufnahmen"]["c1"].get("weiter")
    # linked by hand to a word of another name, the other one switched off
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin, woerter={anderes.id: "rechner", "hey_lumi": ""})
        await hass.async_block_till_done()
    w.speicher.aufnahme_neu({"id": "a9", "quelle": "echo", "knoten": "kueche"}, wav(ton=3300))
    assert api.partner.offen() == 1
    with patch("custom_components.sprachmodell.partner.FormData.add_field") as feld:
        assert await api.partner.senden() == 1
    meta = json.loads(feld.call_args_list[0].args[1])
    assert meta["model"] == "rechner" and meta["word"] == "rechner"
    assert api.partner._frage(anderes) == {"word": "rechner", "alt": "rechner", "from": "Computer", "home": "Eltern"}
    aioclient_mock.mock_calls.clear()
    assert await api.partner.modelle_holen() == []
    assert [str(c[1].path).rsplit("/", 1)[-1] for c in aioclient_mock.mock_calls] == ["words", "model"]
    # another main studio: its words are other ones, the choice starts anew
    with patch("custom_components.sprachmodell.partner.Partner.senden", return_value=0), \
            patch("custom_components.sprachmodell.partner.Partner.modelle_holen", return_value=[]):
        await _verbinden(admin, adresse="https://anderes.example", woerter={anderes.id: "rechner"})
        await hass.async_block_till_done()
    assert api.partner.cfg["woerter"] == {} and "ziele" not in api.partner.stand
    for falsch in ({"woerter": []}, {"woerter": {"a": 1}}, {"woerter": {"a": "x" * 81}}):
        with pytest.raises(ValueError):
            pruefung.partner(falsch)


async def test_haupt_studio_zeigt_verknuepfungen(hass: HomeAssistant, hass_client_no_auth, api) -> None:
    w = api.woerter["hey_lumi"]
    client = await hass_client_no_auth()
    url, kopf = "/api/wake_word_studio/api/", {"Authorization": "Bearer " + api.schluessel}
    assert (await client.get(url + "words")).status == 403
    d = await (await client.get(url + "words?home=Eltern", headers=kopf)).json()
    assert d["words"] == [{"modell_id": "hey_lumi", "wort": "Hey Lumi", "anzeige": w.anzeige}]
    v = w.speicher.version_neu(_tflite(), {"cutoff": 0.9})
    w.speicher.daten["aktiv"] = v["nr"]
    frage = "model?word=hey_lumi&alt=hey_lumi&from=Computer&home=Eltern"
    assert (await client.get(url + frage, headers=kopf)).status == 200
    assert api.daten["heime"]["Eltern"]["woerter"] == {"Computer": "Hey Lumi"}
    await client.get(url + "words?home=Eltern", headers=kopf)  # asks anew: links that are gone disappear
    assert api.daten["heime"]["Eltern"]["woerter"] == {}
