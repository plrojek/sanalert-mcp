"""The rules of SanAlert's API contract for one place, in plain Python (no Home Assistant import), so
they can be tested alone. The level comes from the state's cells, never recomputed here (rule 3);
blind is not calm (rule 2); the official layer is told apart and never changes a level (rule 4).
The words are the website's (web/src/lib/text.ts): change them together."""
from __future__ import annotations

import datetime as dt
import math
import re
from zoneinfo import ZoneInfo

WARSAW = ZoneInfo("Europe/Warsaw")
MAX_AGE_S = 60                          # rule 2: older than this by our clock is no data
LEVELS = ("quiet", "activity", "approaching", "near")
HEALTH = ("ok", "degraded", "unknown")
# The sensor's states: the four levels, rule 2's "no data", and a place outside Poland's grid.
STATES = (*LEVELS, "no_data", "out_of_range")
LANGUAGES = ("pl", "en", "uk")


def cell_id(lat: float, lon: float) -> str:
    """The contract's grid, exactly: the epsilon is part of it (50.9 / 0.1 is 508.999… in doubles)."""
    return f"{math.floor(lat * 10 + 1e-9)}:{math.floor(lon * 20 / 3 + 1e-9)}"


def _parse(ts: str | None) -> dt.datetime | None:
    try:
        at = dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) if isinstance(ts, str) and ts else None
    except ValueError:
        return None
    return at.replace(tzinfo=dt.timezone.utc) if at and at.tzinfo is None else at


def age_s(state: dict, now: dt.datetime) -> float | None:
    at = _parse(state.get("generated_at"))
    return (now - at).total_seconds() if at else None


CELL = re.compile(r"(?:0|-?[1-9][0-9]*):(?:0|-?[1-9][0-9]*)")


def readable(state: dict | None) -> bool:
    """Whether the document has what the rules stand on: the version, a time, `levels_valid`, a health word
    of the contract, and a map whose every listed cell has a level we know. Only in such a map is a cell
    that is not listed quiet (rule 3); any other document says nothing, as on the website
    (web/src/lib/accept.ts) and in the apps. Until 30.12.2026 one with no `cells` read as quiet here."""
    if not isinstance(state, dict) or type(state.get("v")) is not int or state["v"] != 1:
        return False
    if not _parse(state.get("generated_at")):
        return False
    health, cells = state.get("health"), state.get("cells")
    return (isinstance(state.get("levels_valid"), bool) and isinstance(health, dict) and health.get("status") in HEALTH
            and isinstance(cells, dict) and all(isinstance(k, str) and CELL.fullmatch(k)
                                               and isinstance(c, dict) and c.get("level") in LEVELS
                                               for k, c in cells.items()))


def levels_valid(state: dict | None) -> bool:
    return readable(state) and state["levels_valid"] and state["health"]["status"] != "unknown"


def level(state: dict | None, cell: str, in_poland: bool, now: dt.datetime) -> str:
    """The place's level, or "no_data" whenever rule 2 says so, or "out_of_range" outside Poland."""
    if not in_poland:
        return "out_of_range"
    if not levels_valid(state):
        return "no_data"
    if age_s(state, now) > MAX_AGE_S:
        return "no_data"
    return state["cells"].get(cell, {}).get("level", "quiet")


def degraded(state: dict | None) -> bool:
    return readable(state) and state["health"]["status"] == "degraded"


def official_available(state: dict | None, now: dt.datetime) -> bool:
    """Whether the official layer can be told at all: a document no older than rule 2's 60 s, with its
    list of messages, and RCB's and RSO's feeds both readable. Without it "no message" would be a
    guess, not a fact."""
    if not readable(state) or not isinstance(state.get("official"), list):
        return False
    sources = state["health"].get("sources")
    return (age_s(state, now) <= MAX_AGE_S and isinstance(sources, dict)
            and all(isinstance(sources.get(n), dict) and sources[n].get("status") in ("ok", "degraded")
                    for n in ("rcb", "rso"))
            and all(_readable_message(it) for it in state["official"]))


VOIVODESHIPS = frozenset("""
    dolnoslaskie kujawsko-pomorskie lodzkie lubelskie lubuskie malopolskie mazowieckie opolskie
    podkarpackie podlaskie pomorskie slaskie swietokrzyskie warminsko-mazurskie wielkopolskie zachodniopomorskie
""".split())


def _sending_time(value) -> bool:
    # A bare date would acquire midnight UTC and could end the alert twelve hours too soon.
    return (isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                                                   r"(?:[.][0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})", value) is not None
            and _parse(value) is not None)


def _readable_message(it: dict) -> bool:
    if (not isinstance(it, dict) or not isinstance(it.get("source"), str) or not it["source"].strip()
            or not isinstance(it.get("class"), str) or not it["class"].strip()
            or not isinstance(it.get("cancelled", False), bool)):
        return False
    regions = it.get("regions_in_force")
    if regions is None:
        regions = it.get("regions")
    if not isinstance(regions, list) or not all(isinstance(r, str) and r in VOIVODESHIPS for r in regions):
        return False
    if it.get("cancelled") or it["class"] in ("exercise", "cancellation"):
        return True
    if not regions:
        return False
    if it["source"] != "rcb":
        return True
    updates = it.get("updates", [])
    if not isinstance(updates, list) or not all(isinstance(u, dict) and isinstance(u.get("ended"), bool)
                                               for u in updates):
        return False
    times = [it.get("first_seen"), *(u.get("seen") for u in updates if not u["ended"])]
    if any(t is not None for t in times):
        return all(t is None or _sending_time(t) for t in times)
    try:
        return dt.date.fromisoformat(it["date"]).isoformat() == it["date"]
    except (KeyError, TypeError, ValueError):
        return False


RCB_STANDS = dt.timedelta(hours=12)


def in_force(it: dict, now: dt.datetime) -> bool:
    """Rule 4's "current": not cancelled, not an exercise or a cancellation; an RSO message while the
    server publishes it; an RCB alert until its end, and at most 12 hours after the latest sending we
    saw. It used to be its date only: the alert of 24.09 at 22:01 went off at midnight, its end came
    at 05:40. The same rule as SanAlert's website and apps."""
    if it.get("cancelled") or it.get("class") in ("exercise", "cancellation"):
        return False
    return it.get("source") != "rcb" or _rcb_stands(it, now)


def _rcb_stands(it: dict, now: dt.datetime) -> bool:
    """From its latest sending: the first, or sent again (an update that is not an end). With no time
    of ours for any, the day it is dated, as before."""
    updates = [u for u in it.get("updates") or [] if isinstance(u, dict)]
    times = [it.get("first_seen"), *(u.get("seen") for u in updates if not u.get("ended"))]
    sent = [at for at in map(_parse, times) if at]
    if not sent:
        return it.get("date") == now.astimezone(WARSAW).date().isoformat()
    return now < max(sent) + RCB_STANDS


def area(it: dict) -> list[str]:
    """Where a current message stands: for an RCB alert whose end went to part of its area, only the
    rest (24.09, 07:05: the end went to lubelskie, podkarpackie stood)."""
    rest = it.get("regions_in_force")
    return rest if isinstance(rest, list) else it.get("regions") or []


def current_official(state: dict | None, voivodeship: str | None, now: dt.datetime, full: bool = False) -> list[dict]:
    """Official messages in force for the voivodeship (rule 4, `in_force` and `area`). A message
    narrowed to powiats still counts for its whole voivodeship here: this says "for the voivodeship",
    never "for you". `full` adds what the remote MCP server gives for a message (its class, text,
    voivodeships in force and powiats): the local MCP server asks for it; Home Assistant keeps its
    attributes small."""
    if not state or not voivodeship:
        return []
    out = []
    for it in state.get("official") or []:
        if not isinstance(it, dict) or not in_force(it, now) or voivodeship not in area(it):
            continue
        m = {"source": it.get("source"), "tier": TIER.get(it.get("class")), "title": it.get("title"),
             "url": it.get("url"), "first_seen": it.get("first_seen")}
        if full:
            m.update({"class": it.get("class"), "text": it.get("text"), "regions_in_force": area(it),
                      "powiats": it.get("powiats") or []})
        out.append(m)
    return out


# RCB's three messages about the war across the eastern border (rule 4): a tier, never a level.
TIER = {"precaution": 1, "heightened": 2, "shelter": 3}


def t(lang: str, pl: str, en: str, uk: str) -> str:
    return en if lang == "en" else uk if lang == "uk" else pl


LEVEL_NAME = {
    "quiet": ("Spokój", "Quiet", "Спокій"), "activity": ("Aktywność", "Activity", "Активність"),
    "approaching": ("Zbliża się", "Approaching", "Наближається"), "near": ("Blisko", "Near", "Близько"),
    "no_data": ("Brak danych", "No data", "Немає даних"),
    "out_of_range": ("Poza zasięgiem", "Out of range", "Поза зоною"),
}
KIND = {
    "drone": ("Dron", "Drone", "Дрон"), "recon": ("Dron rozpoznawczy", "Reconnaissance drone", "Розвідувальний дрон"),
    "cruise_missile": ("Pocisk manewrujący", "Cruise missile", "Крилата ракета"),
    "ballistic": ("Pocisk balistyczny", "Ballistic missile", "Балістична ракета"),
}
KIND_MANY = {
    "drone": ("drony", "drones", "дрони"), "recon": ("drony rozpoznawcze", "reconnaissance drones", "розвідувальні дрони"),
    "cruise_missile": ("pociski manewrujące", "cruise missiles", "крилаті ракети"),
    "ballistic": ("pociski balistyczne", "ballistic missiles", "балістичні ракети"),
}
THREAT = {
    "drone": ("zagrożenie dronami", "drone threat", "загроза від дронів"),
    "missile": ("zagrożenie rakietowe", "missile threat", "ракетна загроза"),
    "ballistic": ("zagrożenie balistyczne", "ballistic threat", "загроза від балістичних ракет"),
    "aviation": ("zagrożenie z powietrza", "threat from aircraft", "авіаційна загроза"),
    "glide_bomb": ("zagrożenie bombami kierowanymi", "guided bomb threat", "загроза від керованих авіабомб"),
}
# Polish adjective, English name, Ukrainian adjective (text.ts OBLAST).
OBLAST = {
    "cherkasy": ("czerkaski", "Cherkasy", "Черкаська"), "chernihiv": ("czernihowski", "Chernihiv", "Чернігівська"),
    "chernivtsi": ("czerniowiecki", "Chernivtsi", "Чернівецька"), "dnipropetrovsk": ("dniepropetrowski", "Dnipropetrovsk", "Дніпропетровська"),
    "donetsk": ("doniecki", "Donetsk", "Донецька"), "ivano-frankivsk": ("iwanofrankiwski", "Ivano-Frankivsk", "Івано-Франківська"),
    "kharkiv": ("charkowski", "Kharkiv", "Харківська"), "kherson": ("chersoński", "Kherson", "Херсонська"),
    "khmelnytskyi": ("chmielnicki", "Khmelnytskyi", "Хмельницька"), "kirovohrad": ("kirowohradzki", "Kirovohrad", "Кіровоградська"),
    "kyiv": ("kijowski", "Kyiv", "Київська"), "luhansk": ("ługański", "Luhansk", "Луганська"), "lviv": ("lwowski", "Lviv", "Львівська"),
    "mykolaiv": ("mikołajowski", "Mykolaiv", "Миколаївська"), "odesa": ("odeski", "Odesa", "Одеська"), "poltava": ("połtawski", "Poltava", "Полтавська"),
    "rivne": ("rówieński", "Rivne", "Рівненська"), "sumy": ("sumski", "Sumy", "Сумська"), "ternopil": ("tarnopolski", "Ternopil", "Тернопільська"),
    "vinnytsia": ("winnicki", "Vinnytsia", "Вінницька"), "volyn": ("wołyński", "Volyn", "Волинська"), "zakarpattia": ("zakarpacki", "Zakarpattia", "Закарпатська"),
    "zaporizhzhia": ("zaporoski", "Zaporizhzhia", "Запорізька"), "zhytomyr": ("żytomierski", "Zhytomyr", "Житомирська"),
}
# Places, not oblasts: nominative, locative, genitive (Polish), English, nominative, locative, genitive (Ukrainian).
OBLAST_PLACE = {
    "kyiv-city": ("Kijów", "w Kijowie", "Kijowa", "Kyiv", "Київ", "у Києві", "Києва"),
    "crimea": ("Krym", "na Krymie", "Krymu", "Crimea", "Крим", "у Криму", "Криму"),
    "sevastopol": ("Sewastopol", "w Sewastopolu", "Sewastopola", "Sevastopol", "Севастополь", "у Севастополі", "Севастополя"),
}


def oblast(lang: str, oid: str | None, form: str = "nom") -> str:
    place, known = OBLAST_PLACE.get(oid or ""), OBLAST.get(oid or "")
    i = {"nom": 0, "loc": 1, "gen": 2}[form]
    if lang == "en":
        name = place[3] if place else f"{known[1]} oblast" if known else "Ukraine"
        return f"in {name}" if form == "loc" else name
    if lang == "uk":
        if place:
            return place[4 + i]
        if not known:
            return ("Україна", "в Україні", "України")[i]
        stem = known[2][:-1]
        if form == "nom":
            return f"{known[2]} область"
        if form == "loc":
            word = f"{stem}ій області"
            return ("в " if word[0].upper() in "АЕЄИІЇОУЮЯ" else "у ") + word
        return f"{stem}ої області"
    if place:
        return place[i]
    if not known:
        return ("Ukraina", "w Ukrainie", "Ukrainy")[i]
    return (f"obwód {known[0]}", f"w obwodzie {known[0]}m", f"obwodu {known[0]}ego")[i]


def _whole_uk(oid: str | None) -> str:
    return f"{'всього' if oid in OBLAST_PLACE else 'всієї'} {oblast('uk', oid, 'gen')}"


def _pick(table: dict, key: str | None, lang: str, fallback: tuple[str, str, str]) -> str:
    return t(lang, *table.get(key or "", fallback))


def explain(lang: str, state_level: str, drivers: list[dict]) -> str:
    """The same sentence the website shows under the level (text.ts `explain`)."""
    if state_level == "no_data":
        return t(lang, "Nie mamy teraz danych o obiektach w powietrzu. To nie znaczy, że jest spokojnie.",
                 "We have no data about objects in the air right now. That does not mean it is quiet.",
                 "Зараз у нас немає даних про об’єкти в повітрі. Це не означає, що спокійно.")
    if state_level == "out_of_range":
        return t(lang, "SanAlert liczy poziomy tylko dla Polski.", "SanAlert works out levels for Poland only.",
                 "SanAlert визначає рівні лише для Польщі.")
    if state_level == "quiet":
        return t(lang, "Nic z tego, co śledzimy, nie zmierza w stronę Twojego miejsca.", "Nothing we track is heading for your place.",
                 "Ніщо з того, що ми відстежуємо, не прямує до вашого місця.")
    d = drivers[0] if drivers else None
    if not d:
        return ""
    kind = _pick(KIND, d.get("kind"), lang, ("Nieznany obiekt", "Unknown object", "Невідомий об’єкт"))
    km, eta = d.get("km"), d.get("eta_min")
    code = d.get("code")
    if code == "object_near":
        return t(lang, f"{kind} jest blisko, około {km} km stąd.", f"{kind} is near, about {km} km from here.",
                 f"{kind} близько, приблизно за {km} км звідси.")
    if code == "object_toward":
        return t(lang, f"{kind} leci w tę stronę: około {eta} min, {km} km.", f"{kind} is heading this way: about {eta} min, {km} km.",
                 f"{kind} летить у цей бік: приблизно {eta} хв, {km} км.")
    if code == "object_nearby":
        # API 0.20: `course_known` false is an object with no course at all, never "not this way";
        # absent (an older API) keeps the old sentence.
        if d.get("course_known") is False:
            return t(lang, f"{kind} w odległości około {km} km, kierunek nieznany.", f"{kind} about {km} km away, direction unknown.",
                     f"{kind} приблизно за {km} км, напрямок невідомий.")
        return t(lang, f"{kind} w odległości około {km} km, nie leci w tę stronę.", f"{kind} about {km} km away, not heading this way.",
                 f"{kind} приблизно за {km} км, не летить у цей бік.")
    if code == "track_lost":
        # A track that was heading here vanished from the feed (API 0.20): the cell holds for a while.
        at = _parse(d.get("lost_at"))
        if not at:
            return ""
        hm, low = at.astimezone(WARSAW).strftime("%H:%M"), kind.lower()
        return t(lang, f"Źródła straciły ślad obiektu ({low}) o {hm}, około {km} km stąd. Leciał w tę stronę i mógł lecieć dalej.",
                 f"The sources lost track of an object ({low}) at {hm}, about {km} km from here. It was heading this way and may have continued.",
                 f"Джерела втратили слід об’єкта ({low}) о {hm}, приблизно за {km} км звідси. Він летів у цей бік і міг летіти далі.")
    if code == "ua_alarm_adjacent":
        threat = THREAT.get(d.get("threat") or "")
        what = f": {t(lang, *threat)}" if threat else ""
        where = oblast(lang, d.get("oblast"), "loc")
        head = t(lang, f"Alarm {where} za granicą", f"Alarm {where}, across the border", f"Тривога {where}, за кордоном")
        raion = d.get("raion")
        if raion and raion not in ("Kyiv", "Sevastopol"):
            names = d.get("raion_names")
            local = names.get(lang) if isinstance(names, dict) and lang in ("pl", "uk") else None
            name = local or raion
            label = name if raion == "Chornobylska zona" else t(lang, f"rejon {name}", f"{name} raion", f"{name} район")
            head += f", {label}"
        return head + f"{what}."
    if code == "area_warning":
        many = _pick(KIND_MANY, d.get("kind"), lang, ("nieznane obiekty", "unknown objects", "невідомі об’єкти"))
        return t(lang, f"Ostrzeżenie dla całego {oblast(lang, d.get('oblast'), 'gen')}: {many}. Źródło nie zna ich pozycji.",
                 f"Warning for the whole of {oblast(lang, d.get('oblast'), 'gen')}: {many}. The source does not know where they are.",
                 f"Попередження для {_whole_uk(d.get('oblast'))}: {many}. Джерело не знає, де вони.")
    return ""                           # a reason this version does not know: the level alone


def notice(state: dict | None, lang: str) -> str | None:
    n = (state or {}).get("notice") or {}
    return n.get(lang) or n.get("en") or n.get("pl")


def _role(a: dict, lang: str) -> str | None:
    """The entry's role in the reader's language (`roles`, API 0.26.3), else the English `role`."""
    roles = a.get("roles") if isinstance(a.get("roles"), dict) else {}
    return roles.get(lang) or a.get("role")


def attribution(state: dict | None, lang: str = "en") -> str:
    """Rule 1: every source, with its link (NEPTUN's link is a condition of using its data), and its
    role when the state gives one, "name — role", in the reader's language when the state has it:
    the role carries the licence (CC BY 4.0, ODbL, CC BY 3.0 IGO)."""
    items = [a for a in (state or {}).get("attribution") or [] if isinstance(a, dict) and a.get("name")]
    named = ", ".join(f"{a['name']}{' — ' + r if (r := _role(a, lang)) else ''} ({a.get('url')})" for a in items)
    return "SanAlert (sanalert.pl), " + (named or "NEPTUN (https://neptun.in.ua)")


def extra_regions(mapping: object, cell: str, owner: str | None) -> list[str] | None:
    """A missing cell in a verified mapping means no neighbours. A missing mapping is unknown."""
    if not isinstance(mapping, dict) or not isinstance(owner, str) or owner not in VOIVODESHIPS:
        return None
    regions = mapping.get(cell, [])
    if not isinstance(regions, list) or not all(isinstance(v, str) and v != owner and v in VOIVODESHIPS for v in regions):
        return None
    return regions


def summary(state: dict | None, cell: str, voivodeship: str | None, now: dt.datetime, lang: str,
            others: list[str] | None = None) -> dict:
    """Everything the entities show for one place, worked out once per update."""
    in_poland = voivodeship is not None
    lvl = level(state, cell, in_poland, now)
    raised = lvl in ("activity", "approaching", "near")
    info = state["cells"][cell] if raised else {}
    drivers = (info.get("drivers") or []) if raised else []
    first = drivers[0] if drivers else {}
    age = age_s(state, now) if state else None
    available = official_available(state, now)
    return {
        "level": lvl,
        "rank": LEVELS.index(lvl) if lvl in LEVELS else None,
        "level_name": t(lang, *LEVEL_NAME[lvl]),
        "reason": explain(lang, lvl, drivers),
        "reason_code": first.get("code"),
        "kind": first.get("kind"),
        "km": first.get("km"),
        "eta_min": first.get("eta_min"),
        "course_known": first.get("course_known"),
        "lost_at": first.get("lost_at"),
        "oblast": first.get("oblast"),
        "raion": first.get("raion"),
        "threat": first.get("threat"),
        "risk": info.get("risk") if raised else None,
        "confidence": info.get("confidence") if raised else None,
        "degraded": degraded(state),
        "data_age_s": round(age) if age is not None else None,
        "generated_at": (state or {}).get("generated_at"),
        "cell": cell,
        "voivodeship": voivodeship,
        "official_note": t(lang,
            "Te komunikaty są dla województwa, do którego należy kwadrat z Twoim miejscem. Zanim uznasz, że żadnego nie ma, sprawdź też other_voivodeships. null oznacza, że nie wiemy.",
            "These messages are for the voivodeship your place's square belongs to. Before you take it that there are none, check other_voivodeships too. null means we cannot tell.",
            "Ці повідомлення стосуються воєводства, до якого належить квадрат із вашим місцем. Перш ніж вирішити, що повідомлень немає, перевірте також other_voivodeships. null означає, що ми не знаємо."),
        # None, not [], when the official layer cannot be told: an old document is not "no message".
        "official": current_official(state, voivodeship, now) if available else None,
        # Keep the owner’s binary sensor and tier intact. Each extra region has its own messages.
        "other_voivodeships": {v: current_official(state, v, now) for v in others} if available and isinstance(others, list) else None,
        "notice": notice(state, lang),
        "attribution": attribution(state, lang),
    }
