"""Linked studios: a second home collects, the main studio trains.

A studio in another home (for example the parents' small NAS, without a trainer) is linked to the studio that
trains. It keeps collecting the recordings of its own devices as usual and

- sends every device recording to the main studio, in the same clip format a TECHO device uses
  (POST <address>/api/clips, header "Authorization: Bearer <key of the main studio>"), with the name of its home,
  so the recordings show up there as "<home> · <device>" and are reviewed and trained there;
- asks the main studio every hour for the active version of each of its words (GET <address>/api/model) and rolls
  a new one out to its own devices. Home Assistant reads new models when it starts, so it restarts at the studio's
  night time if a new version waits (can be switched off).

Which word belongs to which is decided per word: by itself to the word of the same name there, to a word you
chose, or not at all. A word without a counterpart stays here: nothing of it is sent, no version is taken.

Nothing is sent without a home name, an address and the key. A recording stays queued while the main studio
cannot be reached and is sent later; once the main studio confirmed it, it is deleted here (can be switched off),
so a small disk does not fill up.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError, ClientTimeout, FormData
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .bausteine import KeinModell, fehlende_bausteine
from .const import KEIN_WORT, QUELLE_GERAET, VERWORFEN, WORT
from .speicher import jetzt

if TYPE_CHECKING:
    from .zentrale import Wort, Zentrale

_LOGGER = logging.getLogger(__name__)

NIE = "nie"  # the main studio will never take this recording
EMPFAENGER = "/api/wake_word_studio"
JE_TAKT = 40  # recordings sent per round (every two minutes): a long queue drains without blocking anything
WARTEN = ClientTimeout(total=30)
GROESSTES_MODELL = 2 * 1024 * 1024

# settings of the link (stored in zentrale.json under "partner"; the key never goes back to the browser)
STANDARD_PARTNER: dict[str, Any] = {
    "adresse": "",
    "schluessel": "",
    "heim": "",
    "loeschen": True,  # delete a recording here once the main studio has it
    "neustart": True,  # restart Home Assistant at night when a new version from the main studio waits
    "woerter": {},  # word id here -> model id of the word there; "" = not linked; missing = same name
}


def basis(adresse: str) -> str:
    """The receiver address from what the user pasted: the Home Assistant address alone, or the address of the
    receiver as the main studio shows it (…/api/wake_word_studio)."""
    text = adresse.strip().rstrip("/")
    if not text:
        return ""
    for ende in ("/api/clips", "/api/model"):
        if text.endswith(ende):
            text = text[: -len(ende)]
    if text.endswith(EMPFAENGER) or text.endswith("/api/sprachmodell"):
        return text
    return text + EMPFAENGER


class Partner:
    """The link of this studio to a main studio in another home."""

    def __init__(self, hass: HomeAssistant, zentrale: Zentrale) -> None:
        self.hass = hass
        self.z = zentrale
        self._senden = asyncio.Lock()
        self._modelle = asyncio.Lock()
        # last outcome, shown in the panel: error code (None = fine) and times
        self.fehler: str | None = None
        self.modell_fehler: str | None = None

    # --- settings ---------------------------------------------------------

    @property
    def cfg(self) -> dict[str, Any]:
        return {**STANDARD_PARTNER, **(self.z.daten.get("partner") or {})}

    @property
    def aktiv(self) -> bool:
        c = self.cfg
        return bool(c["adresse"] and c["schluessel"] and c["heim"])

    @property
    def stand(self) -> dict[str, Any]:
        stand: dict[str, Any] = self.z.daten.setdefault("partner_stand", {})
        return stand

    def offen(self) -> int:
        """Device recordings not yet sent."""
        return sum(len(self._offene(w)) for w in self.z.woerter.values() if self.verknuepft(w))

    # --- which word belongs to which --------------------------------------

    def _gewaehlt(self, wort: Wort) -> str | None:
        """The word of the main studio chosen by hand: its model id, "" for not linked, None for by itself."""
        wahl = self.cfg["woerter"].get(wort.id)
        return wahl if isinstance(wahl, str) else None

    def _gleiches(self, wort: Wort) -> str | None:
        """The main studio's word of the same name (same order as Zentrale.wort_nach_namen there)."""
        namen = [wort.modell_id.strip().lower(), wort.wort.strip().lower()]
        for feld in ("modell_id", "wort", "anzeige"):
            for name in namen:
                for z in self.stand.get("ziele") or []:
                    if str(z.get(feld) or "").strip().lower() == name:
                        return str(z["modell_id"])
        return None

    def verknuepft(self, wort: Wort) -> bool:
        """Does this word have a counterpart? As long as the main studio's words are not known, it is asked."""
        wahl = self._gewaehlt(wort)
        if wahl is not None:
            return bool(wahl)
        return self.stand.get("ziele") is None or self._gleiches(wort) is not None

    async def _ziele_holen(self) -> None:
        """The words of the main studio, for the choice in the panel. An older main studio does not tell them."""
        async with async_get_clientsession(self.hass).get(
            basis(self.cfg["adresse"]) + "/api/words", params={"home": self.cfg["heim"]}, headers=self._kopf(),
            timeout=WARTEN,
        ) as antwort:
            try:
                inhalt = await antwort.json(content_type=None)
            except ValueError:
                inhalt = None
            if antwort.status == 200 and isinstance(inhalt, dict) and isinstance(inhalt.get("words"), list):
                self.stand["ziele"] = [
                    {k: str(w.get(k) or "")[:80] for k in ("modell_id", "wort", "anzeige")}
                    for w in inhalt["words"][:200] if isinstance(w, dict) and w.get("modell_id")
                ]
            elif antwort.status == 404:
                self.stand.pop("ziele", None)

    @staticmethod
    def _offene(wort: Wort) -> list[dict[str, Any]]:
        return sorted(
            (a for a in wort.speicher.daten["aufnahmen"].values()
             if a.get("quelle") == QUELLE_GERAET and not a.get("weiter") and not a.get("heim")
             and a.get("urteil") != VERWORFEN),
            key=lambda a: str(a.get("zeit") or ""),
        )

    def zustand(self, admin: bool) -> dict[str, Any]:
        """What the panel shows. The key itself never leaves Home Assistant."""
        c = self.cfg
        return {
            "aktiv": self.aktiv,
            "adresse": c["adresse"] if admin else "",
            "heim": c["heim"],
            "loeschen": c["loeschen"],
            "neustart": c["neustart"],
            "schluessel_gesetzt": bool(c["schluessel"]),
            "offen": self.offen() if self.aktiv else 0,
            "fehler": self.fehler,
            "modell_fehler": self.modell_fehler,
            "modelle": [{"id": w.id, "wort": w.wort, "gleiches": self._gleiches(w), "verknuepft": self.verknuepft(w),
                         "haupt": self._haupt_nr(w, w.speicher.daten.get("aktiv")) if self.verknuepft(w) else None,
                         "wartet": w.id in self.z.daten.get("nach_neustart", []),
                         **((self.stand.get("modelle") or {}).get(w.id) or {})}
                        for w in self.z.woerter.values()],
            "woerter": c["woerter"],
            "ziele": self.stand.get("ziele"),
            **{k: self.stand.get(k) for k in ("gesendet", "zuletzt", "modell_geprueft")},
        }

    async def setzen(self, neu: dict[str, Any]) -> None:
        """Store checked settings (pruefung.partner). An empty key keeps the stored one; no address = link off."""
        alt = self.cfg
        cfg = {**alt, **neu}
        if not neu.get("schluessel"):
            cfg["schluessel"] = alt["schluessel"]
        if cfg["adresse"] and cfg["schluessel"] == self.z.schluessel:
            # linked to itself every recording would come back as a duplicate and be deleted here
            raise ValueError("partner_selbst")
        if not cfg["adresse"]:
            cfg = dict(STANDARD_PARTNER)
        if basis(cfg["adresse"]) != basis(alt["adresse"]):
            # another main studio has other words
            cfg["woerter"] = {}
            for k in ("modell_geprueft", "ziele", "modelle"):
                self.stand.pop(k, None)
        for wid in {*alt["woerter"], *cfg["woerter"]}:
            if alt["woerter"].get(wid) != cfg["woerter"].get(wid):
                (self.stand.get("modelle") or {}).pop(wid, None)
        self.z.daten["partner"] = cfg
        self.fehler = self.modell_fehler = None
        await self.hass.async_add_executor_job(self.z.speichern)

    # --- HTTP -------------------------------------------------------------

    def _kopf(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg['schluessel']}"}

    @staticmethod
    def _code(status: int) -> str:
        return {401: "falscher_schluessel", 403: "falscher_schluessel", 404: "ziel_zu_alt"}.get(status, f"http_{status}")

    async def testen(self) -> dict[str, Any]:
        """Check address and key, and which of this studio's words the main studio knows."""
        if not self.aktiv:
            return {"ok": False, "fehler": "partner_unvollstaendig"}
        sitzung = async_get_clientsession(self.hass)
        try:
            async with sitzung.get(basis(self.cfg["adresse"]) + "/api/clips/ping", headers=self._kopf(),
                                   timeout=WARTEN) as antwort:
                if antwort.status != 200:
                    return {"ok": False, "fehler": self._code(antwort.status)}
            await self._ziele_holen()
            woerter = []
            for wort in list(self.z.woerter.values()):
                if not self.verknuepft(wort):
                    woerter.append({"wort": wort.wort, "nr": None, "fehler": "nicht_verknuepft"})
                    continue
                info, fehler = await self._modell_info(wort)
                woerter.append({"wort": wort.wort, "nr": (info or {}).get("nr"), "fehler": fehler})
        except (ClientError, TimeoutError):
            return {"ok": False, "fehler": "nicht_erreichbar"}
        return {"ok": True, "woerter": woerter}

    # --- sending recordings -----------------------------------------------

    async def senden(self) -> int:
        """Send waiting device recordings to the main studio (at most JE_TAKT per call). Returns how many it took."""
        if not self.aktiv or self._senden.locked():
            return 0
        async with self._senden:
            gesendet = 0
            problem: str | None = None
            for wort in list(self.z.woerter.values()):
                if not self.verknuepft(wort):
                    continue
                rest = JE_TAKT - gesendet
                if rest <= 0:
                    break
                fertig: list[str] = []
                nie: list[str] = []
                fehler: str | None = None
                try:
                    for a in self._offene(wort)[:rest]:
                        fehler = await self._eine(wort, a)
                        if fehler is None:
                            fertig.append(a["id"])
                        elif fehler == NIE:
                            nie.append(a["id"])
                            fehler = None
                        else:
                            break  # the next one would fail the same way (and wait for the same timeout)
                finally:
                    if fertig or nie:
                        await self._erledigt(wort, fertig, nie)
                        gesendet += len(fertig)
                if fehler:
                    problem = fehler
                    if fehler != "kein_wort_im_ziel":
                        break  # not about this word: the others would fail too
            self.fehler = problem
            return gesendet

    async def _eine(self, wort: Wort, a: dict[str, Any]) -> str | None:
        """Send one recording. None once the main studio has it (also if it had it already), NIE if it can never
        take it, else what went wrong."""
        pfad = wort.speicher.pfad("aufnahmen", a["id"] + ".wav")
        try:
            wav = await self.hass.async_add_executor_job(_lesen, pfad)
        except OSError:
            return NIE  # the file is gone
        c, ziel = self.cfg, self._gewaehlt(wort)
        meta = {
            "name": a["id"], "device": a.get("knoten") or a.get("echo") or "?", "device_name": a.get("echo"),
            "kind": a.get("art"), "at": a.get("zeit"), "score": a.get("score"), "cutoff": a.get("cutoff"),
            "slot": a.get("slot"), "model": ziel or wort.modell_id, "word": ziel or wort.wort, "home": c["heim"],
            "version": self._haupt_version(wort, a.get("zeit")),
        }
        if a.get("urteil") in (WORT, KEIN_WORT) and not a.get("auto"):
            # answered here before the link was made: your answer goes along, it is not lost
            meta["answer"], meta["person"] = a["urteil"], a.get("person")
        form = FormData()
        form.add_field("meta", json.dumps(meta), content_type="application/json")
        form.add_field("audio", wav, filename=a["id"] + ".wav", content_type="audio/wav")
        try:
            async with async_get_clientsession(self.hass).post(
                basis(c["adresse"]) + "/api/clips", data=form, headers=self._kopf(), timeout=WARTEN
            ) as antwort:
                try:
                    inhalt = await antwort.json(content_type=None)
                except ValueError:
                    inhalt = {}
                if antwort.status == 200 and isinstance(inhalt, dict) and inhalt.get("ok"):
                    if inhalt.get("stored") == "kein_wort":
                        return "kein_wort_im_ziel"
                    return None
                if antwort.status == 413 or (
                    antwort.status == 400 and isinstance(inhalt, dict) and inhalt.get("error") == "wav_format"
                ):
                    return NIE  # too large or no sound file: it must not hold up the ones behind it
                return self._code(antwort.status)
        except (ClientError, TimeoutError):
            return "nicht_erreichbar"

    def _haupt_version(self, wort: Wort, zeit: str | None) -> int | None:
        """The main studio's number of the version this studio's devices had when a recording was made."""
        return self._haupt_nr(wort, wort.speicher.version_zur_zeit(zeit))

    def _haupt_nr(self, wort: Wort, nr: int | None) -> int | None:
        """The main studio's number of a version here (every studio counts its own versions)."""
        sp = wort.speicher
        version = (sp.version(nr) if nr else None) or {}
        haupt = (version.get("bericht") or {}).get("partner_nr")
        if haupt is None:  # the model was already here before the link, and is the same file as there
            stand = (self.stand.get("modelle") or {}).get(wort.id) or {}
            haupt = stand.get("nr") if version.get("sha256") and stand.get("sha256") == version["sha256"] else None
        return haupt if isinstance(haupt, int) else None

    async def _erledigt(self, wort: Wort, ids: list[str], nie: list[str]) -> None:
        """ids arrived there (deleted here if wanted). nie will never be taken there: kept here, not sent again."""
        zeit = jetzt()
        if ids:
            stand = self.stand
            stand["gesendet"] = int(stand.get("gesendet") or 0) + len(ids)
            stand["zuletzt"] = zeit
        weg = self.cfg["loeschen"]
        for aid in nie if weg else [*ids, *nie]:
            if aid in wort.speicher.daten["aufnahmen"]:
                wort.speicher.daten["aufnahmen"][aid]["weiter"] = zeit
        await self.hass.async_add_executor_job(wort.speicher.loeschen, ids if weg else [])  # saves as well
        await self.hass.async_add_executor_job(self.z.speichern)

    # --- new versions from the main studio ----------------------------------

    def _frage(self, wort: Wort) -> dict[str, str]:
        ziel = self._gewaehlt(wort)
        return {"word": ziel or wort.modell_id, "alt": ziel or wort.wort, "from": wort.wort, "home": self.cfg["heim"]}

    async def _modell_info(self, wort: Wort) -> tuple[dict[str, Any] | None, str | None]:
        async with async_get_clientsession(self.hass).get(
            basis(self.cfg["adresse"]) + "/api/model", params=self._frage(wort), headers=self._kopf(), timeout=WARTEN
        ) as antwort:
            try:
                inhalt = await antwort.json(content_type=None)
            except ValueError:
                inhalt = {}
            if antwort.status == 200 and isinstance(inhalt, dict) and isinstance(inhalt.get("sha256"), str):
                return inhalt, None
            if isinstance(inhalt, dict) and inhalt.get("error") in ("kein_wort_im_ziel", "kein_modell"):
                return None, str(inhalt["error"])
            return None, self._code(antwort.status)

    async def modelle_holen(self) -> list[str]:
        """Roll out the main studio's active version of every word that differs from the one here. Returns the words
        that got a new version."""
        if not self.aktiv or self._modelle.locked():
            return []
        neu: list[str] = []
        async with self._modelle:
            self.modell_fehler = None
            try:
                await self._ziele_holen()
            except (ClientError, TimeoutError):
                self.modell_fehler = "nicht_erreichbar"
                return []
            for wort in list(self.z.woerter.values()):
                if not self.verknuepft(wort):
                    continue
                try:
                    if await self._ein_modell(wort):
                        neu.append(wort.wort)
                except (ClientError, TimeoutError):
                    self.modell_fehler = "nicht_erreichbar"
                    break
                except ValueError as err:
                    self.modell_fehler = str(err)
            self.stand["modell_geprueft"] = jetzt()
            await self.hass.async_add_executor_job(self.z.speichern)
        return neu

    async def _ein_modell(self, wort: Wort) -> bool:
        info, fehler = await self._modell_info(wort)
        if info is None:
            if fehler != "kein_modell":
                raise ValueError(fehler or "ziel_fehler")
            return False
        sp = wort.speicher
        aktiv = sp.version(sp.daten["aktiv"]) if sp.daten.get("aktiv") else None
        warten = wort.id in self.z.daten.get("nach_neustart", [])
        if aktiv and aktiv.get("sha256") == info["sha256"]:
            self._modell_merken(wort, info)
            return False
        # the same file already fetched and waiting for the restart: do not store it twice
        schon = next((v for v in sp.daten["versionen"] if v.get("sha256") == info["sha256"]), None)
        if schon is not None and warten:
            return False
        async with async_get_clientsession(self.hass).get(
            basis(self.cfg["adresse"]) + "/api/model/file", params=self._frage(wort), headers=self._kopf(),
            timeout=WARTEN,
        ) as antwort:
            if antwort.status != 200:
                raise ValueError(self._code(antwort.status))
            # read(n) returns what has arrived so far, over the internet only the first piece: read to the end
            stuecke = bytearray()
            async for stueck in antwort.content.iter_chunked(65536):
                stuecke += stueck
                if len(stuecke) > GROESSTES_MODELL:
                    break
            tflite = bytes(stuecke)
        if len(tflite) > GROESSTES_MODELL or hashlib.sha256(tflite).hexdigest() != info["sha256"]:
            raise ValueError("modell_kaputt")
        try:
            if fehlende_bausteine(tflite):
                raise ValueError("modell_laeuft_nicht")
        except KeinModell as err:
            raise ValueError("modell_kaputt") from err
        cutoff = _cutoff(info.get("cutoff"))
        if schon is None:
            schon = await self.hass.async_add_executor_job(sp.version_neu, tflite, {
                "herkunft": "partner", "partner_nr": info.get("nr"),
                "cutoff": cutoff, "besser": True,
            })
            schon["status"] = "geprueft"
        await self.z.einspielen(wort, schon["nr"], cutoff)
        self._modell_merken(wort, info)
        _LOGGER.info("New version v%s of %s from the main studio rolled out", info.get("nr"), wort.wort)
        return True

    def _modell_merken(self, wort: Wort, info: dict[str, Any]) -> None:
        """Which version of the main studio this word has now, and since when."""
        modelle = self.stand.setdefault("modelle", {})
        alt = modelle.get(wort.id) or {}
        if alt.get("sha256") != info["sha256"]:
            alt = {"zeit": jetzt()}
        modelle[wort.id] = {**alt, "nr": info.get("nr"), "sha256": info["sha256"]}


def _lesen(pfad: str) -> bytes:
    with open(pfad, "rb") as datei:
        return datei.read()


def _cutoff(wert: Any) -> float:
    try:
        zahl = float(wert)
    except (TypeError, ValueError):
        return 0.97
    return zahl if 0.5 <= zahl <= 0.99 else 0.97


def datei_sha(pfad: str) -> str | None:
    """sha256 of a model file (main studio side), None if it is missing."""
    if not os.path.isfile(pfad):
        return None
    with open(pfad, "rb") as datei:
        return hashlib.sha256(datei.read()).hexdigest()
