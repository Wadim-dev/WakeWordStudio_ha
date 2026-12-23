"""The hub of Wake Word Studio: any number of own wake words.

Jedes Wort hat eigene Einstellungen (Sprache, Name am Geraet, welche Geraete
auf welchem Platz), eigene Aufnahmen, eigene Versionen und eigene Trainings.
Die Zentrale selbst kennt die Geraete, die gemeinsamen Einstellungen und die
Warteschlange fuer den Trainer. Alles wird in der App eingestellt.

Storage (chosen when setting up; default /share/sprachmodell, without /share /config/sprachmodell):

    zentrale.json                Woerter, gemeinsame Einstellungen, Warteschlange
    woerter/<id>/daten.json      Aufnahmen, Versionen, Laeufe eines Worts
    woerter/<id>/aufnahmen/      WAVs
    woerter/<id>/modelle/v<n>/   Versionen
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
import logging
import os
import secrets
import shutil
import threading
import time
from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, CoreState, Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_state_change_event, async_track_time_change, async_track_time_interval
from homeassistant.util import slugify

from . import pruefung
from .bausteine import KeinModell, fehlende_bausteine
from .const import (
    BEINAHE_AUTO_UNTER,
    BEINAHE_GRENZE_MAX,
    BEINAHE_GRENZE_MIN,
    BILD_MANIFEST,
    BILD_PRUEFEN_S,
    BILD_TOKEN,
    DOMAIN,
    ENGPASS_CPU,
    ENGPASS_S,
    ENGPASS_WARTEN,
    GERAET_FEHLT_S,
    LAEUFT,
    NAME,
    PANEL_URL,
    SCHWELLE_MAX,
    SCHWELLE_MIN,
    SCHWELLE_SPIELRAUM,
    SIGNAL_NEU,
    SPRACHEN,
    STANDARD_WORT,
    STANDARD_ZENTRALE,
    TRAINER_FEHLT_S,
    TRAINER_OHNE_ID,
    TRAINER_ONLINE_S,
    TRAINER_VERGESSEN_S,
    TRAINER_VERSION,
    VERGLEICH_AB,
    VERGLEICHE_MAX,
)
from .dauer import schaetzen
from .partner import Partner
from .raum import Raeume
from .sammler import WAHL_ENDUNGEN, Sammler, alle_geraete, esphome_eintraege, geraete_info
from .speicher import Speicher, jetzt, sichere_id

_LOGGER = logging.getLogger(__name__)
MAX_NEUSTARTS = 2  # a run lost by a trainer restart is started again this often (with less memory)
ABGEHOLT_SPERRE_S = 120  # a handed-out run is not given to a second trainer within this time

SAMMELN_TAKT = timedelta(minutes=2)
HINWEIS_ID = f"{DOMAIN}_pruefen"
# Cache der ESPHome-Integration fuer eigene Aktivierungswoerter (sonst erst nach Neustart neu)
NEUSTART_MELDUNG = "restart_to_roll_out"
NEUSTART_WARTEN_S = 600  # a trainer restarted from the studio that has not reported back after this long: say so
DATEI = "zentrale.json"


def ablage_standard(hass: HomeAssistant) -> str:
    """/share ist im HA-Backup und fuer Apps lesbar; ohne /share (Container) /config."""
    return "/share/sprachmodell" if os.path.isdir("/share") else hass.config.path("sprachmodell")


def sprache_aus(hass: HomeAssistant) -> str:
    sprache = str(hass.config.language or "en").split("-")[0].lower()
    return sprache if sprache in SPRACHEN else "en"


PROTOKOLL_MAX = 500  # log lines of a run kept for the panel (all the trainer sends)
BALKEN_FELDER = ("name", "prozent", "n", "gesamt", "lief", "rest", "rest_min", "tempo", "zeit")


def trainer_name(info: dict[str, Any]) -> str:
    """Name to show: the one set with TRAINER_NAME, else processor and graphics card (the container name is random)."""
    if info.get("name_eigen") and info.get("name"):
        return str(info["name"])
    if info.get("art") == "app":
        return "Home Assistant App"
    cpu = str(info.get("prozessor") or "")
    for weg in ("(R)", "(TM)", "CPU", "Processor", "11th Gen", "12th Gen", "13th Gen", "14th Gen", "Intel ", "AMD "):
        cpu = cpu.replace(weg, "")
    cpu = " ".join(cpu.split("@")[0].split())
    gpu = next((str(k.get("name", "")).split(",")[0].replace("NVIDIA ", "").replace("GeForce ", "")
                for k in info.get("grafik") or [] if k.get("art") == "nvidia"), "")
    teile = [x for x in (cpu.replace("Core ", ""), gpu) if x]
    return " + ".join(teile) or str(info.get("name") or "Trainer")


def _live_pruefen(live: dict[str, Any]) -> dict[str, Any]:
    """Keep only what the panel shows, with limits (the trainer is trusted, but the data ends up in the browser)."""
    zeilen = [
        [z[0], str(z[1])[:16], str(z[2])[:300]]
        for z in (live.get("protokoll") or [])[-PROTOKOLL_MAX:]
        if isinstance(z, list) and len(z) == 3 and isinstance(z[0], int | float)
    ]
    schritte = [
        {k: (x[k] if isinstance(x[k], int | float) else x[k][:300])
         for k in ("phase", "schritt", "detail", "start", "ende") if k in x and isinstance(x[k], str | int | float)}
        for x in (live.get("schritte") or [])[-50:]
        if isinstance(x, dict)
    ]
    system = {k: v for k, v in (live.get("system") or {}).items() if isinstance(v, int | float) and isinstance(k, str)}
    balken = [
        {k: (x[k] if isinstance(x[k], int | float) else str(x[k])[:80]) for k in BALKEN_FELDER
         if k in x and isinstance(x[k], str | int | float)}
        for x in (live.get("balken") or [])[:8]
        if isinstance(x, dict) and isinstance(x.get("prozent"), int | float)
    ]
    # live learning curves (trainer 1.0.36+): step name -> [[step, recall %, false wakes per hour]]
    kurven = {
        str(name)[:40]: [[p[0], p[1], p[2] if isinstance(p[2], int | float) else None] for p in punkte[-60:]
                         if isinstance(p, list) and len(p) == 3 and all(isinstance(x, int | float) for x in p[:2])]
        for name, punkte in list((live.get("kurven") or {}).items())[-4:]
        if isinstance(punkte, list)
    } if isinstance(live.get("kurven"), dict) else {}
    start = live.get("start")
    return {"protokoll": zeilen, "schritte": schritte, "system": system, "balken": balken, "kurven": kurven,
            "pruefen": _pruefen_live(live.get("pruefen")),
            "start": start if isinstance(start, int | float) else None, "zeit": jetzt()}


def _pruefen_live(daten: Any) -> dict[str, Any]:
    """Interim figures of the tests running now (trainer 1.0.41+): step name -> how far, what it hears so far."""
    if not isinstance(daten, dict):
        return {}

    def zahlen(x: Any) -> dict[str, float]:
        return {str(k)[:20]: v for k, v in list(x.items())[:12] if isinstance(v, int | float)} if isinstance(x, dict) else {}

    aus = {}
    for name, d in list(daten.items())[-4:]:
        if not isinstance(d, dict):
            continue
        aus[str(name)[:40]] = {
            "teil": str(d.get("teil") or "")[:16],
            **{k: d[k] for k in ("n", "gesamt", "aehnlich", "aehnlich_n", "aehnlich_gesamt")
               if isinstance(d.get(k), int | float)},
            **{k: zahlen(d.get(k)) for k in ("hoert", "fehl", "min", "max_min")},
        }
    return aus



def version_ab(version: Any, mindestens: str) -> bool:
    """True if version (like "1.0.40") is at least mindestens; unknown versions are not."""
    def teile(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in str(v).split("-")[0].split("."))
    try:
        return teile(version) >= teile(mindestens)
    except (TypeError, ValueError):
        return False

class Wort:
    """Ein eigenes Aktivierungswort mit eigenen Aufnahmen und Versionen."""

    def __init__(self, zentrale: Zentrale, wid: str, cfg: dict[str, Any]) -> None:
        self.z = zentrale
        self.id = wid
        # stored values are checked again: an older version may have let a wrong one through
        self.cfg = {**STANDARD_WORT, **pruefung.gespeichert_wort(cfg)}
        self.speicher = Speicher(os.path.join(zentrale.ablage, "woerter", wid))
        # Details of the current or last run (live log, steps, trainer load); only in memory, the trainer resends them
        self.live: dict[str, Any] | None = None

    # --- Eigenschaften ----------------------------------------------------

    @property
    def wort(self) -> str:
        return self.cfg["wort"] or self.id

    @property
    def anzeige(self) -> str:
        if self.cfg["anzeige"]:
            return str(self.cfg["anzeige"])
        de = str(self.z.hass.config.language or "").startswith("de")
        return f"{self.wort} ({'eigenes' if de else 'custom'})"

    @property
    def modell_id(self) -> str:
        return self.cfg["modell_id"] or self.id

    @property
    def sprache(self) -> str:
        return self.cfg["sprache"] or "en"

    @property
    def geraete(self) -> dict[str, str]:
        """Knoten -> Platz ("1"/"2")."""
        return {str(k): str(v) for k, v in (self.cfg.get("geraete") or {}).items() if str(v) in ("1", "2")}

    def beinahe_grenze(self) -> float:
        """Near misses below this score are settled by the pre-review (setting of the word, kept within range)."""
        try:
            return max(BEINAHE_GRENZE_MIN, min(BEINAHE_GRENZE_MAX, float(self.cfg.get("beinahe_grenze"))))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return BEINAHE_AUTO_UNTER

    def beinahe_nachziehen(self) -> int:
        """Let the pre-review settle the near misses the settings of this word leave to it. Writes to disk when
        something changed: call it in the executor. Returns how many."""
        if not self.cfg.get("vorpruefen"):
            return 0
        return self.speicher.beinahe_nachziehen(self.wort, self.beinahe_grenze(), bool(self.cfg.get("beinahe_sofort")))

    def aktive_version(self) -> dict[str, Any] | None:
        nr = self.speicher.daten.get("aktiv")
        return self.speicher.version(nr) if nr else None

    def neue_seit_letztem_lauf(self) -> int:
        stat = self.speicher.statistik()
        letzte = next((lauf for lauf in reversed(self.speicher.daten["laeufe"]) if lauf.get("bewertet") is not None), None)
        return int(stat["bewertet"]) - int(letzte["bewertet"] if letzte else 0)

    def kurz(self) -> dict[str, Any]:
        """Fuer Listen in der App und fuer die Entitaeten."""
        stat = self.speicher.statistik()
        v = self.aktive_version() or {}
        neu = ((v.get("bericht") or {}).get("neu") or {})
        return {
            "id": self.id,
            **self.cfg,
            "anzeige": self.anzeige,
            "modell_id": self.modell_id,
            "offen": stat["offen"],
            "bewertet": stat["bewertet"],
            "aufnahmen": stat["aufnahmen"],
            "aktiv": v.get("nr"),
            "trefferquote": neu.get("trefferquote"),
            "fehlausloeser": neu.get("fehlausloeser_pro_stunde"),
            "training": self.speicher.daten["training"],
            "in_reihe": self.id in self.z.reihe(),
            "eingespielt": v.get("eingespielt"),
            "tage": self.speicher.tage(),
        }


class Zentrale:
    """Alles, was die Integration zur Laufzeit braucht."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, ablage: str) -> None:
        self.hass = hass
        self.entry = entry
        self.ablage: str = ablage
        self.daten: dict[str, Any] = {}
        self.woerter: dict[str, Wort] = {}
        self.sammler = Sammler(hass, self)
        # link to a main studio in another home (this studio then only collects and forwards)
        self.partner = Partner(hass, self)
        # every trainer that reported: id -> {"info", "kontakt" (datetime), "frei" (takes a run now)}
        self.trainer: dict[str, dict[str, Any]] = {}
        self._abgeholt: dict[str, float] = {}
        self.version = "0"
        # is the trainer image of this version published yet? (Docker trainers fetch it on restart)
        self._bild: dict[str, tuple[bool | None, float]] = {}
        self._sperre = threading.RLock()
        self._weg: list[Any] = []
        self._sammeln_spaeter: CALLBACK_TYPE | None = None
        self._zaehler_weg: CALLBACK_TYPE | None = None
        self._zaehler_ids: list[str] = []
        self._nachts_weg: CALLBACK_TYPE | None = None
        # Plattform -> Funktion, die die Entitaeten eines neuen Worts anlegt
        self.anleger: dict[str, Any] = {}
        # Repairs: (word, node) -> first time the device was missing; issue ids raised now
        self._fehlt_seit: dict[tuple[str, str], datetime] = {}
        self._engpass_seit: datetime | None = None
        self._meldungen: set[str] = set()
        # trainer id -> when the studio pressed its restart button (until it reports a fresh start)
        self._neustart: dict[str, datetime] = {}
        # room sound of each device (claps recorded next to it)
        self.raeume = Raeume(self.ablage)

    # --- Ablage -----------------------------------------------------------

    def _laden(self) -> None:
        os.makedirs(os.path.join(self.ablage, "woerter"), exist_ok=True)
        self.raeume.laden()
        try:
            with open(os.path.join(self.ablage, DATEI), encoding="utf-8") as datei:
                daten = json.load(datei)
        except (OSError, ValueError):
            daten = {}
        daten.setdefault("woerter", {})
        daten["einstellungen"] = pruefung.gespeichert_zentrale(daten.get("einstellungen"))
        daten.setdefault("gesehen", [])
        daten.setdefault("reihe", [])
        neu = "schluessel" not in daten
        daten.setdefault("schluessel", secrets.token_urlsafe(24))
        self.daten = daten
        for wid, cfg in daten["woerter"].items():
            wort = Wort(self, wid, cfg)
            wort.speicher.laden()
            wort.speicher.vorschlaege()
            wort.beinahe_nachziehen()
            self.woerter[wid] = wort
        for tid, t in (daten.get("trainer") or {}).items():
            try:
                kontakt = datetime.fromisoformat(t["zuletzt"])
            except (KeyError, TypeError, ValueError):
                continue
            self.trainer[tid] = {"info": dict(t.get("info") or {}), "kontakt": kontakt, "frei": False}
        if neu:  # first start: keep the trainer key from now on
            self.speichern()

    def speichern(self) -> None:
        with self._sperre:
            self.daten["woerter"] = {wid: w.cfg for wid, w in self.woerter.items()}
            self.daten["gesehen"] = self.daten["gesehen"][-5000:]
            pause = self.daten.get("trainer_pause") or []
            self.daten["trainer"] = {
                tid: {"info": {k: v for k, v in t["info"].items() if k not in ("swap_belegt_gb", "platz_frei_gb")},
                      "zuletzt": t["kontakt"].isoformat()}
                for tid, t in self.trainer.items()
            }
            self.daten["trainer_pause"] = [tid for tid in pause if tid in self.trainer]
            pfad = os.path.join(self.ablage, DATEI)
            with open(pfad + ".tmp", "w", encoding="utf-8") as datei:
                json.dump(self.daten, datei, ensure_ascii=False, indent=1)
            os.replace(pfad + ".tmp", pfad)

    @callback
    def speichern_spaeter(self) -> None:
        self.hass.async_add_executor_job(self.speichern)

    def opt(self, name: str) -> Any:
        return self.daten.get("einstellungen", {}).get(name, STANDARD_ZENTRALE[name])

    def tage_unbewertet(self) -> int:
        """Days an unreviewed device recording is kept. Never below the smallest value the panel allows: a wrong
        setting must not delete recordings."""
        von, bis = pruefung.GANZE["unbewertet_tage"]
        try:
            return max(von, min(bis, int(self.opt("unbewertet_tage"))))
        except (TypeError, ValueError, OverflowError):
            return int(str(STANDARD_ZENTRALE["unbewertet_tage"]))

    @property
    def schluessel(self) -> str:
        return str(self.daten["schluessel"])

    def personen(self) -> list[str]:
        eigene = [p for p in self.opt("personen") if p]
        if eigene:
            return eigene
        return sorted(
            s.attributes.get("friendly_name") or s.entity_id for s in self.hass.states.async_all("person")
        )

    # --- Trainer ----------------------------------------------------------

    def ist_online(self, tid: str) -> bool:
        t = self.trainer.get(tid)
        return bool(t and (datetime.now(UTC) - t["kontakt"]).total_seconds() < TRAINER_ONLINE_S)

    @property
    def trainer_online(self) -> bool:
        return any(self.ist_online(tid) for tid in self.trainer)

    @property
    def trainer_kontakt(self) -> datetime | None:
        return max((t["kontakt"] for t in self.trainer.values()), default=None)

    @trainer_kontakt.setter
    def trainer_kontakt(self, wert: datetime) -> None:
        for t in self.trainer.values():
            t["kontakt"] = wert

    def haupt_trainer(self) -> str | None:
        """The trainer shown where only one fits (sensor, single-trainer view): the one running a run, else the
        one that would get the next run, else the one heard from last."""
        for wort in self.woerter.values():
            t = wort.speicher.daten["training"]
            if t.get("phase") in LAEUFT and t.get("trainer") in self.trainer:
                return str(t["trainer"])
        return self.ziel_trainer() or max(self.trainer, key=lambda k: self.trainer[k]["kontakt"], default=None)

    @property
    def trainer_info(self) -> dict[str, Any]:
        tid = self.haupt_trainer()
        return dict(self.trainer[tid]["info"]) if tid else {}

    @trainer_info.setter
    def trainer_info(self, info: dict[str, Any]) -> None:
        self.trainer_sehen(TRAINER_OHNE_ID)["info"] = dict(info)

    def trainer_sehen(self, tid: str, frei: bool | None = None) -> dict[str, Any]:
        """A trainer asked or reported: remember when, and whether it could take a run now."""
        t = self.trainer.get(tid)
        if t is None:
            t = self.trainer[tid] = {"info": {}, "kontakt": datetime.now(UTC), "frei": True}
            if tid != TRAINER_OHNE_ID and "trainer_alt" not in self.daten:
                # runs from before trainers had an id were made by the first trainer that sends one
                self.daten["trainer_alt"] = tid
            if TRAINER_OHNE_ID in self.trainer and tid != TRAINER_OHNE_ID and not self.ist_online(TRAINER_OHNE_ID):
                self.trainer.pop(TRAINER_OHNE_ID)  # the same trainer, updated: it now sends an id
            self.speichern_spaeter()
        t["kontakt"] = datetime.now(UTC)
        if frei is not None:
            t["frei"] = frei
        return t

    def trainer_pausiert(self, tid: str) -> bool:
        return tid in (self.daten.get("trainer_pause") or [])

    async def trainer_einstellen(self, tid: str, pause: bool | None = None, vergessen: bool = False) -> None:
        """Let a trainer take runs or not, or remove it from the list (it appears again when it reports)."""
        liste = [x for x in self.daten.get("trainer_pause") or [] if x != tid]
        if pause:
            liste.append(tid)
        self.daten["trainer_pause"] = liste
        if vergessen:
            self.trainer.pop(tid, None)
            if self.opt("trainer_wahl") == tid:
                self.daten.setdefault("einstellungen", {})["trainer_wahl"] = "auto"
        await self.hass.async_add_executor_job(self.speichern)
        self.geaendert()

    def neustart_taste(self, tid: str) -> str:
        """The button entity that restarts this trainer, "" if none. The single button of versions before 1.0.34
        belongs to the Proxmox trainer, or to the only trainer there is."""
        tasten = self.opt("neustart_tasten") or {}
        if isinstance(tasten, dict) and tid in tasten:
            return str(tasten[tid] or "")
        alt = str(self.opt("trainer_neustart") or "")
        if not alt or (isinstance(tasten, dict) and alt in tasten.values()):
            return ""
        proxmox = [k for k, t in self.trainer.items() if (t.get("info") or {}).get("ort") == "proxmox"]
        besitzer = proxmox[0] if len(proxmox) == 1 else next(iter(self.trainer)) if len(self.trainer) == 1 else None
        return alt if besitzer == tid else ""

    async def neustart_taste_setzen(self, tid: str, entity: str) -> None:
        tasten = dict(self.opt("neustart_tasten") or {})
        alt = self.neustart_taste(tid)
        geprueft = pruefung.zentrale({"neustart_tasten": {tid: entity}})["neustart_tasten"]
        tasten.update(geprueft)
        e = self.daten.setdefault("einstellungen", {})
        e["neustart_tasten"] = tasten
        if alt and alt == e.get("trainer_neustart"):
            e["trainer_neustart"] = ""  # the old single button now belongs to this trainer only
        await self.hass.async_add_executor_job(self.speichern)
        self.geaendert()

    def neustart_zustand(self, tid: str) -> dict[str, Any] | None:
        """{"seit", "zu_lange"} while a restart from the studio waits for the trainer to report back."""
        seit = self._neustart.get(tid)
        if seit is None:
            return None
        dauer = (datetime.now(UTC) - seit).total_seconds()
        if dauer > 3 * NEUSTART_WARTEN_S:
            self._neustart.pop(tid, None)
            return None
        return {"seit": seit.isoformat(), "zu_lange": dauer > NEUSTART_WARTEN_S}

    async def trainer_neustarten(self, tid: str) -> None:
        """Press the trainer's restart button once; again only after it reported back (or after 10 minutes)."""
        taste = self.neustart_taste(tid)
        if not taste:
            raise ValueError("keine_taste")
        z = self.neustart_zustand(tid)
        if z and not z["zu_lange"]:
            raise ValueError("startet_schon")
        await self.hass.services.async_call("button", "press", {"entity_id": taste}, blocking=True)
        self._neustart[tid] = datetime.now(UTC)
        self.geaendert()

    def laeuft_bei(self, tid: str) -> list[Wort]:
        """Words whose run this trainer is working on (runs from trainers without id count for those too)."""
        return [w for w in self.woerter.values() if w.speicher.daten["training"].get("phase") in LAEUFT
                and w.speicher.daten["training"].get("trainer", TRAINER_OHNE_ID) in (tid, TRAINER_OHNE_ID)]

    def dauer(self, wort: Wort | None = None) -> dict[str, dict[str, Any] | None]:
        """Estimated duration of the next run of a word (else of the word with the most runs) on each trainer."""
        if wort is None:
            wort = max(self.woerter.values(), key=lambda w: len(w.speicher.daten["laeufe"]), default=None)
        laeufe = wort.speicher.daten["laeufe"] if wort else []
        return schaetzen(laeufe, {tid: t["info"] for tid, t in self.trainer.items()}, str(self.opt("geraet")),
                         self.daten.get("trainer_alt"))

    def ziel_trainer(self, wort: Wort | None = None) -> str | None:
        """The trainer that gets the next run: the chosen one if it is on, free and not paused (busy: the run waits
        for it), otherwise the fastest free one. None if no trainer can take a run now."""
        moeglich = [tid for tid in self.trainer if self.ist_online(tid) and not self.trainer_pausiert(tid)]
        wahl = str(self.opt("trainer_wahl"))
        frei = [tid for tid in moeglich if self.trainer[tid].get("frei", True) and not self.laeuft_bei(tid)]
        if wahl in moeglich:
            return wahl if wahl in frei else None
        if len(frei) <= 1:
            return frei[0] if frei else None
        dauer = self.dauer(wort)
        return min(frei, key=lambda tid: ((dauer.get(tid) or {}).get("einfach") or float("inf"), tid))

    @callback
    def geaendert(self) -> None:
        async_dispatcher_send(self.hass, SIGNAL_NEU)

    # --- Geraete ----------------------------------------------------------

    def geraete(self) -> dict[str, str]:
        """Alle Geraete mit Aufwach-Aufnahmen: Knoten -> Name."""
        return alle_geraete(self.hass)

    def wort_fuer(self, knoten: str, platz: str | None, modell: str | None) -> Wort | None:
        """Zu welchem Wort gehoert eine Aufnahme dieses Geraets?"""
        for w in self.woerter.values():
            if w.geraete.get(knoten) == str(platz or "1"):
                return w
        if modell:
            klein = str(modell).lower()
            for w in self.woerter.values():
                if klein in (w.modell_id.lower(), w.anzeige.lower(), w.wort.lower()):
                    return w
        return None

    def wort_nach_namen(self, *namen: Any) -> Wort | None:
        """The word a linked studio means: by model id first, then by the word itself or its name on the devices."""
        gesucht = [str(n).strip().lower() for n in namen if isinstance(n, str) and n.strip()]
        for feld in ("modell_id", "wort", "anzeige"):
            for name in gesucht:
                for w in self.woerter.values():
                    if str(getattr(w, feld)).lower() == name:
                        return w
        return None

    @callback
    def heim_gesehen(self, heim: str, modell: bool = False, woerter: dict[str, str] | None = None) -> None:
        """A linked studio in another home sent a recording (or asked for a version): shown in the settings.
        woerter: which of its words asked for which word here; empty = it is about to ask for all of them."""
        heime = self.daten.setdefault("heime", {})
        eintrag = heime.setdefault(heim, {})
        if woerter is not None:
            bisher = eintrag.get("woerter") or {}
            eintrag["woerter"] = dict(list({**bisher, **woerter}.items())[-50:]) if woerter else {}
        if modell:
            eintrag["modell"] = jetzt()
        else:
            eintrag["zuletzt"] = jetzt()
            eintrag["anzahl"] = int(eintrag.get("anzahl") or 0) + 1
        if len(heime) > 20:  # never grows without end: the oldest go
            for alt in sorted(heime, key=lambda h: str(heime[h].get("zuletzt") or ""))[:-20]:
                heime.pop(alt, None)
        self.speichern_spaeter()

    def benutzte_geraete(self) -> set[str]:
        return {k for w in self.woerter.values() for k in w.geraete}

    def _entitaeten(self, knoten: str, domain: str, endung: str) -> list[er.RegistryEntry]:
        eintrag = esphome_eintraege(self.hass).get(knoten)
        if eintrag is None:
            return []
        reg = er.async_get(self.hass)
        return [
            e for e in er.async_entries_for_config_entry(reg, eintrag.entry_id)
            if e.domain == domain and not e.disabled_by
            and (e.entity_id.endswith(endung) or str(e.unique_id).endswith(endung))
        ]

    def schwelle_entitaet(self, knoten: str, platz: str) -> str | None:
        treffer = self._entitaeten(knoten, "number", f"_assistant_{platz}_wake_word_threshold")
        return treffer[0].entity_id if treffer else None

    def wortwahl_entitaet(self, knoten: str, platz: str) -> str | None:
        """Auswahl "Aktivierungswort" (Platz 1) bzw. "Aktivierungswort 2" am Geraet."""
        treffer = self._entitaeten(knoten, "select", WAHL_ENDUNGEN.get(platz, f"-wake_word_{platz}"))
        return treffer[0].entity_id if treffer else None

    def geraete_zustand(self) -> list[dict[str, Any]]:
        """Fuer die App: jedes Geraet mit Plaetzen, Wort darauf und Schwelle."""
        aus: list[dict[str, Any]] = []
        for knoten, info in geraete_info(self.hass).items():
            name = info["name"]
            plaetze = {}
            for platz in info["plaetze"]:
                wahl = self.wortwahl_entitaet(knoten, platz)
                schwelle = self.schwelle_entitaet(knoten, platz)
                sw = self.hass.states.get(wahl) if wahl else None
                ss = self.hass.states.get(schwelle) if schwelle else None
                wort = next((w.id for w in self.woerter.values() if w.geraete.get(knoten) == platz), None)
                try:
                    schwellwert = float(ss.state) if ss else None
                except ValueError:
                    schwellwert = None
                plaetze[platz] = {
                    "wort": wort,
                    "auswahl": sw.state if sw else None,
                    "optionen": list(sw.attributes.get("options") or []) if sw else [],
                    "schwelle": schwellwert,
                    "auswahl_entitaet": wahl,
                    "schwelle_entitaet": schwelle,
                }
            aus.append({
                "knoten": knoten, "name": name, "plaetze": plaetze, "clips": info["clips"],
                "fehler": self.sammler.fehler.get(knoten),
                "zaehler": self._zaehlerstand(knoten),
                "raum": self.raeume.zustand(knoten),
                "senden": self._senden_zustand(knoten),
            })
        return aus

    def _zustand_von(self, knoten: str, domain: str, endung: str) -> tuple[str | None, str | None]:
        """(entity_id, state) of the first entity of the device with this ending."""
        eintrag = esphome_eintraege(self.hass).get(knoten)
        if eintrag is None:
            return None, None
        kern = endung.lstrip("_")
        for e in er.async_entries_for_config_entry(er.async_get(self.hass), eintrag.entry_id):
            if e.domain != domain or e.disabled_by:
                continue
            # entity ids can be renamed; the ESPHome unique id ends in "-<object id>"
            if not (e.entity_id.endswith(endung) or str(e.unique_id).endswith(("-" + kern, endung))):
                continue
            s = self.hass.states.get(e.entity_id)
            return e.entity_id, (s.state if s else None)
        return None, None

    def _senden_zustand(self, knoten: str) -> dict[str, Any] | None:
        """Firmware that sends its clips itself (TECHO "Send wake clips to"): what the guide in Settings needs.

        None when the device has no such select. The address and token can only be set on the device's own
        setup page, so the app offers to switch that page on and open it.
        """
        ziel_id, ziel = self._zustand_von(knoten, "select", "_send_wake_clips_to")
        if ziel_id is None:
            return None
        seite_id, seite = self._zustand_von(knoten, "switch", "_setup_page")
        behalten_id, behalten = self._zustand_von(knoten, "switch", "_keep_wake_clips")
        _, ip = self._zustand_von(knoten, "sensor", "_ip_address")
        status_id, status = self._zustand_von(knoten, "sensor", "_wake_clip_sending")
        offen_id, offen = self._zustand_von(knoten, "sensor", "_wake_clips_unsent")
        ipv4 = next((t.strip() for t in str(ip or "").split(",") if t.strip().count(".") == 3), None)
        z = self.hass.states.get(ziel_id)
        optionen = [str(o) for o in (z.attributes.get("options") or [])] if z else []
        return {
            "ziel": ziel, "ziel_entitaet": ziel_id, "ziel_optionen": optionen,
            "seite": seite, "seite_entitaet": seite_id,
            "behalten": behalten, "behalten_entitaet": behalten_id,
            "ip": ipv4, "status": status, "status_entitaet": status_id, "offen": offen, "offen_entitaet": offen_id,
        }

    def _zaehlerstand(self, knoten: str) -> int | None:
        for e in self._entitaeten(knoten, "sensor", "_wake_clips"):
            s = self.hass.states.get(e.entity_id)
            try:
                return int(float(s.state)) if s else None
            except ValueError:
                return None
        return None

    # --- Woerter ----------------------------------------------------------

    async def wort_neu(self, cfg: dict[str, Any]) -> Wort:
        text = str(cfg.get("wort") or "").strip()
        if not text:
            raise ValueError("wort_fehlt")
        basis = sichere_id(slugify(text) or "wort").lower() or "wort"
        wid, n = basis, 2
        while wid in self.woerter:
            wid, n = f"{basis}_{n}", n + 1
        neu = {**STANDARD_WORT, "sprache": sprache_aus(self.hass)}
        neu.update(pruefung.wort(cfg))
        neu["wort"] = text
        neu["modell_id"] = sichere_id(str(neu.get("modell_id") or wid)).lower()
        wort = Wort(self, wid, neu)
        await self.hass.async_add_executor_job(wort.speicher.laden)
        # Gibt es das Modell schon in custom_wake_words (z. B. von Hand trainiert)? Dann als v1 nehmen
        datei = self.hass.config.path("custom_wake_words", wort.modell_id + ".tflite")
        await self.hass.async_add_executor_job(wort.speicher.vorhandenes_uebernehmen, datei)
        self.woerter[wid] = wort
        self._geraete_freiraeumen(wort)
        await self.hass.async_add_executor_job(self.speichern)
        await self._nach_wortaenderung(neu=wort)
        return wort

    def _geraete_freiraeumen(self, wort: Wort) -> None:
        """Ein Platz an einem Geraet gehoert immer nur einem Wort."""
        for anderes in self.woerter.values():
            if anderes is wort:
                continue
            for knoten, platz in wort.geraete.items():
                if anderes.geraete.get(knoten) == platz:
                    anderes.cfg["geraete"] = {k: v for k, v in anderes.geraete.items() if k != knoten}

    async def wort_aendern(self, wid: str, cfg: dict[str, Any]) -> Wort:
        wort = self.woerter[wid]
        if "wort" in cfg and not str(cfg["wort"]).strip():
            raise ValueError("wort_fehlt")
        geprueft = pruefung.wort(cfg)  # raises before anything is changed
        for k, v in geprueft.items():
            if k != "modell_id":
                wort.cfg[k] = v
        self._geraete_freiraeumen(wort)
        await self.hass.async_add_executor_job(self.speichern)
        if {"vorpruefen", "beinahe_grenze", "beinahe_sofort"} & set(geprueft):
            # what comes to review changed: apply it to what is waiting right away
            if await self.hass.async_add_executor_job(wort.beinahe_nachziehen):
                self.erinnern()
        await self._nach_wortaenderung()
        return wort

    async def wort_loeschen(self, wid: str, dateien_auch: bool) -> None:
        wort = self.woerter.pop(wid)
        if wid in self.daten["reihe"]:
            self.daten["reihe"].remove(wid)
        await self.hass.async_add_executor_job(self.speichern)
        if dateien_auch:
            await self.hass.async_add_executor_job(shutil.rmtree, wort.speicher.ordner, True)
        await self._nach_wortaenderung(weg=wid)

    async def _nach_wortaenderung(self, neu: Wort | None = None, weg: str | None = None) -> None:
        self._zaehler_beobachten()
        if neu is not None:
            for anlegen in self.anleger.values():
                anlegen(neu)
        if weg is not None:
            # Entitaeten des Worts entfernen
            reg = er.async_get(self.hass)
            for e in er.async_entries_for_config_entry(reg, self.entry.entry_id):
                if str(e.unique_id).startswith(f"{DOMAIN}_{weg}_"):
                    reg.async_remove(e.entity_id)
            dr_reg = dr.async_get(self.hass)
            if geraet := dr_reg.async_get_device(identifiers={(DOMAIN, f"wort_{weg}")}):
                dr_reg.async_remove_device(geraet.id)
        self.geaendert()

    # --- Start / Stop -----------------------------------------------------

    async def starten(self) -> None:
        await self.hass.async_add_executor_job(self._laden)
        self._alte_geraete_entfernen()
        for wort in self.woerter.values():
            t = wort.speicher.daten["training"]
            if t.get("phase") in LAEUFT:
                # Home Assistant restarted during a run: the trainer keeps working and reports again.
                # Only if it stays silent for 20 minutes is the run treated as lost (_verlorene_laeufe).
                t["aktualisiert"] = jetzt()
        self._weg.append(async_track_time_interval(self.hass, self._takt, SAMMELN_TAKT))
        self._weg.append(async_track_time_interval(self.hass, self._stuendlich, timedelta(hours=1)))
        self.nachts_planen()
        self._weg.append(async_call_later(self.hass, 20, self._takt))
        self._weg.append(async_call_later(self.hass, 60, self._stuendlich))
        if self.daten.get("nach_neustart"):
            if self.hass.state is CoreState.running:
                self.neustart_meldung()  # only the integration was reloaded: ESPHome still has the old list
            else:
                # Home Assistant is starting and reads the new models now; select them once the devices are back
                self._weg.append(async_call_later(self.hass, 90, self.nach_neustart))

    @callback
    def nachts_planen(self) -> None:
        if self._nachts_weg:
            self._nachts_weg()
        try:
            zeit = pruefung.uhrzeit(self.opt("uhrzeit"))
        except ValueError:  # cannot happen with checked settings; a wrong time must never stop the integration
            zeit = str(STANDARD_ZENTRALE["uhrzeit"])
        stunde, minute = (int(x) for x in zeit.split(":"))
        self._nachts_weg = async_track_time_change(self.hass, self._nachts, hour=stunde, minute=minute, second=0)

    @callback
    def _alte_geraete_entfernen(self) -> None:
        """Devices of words that no longer exist (deleted while Home Assistant was off)."""
        reg = dr.async_get(self.hass)
        for geraet in dr.async_entries_for_config_entry(reg, self.entry.entry_id):
            if not self.geraet_gehoert(geraet):
                reg.async_update_device(geraet.id, remove_config_entry_id=self.entry.entry_id)

    def geraet_gehoert(self, geraet: dr.DeviceEntry) -> bool:
        """Is this device the hub itself or one of the current words?"""
        for domain, ident in geraet.identifiers:
            if domain != DOMAIN:
                continue
            if ident == DOMAIN or (ident.startswith("wort_") and ident[5:] in self.woerter):
                return True
        return False

    async def stoppen(self) -> None:
        for issue in self._meldungen:
            ir.async_delete_issue(self.hass, DOMAIN, issue)
        self._meldungen.clear()
        ir.async_delete_issue(self.hass, DOMAIN, NEUSTART_MELDUNG)
        for weg in self._weg:
            weg()
        self._weg.clear()
        for weg in (self._zaehler_weg, self._nachts_weg, self._sammeln_spaeter):
            if weg:
                weg()
        self._zaehler_weg = self._nachts_weg = self._sammeln_spaeter = None
        await self.hass.async_add_executor_job(self.speichern)
        for wort in self.woerter.values():
            await self.hass.async_add_executor_job(wort.speicher.speichern)

    @callback
    def _zaehler_beobachten(self) -> None:
        """Zaehler "Wake clips" der Geraete beobachten (neu, wenn Geraete dazukommen)."""
        sensoren = sorted(
            e.entity_id for k in self.geraete() for e in self._entitaeten(k, "sensor", "_wake_clips")
        )
        if sensoren == self._zaehler_ids:
            return
        if self._zaehler_weg:
            self._zaehler_weg()
            self._zaehler_weg = None
        self._zaehler_ids = sensoren
        if sensoren:
            self._zaehler_weg = async_track_state_change_event(self.hass, sensoren, self._zaehler)

    @callback
    def _zaehler(self, _event: Event[EventStateChangedData]) -> None:
        # Kurz warten: das Geraet schreibt die Aufnahme erst fertig
        if self._sammeln_spaeter:
            self._sammeln_spaeter()
        self._sammeln_spaeter = async_call_later(self.hass, 5, self._takt)

    # --- Regelmaessiges ---------------------------------------------------

    async def _takt(self, _now: Any = None) -> None:
        self._sammeln_spaeter = None
        self._zaehler_beobachten()
        self._verlorene_laeufe()
        try:
            await self.geraete_umzug()
        except Exception:
            _LOGGER.exception("Following a renamed device failed")
        self.reparaturen_pruefen()
        await self.jetzt_holen()
        await self.weiterleiten()

    async def weiterleiten(self) -> None:
        """Linked to a main studio: send the waiting recordings there."""
        if not self.partner.aktiv:
            return
        try:
            if await self.partner.senden():
                self.geaendert()
        except Exception:
            _LOGGER.exception("Sending recordings to the main studio failed")

    async def jetzt_holen(self) -> bool:
        """Ask the devices for new recordings. False if that failed."""
        try:
            neu = await self.sammler.holen()
        except Exception:
            _LOGGER.exception("Fetching recordings failed")
            return False
        # near misses the pre-review settles at once wait two minutes first (a wake may follow): catch up here
        erledigt = 0
        for wort in list(self.woerter.values()):
            if wort.cfg.get("vorpruefen") and wort.cfg.get("beinahe_sofort"):
                erledigt += await self.hass.async_add_executor_job(wort.beinahe_nachziehen)
        if erledigt:
            self.erinnern()
        if neu or erledigt:
            self.geaendert()
        return True

    async def _stuendlich(self, _now: Any = None) -> None:
        for tid in [tid for tid, t in self.trainer.items()
                    if (datetime.now(UTC) - t["kontakt"]).total_seconds() > TRAINER_VERGESSEN_S]:
            await self.trainer_einstellen(tid, vergessen=True)
        weg = 0
        for wort in self.woerter.values():
            weg += await self.hass.async_add_executor_job(
                wort.speicher.aufraeumen, self.tage_unbewertet()
            )
        if weg:
            self.geaendert()
        self.erinnern()
        await self.schwelle_pruefen()
        await self.partner_modelle()

    async def partner_modelle(self, _now: Any = None) -> None:
        """Linked to a main studio: fetch and roll out its new versions."""
        if not self.partner.aktiv:
            return
        try:
            await self.partner.modelle_holen()
        except Exception:
            _LOGGER.exception("Fetching new versions from the main studio failed")
        self.geaendert()

    @callback
    def _verlorene_laeufe(self) -> None:
        """Trainer meldet sich bei laufendem Training nicht mehr (Neustart, Absturz): Lauf als Fehler beenden."""
        for wort in self.woerter.values():
            t = wort.speicher.daten["training"]
            if t.get("phase") not in LAEUFT or not t.get("aktualisiert"):
                continue
            alter = datetime.now(UTC) - datetime.fromisoformat(t["aktualisiert"])
            if alter.total_seconds() > 20 * 60:
                self._lauf_verloren(wort)

    def _lauf_verloren(self, wort: Wort) -> None:
        """The trainer restarted or went silent during a run (usually memory): queue the run again, the trainer then
        needs less memory. Only after MAX_NEUSTARTS such restarts the run ends with an error."""
        n = int(wort.speicher.daten["training"].get("neustarts") or 0) + 1
        if n > MAX_NEUSTARTS:
            self.trainer_meldet({"wort_id": wort.id, "phase": "fehler", "schritt": "trainer_getrennt"})
            return
        _LOGGER.warning("Trainer lost the run for %s, starting it again with less memory (%s/%s)",
                        wort.wort, n, MAX_NEUSTARTS)
        vergleich = wort.speicher.daten["training"].get("vergleich")
        wort.speicher.daten["training"] = {"phase": "bereit"}
        self.auftrag(wort.id, "fortsetzen", sparsam=n, vergleich=vergleich)

    async def geraete_umzug(self) -> list[tuple[str, str]]:
        """A device that got a new name in ESPHome is still the same device: its word, room sound and recordings
        follow by themselves, and nobody is told that it is missing.

        The studio remembers the ESPHome config entry of every device it has seen; a rename keeps that entry. For a
        device renamed before the studio remembered it, there is one safe sign left: exactly one device that no
        word uses has the missing device's word selected on the same slot.
        Returns the moves made as (old node, new node)."""
        eintraege = esphome_eintraege(self.hass)
        bekannt: dict[str, str] = self.daten.setdefault("geraete_ids", {})
        nach_id = {e.entry_id: k for k, e in eintraege.items()}
        benutzt = self.benutzte_geraete()
        umzuege: list[tuple[str, str]] = []
        for alt in sorted((benutzt | set(self.raeume.stand)) - set(eintraege)):
            neu = nach_id.get(bekannt.get(alt, ""))
            if neu is None and alt in benutzt and alt not in bekannt:
                neu = self._umbenannt_erraten(alt, set(eintraege) - set(bekannt) - {n for _, n in umzuege})
            if neu is None or neu == alt:
                continue
            umzuege.append((alt, neu))
        geaendert = False
        for alt, neu in umzuege:
            _LOGGER.info("Device %s is now called %s: word, room sound and recordings follow", alt, neu)
            for wort in self.woerter.values():
                if alt in wort.geraete and neu not in wort.geraete:
                    wort.cfg["geraete"] = {(neu if k == alt else k): v for k, v in wort.geraete.items()}
                await self.hass.async_add_executor_job(wort.speicher.knoten_umziehen, alt, neu)
                self._fehlt_seit.pop((wort.id, alt), None)
            await self.hass.async_add_executor_job(self.raeume.umziehen, alt, neu)
            self.sammler.fehler.pop(alt, None)
            bekannt.pop(alt, None)
            geaendert = True
        for knoten, eintrag in eintraege.items():
            if bekannt.get(knoten) != eintrag.entry_id:
                bekannt[knoten] = eintrag.entry_id
                geaendert = True
        if geaendert:
            await self.hass.async_add_executor_job(self.speichern)
        if umzuege:
            self._zaehler_beobachten()
            self.geaendert()
        return umzuege

    def _umbenannt_erraten(self, alt: str, kandidaten: set[str]) -> str | None:
        """For a rename from before the studio remembered config entries: the one never seen device that has the
        missing device's word selected on the same slot, with that slot not used by a word yet. Two or more such
        devices: no guess."""
        treffer = set()
        for wort in self.woerter.values():
            platz = wort.geraete.get(alt)
            if platz is None:
                continue
            for knoten in kandidaten:
                if any(w.geraete.get(knoten) == platz for w in self.woerter.values()):
                    continue  # that slot already belongs to a word
                ent = self.wortwahl_entitaet(knoten, platz)
                zustand = self.hass.states.get(ent) if ent else None
                if zustand is not None and zustand.state == wort.anzeige:
                    treffer.add(knoten)
        return treffer.pop() if len(treffer) == 1 else None

    @callback
    def reparaturen_pruefen(self) -> None:
        """Raise a repair issue for things only the user can fix, remove it once fixed."""
        jetzt_ = datetime.now(UTC)
        vorhanden = set(geraete_info(self.hass))
        gewollt: dict[str, tuple[str, dict[str, str]]] = {}
        for wort in self.woerter.values():
            for knoten in wort.geraete:
                schluessel = (wort.id, knoten)
                if knoten in vorhanden:
                    self._fehlt_seit.pop(schluessel, None)
                    continue
                seit = self._fehlt_seit.setdefault(schluessel, jetzt_)
                if (jetzt_ - seit).total_seconds() >= GERAET_FEHLT_S:
                    gewollt[f"device_missing_{wort.id}_{knoten}"] = (
                        "device_missing", {"word": wort.wort, "device": knoten},
                    )
        wartet_seit = [
            datetime.fromisoformat(w.speicher.daten["training"]["seit"])
            for w in self.woerter.values()
            if w.speicher.daten["training"].get("phase") == "wartet" and w.speicher.daten["training"].get("seit")
        ]
        if not self.trainer_online and wartet_seit and (jetzt_ - min(wartet_seit)).total_seconds() >= TRAINER_FEHLT_S:
            gewollt["trainer_missing"] = ("trainer_missing", {"panel": f"/{PANEL_URL}/einstellungen"})
        engpass = self.engpass()
        if engpass is None:
            self._engpass_seit = None
        else:
            self._engpass_seit = self._engpass_seit or jetzt_
            if (jetzt_ - self._engpass_seit).total_seconds() >= ENGPASS_S:
                gewollt["trainer_slow"] = (f"trainer_slow_{engpass}", {"panel": f"/{PANEL_URL}/einstellungen"})
        for issue_id, (schluessel_, platzhalter) in gewollt.items():
            ir.async_create_issue(
                self.hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                translation_key=schluessel_, translation_placeholders=platzhalter,
            )
        for issue_id in self._meldungen - set(gewollt):
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
        self._meldungen = set(gewollt)

    def trainer_last(self) -> dict[str, Any]:
        """Current load of the trainer from the running word's live data (empty if nothing runs or it is stale)."""
        for w in self.woerter.values():
            if w.speicher.daten["training"].get("phase") in LAEUFT and w.live and w.live.get("system"):
                try:
                    alter = (datetime.now(UTC) - datetime.fromisoformat(w.live["zeit"])).total_seconds()
                except (TypeError, ValueError):
                    continue
                if alter < 300:
                    return dict(w.live["system"])
        return {}

    def engpass(self) -> str | None:
        """'memory' or 'disk' if the trainer is held up (mostly waiting, processor hardly used), else None."""
        last = self.trainer_last()
        if not last or last.get("cpu", 100) >= ENGPASS_CPU:
            return None
        if last.get("speicher_warten", 0) >= ENGPASS_WARTEN:
            return "memory"
        if last.get("platte_warten", 0) >= ENGPASS_WARTEN:
            return "disk"
        return None

    def offen_gesamt(self) -> int:
        return sum(len(w.speicher.offen()) for w in self.woerter.values())

    @callback
    def erinnern(self) -> None:
        """Hinweis in HA (Glocke), wenn Aufnahmen schon lange warten."""
        tage = int(self.opt("erinnerung_tage"))
        aeltestes = min(
            (w.speicher.statistik()["aeltestes_offen"] for w in self.woerter.values()
             if w.speicher.statistik()["aeltestes_offen"]),
            default=None,
        )
        # linked to a main studio: recordings are reviewed there, nobody here is asked to
        if tage <= 0 or not aeltestes or self.partner.aktiv:
            persistent_notification.async_dismiss(self.hass, HINWEIS_ID)
            return
        alter = datetime.now(UTC) - datetime.fromisoformat(aeltestes)
        if alter.days < tage:
            persistent_notification.async_dismiss(self.hass, HINWEIS_ID)
            return
        de = str(self.hass.config.language or "").startswith("de")
        n = self.offen_gesamt()
        text = (
            f"{n} Aufnahmen warten auf Prüfung, die älteste seit {alter.days} Tagen. [Jetzt prüfen](/{PANEL_URL}/pruefen)"
            if de else
            f"{n} recordings are waiting for review, the oldest for {alter.days} days. [Review now](/{PANEL_URL}/pruefen)"
        )
        persistent_notification.async_create(self.hass, text, title=NAME, notification_id=HINWEIS_ID)

    async def _nachts(self, _now: Any = None) -> None:
        if self.partner.aktiv:
            # this studio does not train: the main studio does. A new version from there is read by Home Assistant
            # only when it starts, so restart now (night time) if one waits and that is wanted
            if self.partner.cfg["neustart"] and self.daten.get("nach_neustart"):
                _LOGGER.info("Restarting Home Assistant to read the new version from the main studio")
                await self.hass.services.async_call("homeassistant", "restart")
            return
        try:
            mindestens = max(1, int(self.opt("nachts_min_neu")))
        except (TypeError, ValueError):
            mindestens = int(str(STANDARD_ZENTRALE["nachts_min_neu"]))
        for wort in self.woerter.values():
            if wort.cfg.get("nachts") and wort.neue_seit_letztem_lauf() >= mindestens:
                self.auftrag(wort.id, "nachts")

    # --- Training ---------------------------------------------------------

    def reihe(self) -> list[str]:
        return [wid for wid in self.daten.get("reihe", []) if wid in self.woerter]

    @callback
    def auftrag(self, wid: str, grund: str, sparsam: int = 0, vergleich: dict[str, int] | None = None) -> None:
        """Queue a run. sparsam > 0: resumed after the trainer restarted mid-run, the trainer uses less memory.
        vergleich {a, b}: no training, the trainer tests two stored versions on the same recordings."""
        wort = self.woerter[wid]
        self._abgeholt.pop(wid, None)  # a new request may be taken at once
        extra = {"vergleich": dict(vergleich)} if vergleich else {}
        wort.speicher.daten["auftrag"] = {"grund": grund, "zeit": jetzt(), **({"sparsam": sparsam} if sparsam else {}),
                                          **extra}
        if wort.speicher.daten["training"].get("phase") in ("bereit", "fertig", "fehler", None):
            wort.speicher.daten["training"] = {"phase": "wartet", "grund": grund, "seit": jetzt(),
                                               **({"neustarts": sparsam} if sparsam else {}), **extra}
        if wid not in self.daten["reihe"]:
            self.daten["reihe"].append(wid)
        self.hass.async_add_executor_job(wort.speicher.speichern)
        self.speichern_spaeter()
        self.geaendert()

    @callback
    def abbrechen(self, wid: str) -> None:
        wort = self.woerter[wid]
        wort.speicher.daten["auftrag"] = None
        if wid in self.daten["reihe"]:
            self.daten["reihe"].remove(wid)
        if wort.speicher.daten["training"].get("phase") in LAEUFT:
            # only the trainer running it is told (another one asking meanwhile must not take the message away)
            self.daten.setdefault("abbrechen_bei", {})[wid] = wort.speicher.daten["training"].get("trainer")
        wort.speicher.daten["training"] = {"phase": "bereit"}
        self.hass.async_add_executor_job(wort.speicher.speichern)
        self.speichern_spaeter()
        self.geaendert()

    def abbruch_fuer(self, tid: str) -> str | None:
        """A cancelled run for this trainer to stop, once."""
        offen = self.daten.get("abbrechen_bei") or {}
        for wid, von in list(offen.items()):
            if von in (tid, None, TRAINER_OHNE_ID):
                offen.pop(wid)
                return str(wid)
        return None

    def naechster_auftrag(self, tid: str = TRAINER_OHNE_ID) -> Wort | None:
        """Next queued run for this trainer (None if another trainer should take it). A run just handed out is held
        back briefly, so a second trainer never takes it too."""
        if tid not in self.trainer:
            self.trainer_sehen(tid)
        reihe = self.reihe()
        if not reihe or self.ziel_trainer(self.woerter[reihe[0]]) != tid:
            return None
        frist = time.monotonic() - ABGEHOLT_SPERRE_S
        for wid in reihe:
            if wid not in self._abgeholt or self._abgeholt[wid] < frist:
                self._abgeholt[wid] = time.monotonic()
                return self.woerter[wid]
        return None

    def bild_tag(self, info: dict[str, Any] | None = None) -> str | None:
        """Image tag a Docker trainer would fetch on restart, None if it needs none (app, already current)."""
        info = self.trainer_info if info is None else info
        if info.get("art") != "docker" or not info.get("version") or info["version"] == TRAINER_VERSION:
            return None
        return TRAINER_VERSION + ("-gpu" if (info.get("beschleuniger") or {}).get("bild") == "gpu" else "")

    def bild_bereit(self, info: dict[str, Any] | None = None) -> bool | None:
        """True/False once known whether the trainer image of this version is on ghcr.io, None if unknown.
        Checks again every 5 minutes in the background while it is not there yet."""
        tag = self.bild_tag(info)
        if tag is None:
            return None
        bereit, zeit = self._bild.get(tag, (None, 0.0))
        if not bereit and time.monotonic() - zeit > BILD_PRUEFEN_S:
            self._bild[tag] = (bereit, time.monotonic())
            self.hass.async_create_task(self._bild_pruefen(tag))
        return bereit

    def aktualisieren_fuer(self, tid: str) -> str | None:
        """Image tag a Docker trainer with access to the engine should update itself to, once it is published."""
        info = (self.trainer.get(tid) or {}).get("info") or {}
        tag = self.bild_tag(info) if info.get("selbst_update") else None
        return tag if tag and self.bild_bereit(info) else None

    async def _bild_pruefen(self, tag: str) -> None:
        from aiohttp import ClientTimeout
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        sitzung, warten = async_get_clientsession(self.hass), ClientTimeout(total=20)
        try:
            async with sitzung.get(BILD_TOKEN, timeout=warten) as antwort:
                token = (await antwort.json())["token"]
            async with sitzung.head(f"{BILD_MANIFEST}/{tag}", timeout=warten, headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                          "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
            }) as antwort:
                bereit = antwort.status == 200
        except Exception as err:
            _LOGGER.debug("Trainer image check failed: %s", err)
            return
        self._bild[tag] = (bereit, time.monotonic())
        if bereit:
            self.geaendert()

    @callback
    def trainer_meldet(self, status: dict[str, Any], tid: str = TRAINER_OHNE_ID) -> None:
        status = pruefung.status(status)  # known keys only, each with its type
        t = self.trainer_sehen(tid)
        if isinstance(status.get("info"), dict):
            alt = t["info"]
            t["info"] = status["info"]
            if any(alt.get(k) != status["info"].get(k) for k in ("version", "tempo", "name", "prozessor")):
                self.speichern_spaeter()
        if status.get("neustart"):
            # Back after a restart from the studio. A Docker trainer often comes back first with its old container
            # (Docker starts it right away) and is replaced by the new image a moment later: keep waiting for that
            # while the new image is published, so the studio does not show the old version as the result.
            info = t["info"] if isinstance(t.get("info"), dict) else {}
            z = self.neustart_zustand(tid)
            if not (z and not z["zu_lange"] and self.bild_tag(info) and self.bild_bereit(info)):
                self._neustart.pop(tid, None)
            # Trainer ist neu gestartet (Absturz, Speicher voll, Update): seine Laeufe, die noch als aktiv gelten,
            # sind verloren (die eines anderen Trainers laufen weiter)
            for anderes in self.laeuft_bei(tid):
                self._lauf_verloren(anderes)
        wid = status.get("wort_id")
        wort = self.woerter.get(str(wid)) if wid else None
        if wort is None:
            self.geaendert()
            return
        if isinstance(status.get("live"), dict):
            wort.live = _live_pruefen(status["live"])
            if "phase" not in status:  # only details (end of a run): no change of the stored state
                self.geaendert()
                return
        alt = wort.speicher.daten["training"]
        neu = {**{k: v for k, v in status.items() if k not in ("info", "wort_id", "live")}, "aktualisiert": jetzt()}
        if neu.get("phase") in LAEUFT:
            neu["trainer"] = tid
            # Auftrag ist angenommen: aus der Reihe nehmen
            if alt.get("phase") not in LAEUFT:
                neu.setdefault("start", jetzt())
            wort.speicher.daten["auftrag"] = None
            if wort.id in self.daten["reihe"]:
                self.daten["reihe"].remove(wort.id)
                self.speichern_spaeter()
        if neu.get("phase") and neu.get("phase") != alt.get("phase"):
            neu.setdefault("seit", jetzt())
            if neu["phase"] == "fehler":
                wort.speicher.daten["laeufe"].append({
                    "start": alt.get("start"), "ende": jetzt(), "ergebnis": "fehler",
                    "hinweis": neu.get("schritt") or neu.get("hinweis"),
                    **({"vergleich": alt["vergleich"]} if alt.get("vergleich") else {}),
                })
            wort.speicher.daten["training"] = {**alt, **neu}
            self.hass.async_add_executor_job(wort.speicher.speichern)
        else:
            wort.speicher.daten["training"] = {**alt, **neu}
            wort.speicher.stand += 1
        self.geaendert()

    async def ergebnis(self, wort: Wort, tflite: bytes, bericht: dict[str, Any],
                       tid: str = TRAINER_OHNE_ID) -> dict[str, Any]:
        """Neue Version vom Trainer: ablegen, Lauf merken, wenn besser einspielen."""
        sp = wort.speicher
        bericht = pruefung.sauber(bericht) if isinstance(bericht, dict) else {}
        if bericht.get("alt") and sp.daten.get("aktiv"):
            bericht["alt_nr"] = sp.daten["aktiv"]  # the trainer compared with the version on the devices
        try:
            fehlt = fehlende_bausteine(tflite)
        except KeinModell:
            fehlt = []  # not readable here; the trainer API already checked the TFLite header
        if fehlt:
            # a model the devices cannot run is kept for the record, but never counts as better (an older
            # trainer built averaged models with a MUL the TECHO5 firmware does not have)
            bericht = {**bericht, "besser": False, "laeuft_nicht": fehlt}
        eintrag = await self.hass.async_add_executor_job(sp.version_neu, tflite, bericht)
        besser = bool(bericht.get("besser"))
        gleich = not besser and (bericht.get("vergleich") or {}).get("urteil") == "gleich"
        lauf = {
            "start": sp.daten["training"].get("start") or bericht.get("start"),
            "ende": jetzt(),
            "version": eintrag["nr"],
            "ergebnis": "laeuft_nicht" if fehlt else "besser" if besser else "gleich" if gleich else "nicht_besser",
            "bewertet": bericht.get("bewertet_genutzt", sp.statistik()["bewertet"]),
            "neu": bericht.get("neu"),
            "alt": bericht.get("alt"),
            "dauer_min": bericht.get("dauer_min"),
            "training_min": bericht.get("training_min"),
            "kandidaten": (bericht.get("kandidaten") or {}).get("anzahl") or 1,
            "geraet": bericht.get("geraet") or "cpu",
            "geraet_rueckfall": bool(bericht.get("geraet_rueckfall")),
            "trainer": tid,
        }
        heime = sp.statistik().get("heime") or {}
        if heime:  # where the reviewed recordings of this run came from (this home and satellite studios)
            lauf["heime"] = {h: x["bewertet"] for h, x in heime.items()}
        info = (self.trainer.get(tid) or {}).get("info") or {}
        if info.get("tempo"):
            lauf["tempo"] = info["tempo"]  # to scale this run for other trainers later
        lauf["trainer_name"] = trainer_name(info)
        eintrag["status"] = "geprueft" if besser else "verworfen"
        sp.daten["laeufe"].append(lauf)
        sp.daten["training"] = {"phase": "fertig", "seit": jetzt(), "version": eintrag["nr"], "besser": besser,
                                "gleich": gleich}
        sp.daten["auftrag"] = None
        await self.hass.async_add_executor_job(sp.speichern)
        if besser and wort.cfg.get("automatisch_einspielen"):
            await self.einspielen(wort, eintrag["nr"])
            lauf["ergebnis"] = "eingespielt"
            await self.hass.async_add_executor_job(sp.speichern)
        self.geaendert()
        return eintrag

    # --- Fairer Vergleich zweier Versionen ---------------------------------

    def kann_vergleichen(self, tid: str | None = None) -> bool:
        """A trainer (this one, else any online one) is new enough to compare two stored versions."""
        ids = [tid] if tid else [t for t in self.trainer if self.ist_online(t)]
        return any(version_ab(((self.trainer.get(t) or {}).get("info") or {}).get("version"), VERGLEICH_AB)
                   for t in ids)

    async def vergleich_starten(self, wort: Wort, a: int, b: int) -> None:
        """Queue a fair comparison: the trainer tests both versions on exactly the same recordings."""
        if a == b:
            raise ValueError("gleiche_version")
        for nr in (a, b):
            if wort.speicher.version(nr) is None or not await self.hass.async_add_executor_job(
                    os.path.isfile, wort.speicher.modell_datei(nr)):
                raise ValueError("version_fehlt")
        if wort.speicher.daten["training"].get("phase") in (*LAEUFT, "wartet"):
            raise ValueError("laeuft_schon")
        if not self.kann_vergleichen():
            raise ValueError("trainer_zu_alt")
        self.auftrag(wort.id, "vergleich", vergleich={"a": a, "b": b})

    async def vergleich_ergebnis(self, wort: Wort, bericht: dict[str, Any]) -> dict[str, Any]:
        """Result of a fair comparison: kept with the word (the newest VERGLEICHE_MAX), the word is free again."""
        sp = wort.speicher
        bericht = pruefung.sauber(bericht)
        a, b = int(bericht["a"]), int(bericht["b"])
        eintrag = {
            "a": a, "b": b, "zeit": jetzt(),
            **{k: bericht.get(k) for k in ("neu", "alt", "vergleich", "cutoff", "test_quelle", "test_positiv",
                                           "test_negativ", "test_stunden", "test_stunden_geraeusch", "dauer_min")},
        }
        liste = [v for v in sp.daten.get("vergleiche") or [] if {v.get("a"), v.get("b")} != {a, b}]
        sp.daten["vergleiche"] = [*liste, eintrag][-VERGLEICHE_MAX:]
        if sp.daten["training"].get("vergleich"):
            sp.daten["training"] = {"phase": "bereit", "vergleich_fertig": {"a": a, "b": b}, "seit": jetzt()}
        sp.daten["auftrag"] = None
        await self.hass.async_add_executor_job(sp.speichern)
        self.geaendert()
        return eintrag

    # --- Einspielen -------------------------------------------------------

    async def einspielen(self, wort: Wort, nr: int, cutoff: float | None = None) -> None:
        """Version an den Geraeten des Worts einspielen, ohne HA neu zu starten."""
        version = wort.speicher.version(nr)
        if version is None:
            raise ValueError("version_fehlt")
        if await self.hass.async_add_executor_job(wort.speicher.laeuft_nicht, nr):
            raise ValueError("modell_laeuft_nicht")
        if cutoff is None:
            cutoff = float((version.get("bericht") or {}).get("cutoff") or 0.97)
        ziel = self.hass.config.path("custom_wake_words")
        await self.hass.async_add_executor_job(
            wort.speicher.einspielen_dateien, nr, ziel, wort.modell_id, wort.anzeige, cutoff, wort.sprache
        )
        # ESPHome reads the folder custom_wake_words when Home Assistant starts. A new version reaches the
        # devices after the next restart; a repair message offers it with one tap, afterwards the word is
        # selected on its slots by itself.
        warten = self.daten.setdefault("nach_neustart", [])
        if wort.id not in warten:
            warten.append(wort.id)
        await self.hass.async_add_executor_job(self.speichern)
        self.neustart_meldung()
        self.geaendert()

    @callback
    def neustart_meldung(self) -> None:
        """Repair message 'restart to roll out' while versions are waiting for a restart."""
        namen = [self.woerter[w].wort for w in self.daten.get("nach_neustart", []) if w in self.woerter]
        if namen:
            ir.async_create_issue(
                self.hass, DOMAIN, NEUSTART_MELDUNG, is_fixable=True, severity=ir.IssueSeverity.WARNING,
                translation_key=NEUSTART_MELDUNG, translation_placeholders={"words": ", ".join(namen)},
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, NEUSTART_MELDUNG)

    async def nach_neustart(self, _now: Any = None) -> None:
        """After a restart of Home Assistant: select the rolled out words on their devices."""
        for wid in list(self.daten.get("nach_neustart", [])):
            if wid in self.woerter:
                wort = self.woerter[wid]
                await self.auswaehlen(wort)
                wort.speicher.daten["aktiv_seit"] = jetzt()
                wort.speicher.einspielung_jetzt()
                schwelle = wort.speicher.aktive_schwelle()
                if wort.cfg.get("schwelle_automatisch") and schwelle is not None:
                    await self._schwelle_auto(wort, schwelle, "test")
                await self.hass.async_add_executor_job(wort.speicher.speichern)
        self.daten["nach_neustart"] = []
        await self.hass.async_add_executor_job(self.speichern)
        self.neustart_meldung()
        self.geaendert()

    async def auswaehlen(self, wort: Wort) -> list[str]:
        """Das Wort an seinen Plaetzen in der Auswahl "Aktivierungswort" setzen."""
        gesetzt = []
        for knoten, platz in wort.geraete.items():
            ent = self.wortwahl_entitaet(knoten, platz)
            s = self.hass.states.get(ent) if ent else None
            if ent is None or s is None or wort.anzeige not in (s.attributes.get("options") or []):
                continue
            if s.state != wort.anzeige:
                await self.hass.services.async_call(
                    "select", "select_option", {"entity_id": ent, "option": wort.anzeige}, blocking=True
                )
            gesetzt.append(ent)
        return gesetzt

    async def schwelle_setzen(self, wort: Wort, wert: float) -> list[str]:
        ziele = [e for k, p in wort.geraete.items() if (e := self.schwelle_entitaet(k, p))]
        if ziele:
            await self.hass.services.async_call(
                "number", "set_value", {"entity_id": ziele, "value": round(wert, 2)}, blocking=True
            )
        return ziele

    async def schwelle_von_hand(self, wort: Wort, wert: float) -> list[str]:
        """Your own threshold from the quality page. It stays: the automatic adjustment is switched off for this
        word (switch it on again to let it follow your answers)."""
        if not SCHWELLE_MIN <= wert <= SCHWELLE_MAX:
            raise ValueError("schwelle_bereich")
        ziele = await self.schwelle_setzen(wort, wert)
        wort.speicher.daten["schwelle_hand"] = {"wert": round(wert, 2), "zeit": jetzt()}
        await self.hass.async_add_executor_job(wort.speicher.speichern)
        if wort.cfg.get("schwelle_automatisch"):
            await self.wort_aendern(wort.id, {"schwelle_automatisch": False})
        self.geaendert()
        return ziele

    async def _schwelle_auto(self, wort: Wort, wert: float, quelle: str) -> None:
        """Set the threshold on the word's devices by itself and remember why (shown on the quality page)."""
        wert = round(min(SCHWELLE_MAX, wert), 2)
        if await self.schwelle_setzen(wort, wert):
            wort.speicher.daten["schwelle_auto"] = {"wert": wert, "zeit": jetzt(), "quelle": quelle}

    async def schwelle_pruefen(self) -> None:
        """Follow your answers: once enough device recordings of the active version are reviewed,
        move the threshold to the value that fits them best (never far below the tested value)."""
        for wort in list(self.woerter.values()):
            if not wort.cfg.get("schwelle_automatisch") or not wort.geraete:
                continue
            statistik = await self.hass.async_add_executor_job(wort.speicher.statistik)
            vorschlag, getestet = statistik.get("schwelle_vorschlag"), wort.speicher.aktive_schwelle()
            if vorschlag is None:
                continue
            ziel = round(min(SCHWELLE_MAX, max(vorschlag, (getestet or 0) - SCHWELLE_SPIELRAUM)), 2)
            jetzt_werte = self.schwellen_jetzt(wort).values()
            if jetzt_werte and all(abs(x - ziel) < 0.005 for x in jetzt_werte):
                continue
            await self._schwelle_auto(wort, ziel, "antworten")
            await self.hass.async_add_executor_job(wort.speicher.speichern)
            self.geaendert()

    def schwellen_jetzt(self, wort: Wort) -> dict[str, float]:
        namen = self.geraete()
        werte: dict[str, float] = {}
        for knoten, platz in wort.geraete.items():
            ent = self.schwelle_entitaet(knoten, platz)
            s = self.hass.states.get(ent) if ent else None
            try:
                if s:
                    werte[namen.get(knoten, knoten)] = float(s.state)
            except ValueError:
                pass
        return werte

    async def einstellungen_setzen(self, neu: dict[str, Any]) -> None:
        geprueft = pruefung.zentrale(neu)  # raises before anything is stored
        self.daten.setdefault("einstellungen", {}).update(geprueft)
        if "uhrzeit" in geprueft:
            self.nachts_planen()
        await self.hass.async_add_executor_job(self.speichern)
        self.erinnern()
        self.geaendert()
