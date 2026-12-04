"""
Scraper for Tusdesafios.com (calendario de carreras de Chile).

The cycling sections (Ciclismo Ruta, Mountain Bike, Enduro/DH, Gravel, Ciclocross) list the
races. Since the December 2026 redesign the list pages are drawn by JavaScript from a JSON API
(/explorar/data?deporte=<section>&page=N), which gives the name, dates, region and distances.
Each race page has structured data (schema.org SportsEvent) with the place, the description and
the organizer's own registration link (offers.url), which is what we use as the registration link.
"""

import json
import re
from typing import Dict, List, Optional

from bs4 import BeautifulSoup
from .base_scraper import BaseScraper, extract_elevation

SECTIONS = [
    ("ciclismo-ruta", "Ruta"),
    ("mountain-bike", "MTB"),
    ("enduro", "Enduro"),
    ("gravel", "Gravel"),
    ("ciclocross", "Ciclocross"),
]
MAX_DESCRIPTION = 500
MAX_PAGES = 30  # 20 races per page; the biggest cycling section has ~35 races
REGISTRATION_LABELS = ("inscripciones", "ver inscripciones", "inscribete", "inscríbete", "sitio oficial")


class TusdesafiosScraper(BaseScraper):
    def __init__(self):
        super().__init__("tusdesafios")
        self.base_url = "https://tusdesafios.com"

    # ------------------------------------------------------------------ main

    def fetch_events(self):
        cards: Dict[str, Dict] = {}
        for slug, discipline in SECTIONS:
            for card in self.fetch_section(slug, discipline):
                known = cards.setdefault(card["href"], card)
                if discipline not in known["disciplines"]:
                    known["disciplines"].append(discipline)  # same race listed in two sections

        events: Dict[str, Dict] = {}
        for ev in self.map_parallel(self.event_from_detail, cards.values()):
            if ev and ev["id"] not in events:
                events[ev["id"]] = ev
        return list(events.values())

    # ------------------------------------------------------------------ list (JSON API)

    def fetch_section(self, slug: str, discipline: str) -> List[Dict]:
        cards: List[Dict] = []
        for page in range(1, MAX_PAGES + 1):
            try:
                res = self.session.get(
                    f"{self.base_url}/explorar/data",
                    params={"deporte": slug, "page": page},
                    headers={"Accept": "application/json"},
                    timeout=20,
                )
                if res.status_code != 200:
                    print(f"[tusdesafios_scraper] HTTP {res.status_code} en /explorar/data?deporte={slug}&page={page}")
                    break
                data = res.json()
            except Exception as e:
                print(f"[tusdesafios_scraper] Error en {slug} página {page}: {e}")
                break
            cards.extend(self.parse_api_events(data, discipline))
            if not data.get("has_more"):
                break
        return cards

    @staticmethod
    def parse_api_events(data: Dict, discipline: str) -> List[Dict]:
        cards = []
        for item in (data or {}).get("events") or []:
            slug = (item.get("slug") or "").strip()
            name = (item.get("name") or "").strip()
            if not slug or not name:
                continue
            sport = item.get("sport") or {}
            cards.append({
                "href": f"/events/{slug}",
                "name": name,
                "sport": sport.get("name") or "",
                "location": item.get("region") or "",
                "tags": [str(t) for t in item.get("tags") or []],
                "date": item.get("date") or "",
                "end": item.get("end") or "",
                "canceled": bool(item.get("canceled")),
                "disciplines": [discipline],
            })
        return cards

    # ------------------------------------------------------------------ detail page

    def event_from_detail(self, card: Dict) -> Optional[Dict]:
        url = f"{self.base_url}{card['href']}"
        try:
            res = self.session.get(url, timeout=20)
            if res.status_code != 200:
                return None
            soup = BeautifulSoup(res.text, "html.parser")
        except Exception as e:
            print(f"[tusdesafios_scraper] Error leyendo {url}: {e}")
            return None
        return self.parse_detail(soup, card, url)

    @staticmethod
    def _event_jsonld(soup) -> Dict:
        for script in soup.find_all("script", type="application/ld+json"):
            try:
                data = json.loads(script.string or "")
            except ValueError:
                continue
            items = data if isinstance(data, list) else [data]
            for item in items:
                # "Event" before the redesign, "SportsEvent" after it
                if isinstance(item, dict) and str(item.get("@type", "")).endswith("Event"):
                    return item
        return {}

    @staticmethod
    def _external(href: str) -> bool:
        return bool(re.match(r"^https?://", href or "", re.IGNORECASE)) and "tusdesafios.com" not in href.lower()

    @classmethod
    def _official_link(cls, soup, data: Optional[Dict] = None) -> str:
        offers = (data or {}).get("offers") or {}
        for offer in offers if isinstance(offers, list) else [offers]:
            href = (offer.get("url") or "").strip() if isinstance(offer, dict) else ""
            if cls._external(href):
                return href
        for a in soup.find_all("a", href=True):
            label = a.get_text(" ", strip=True).lower().rstrip(" →>")
            href = a["href"].strip()
            if (label in REGISTRATION_LABELS or a.get("data-track-kind") == "inscripcion_click") and cls._external(href):
                return href
        return ""

    def parse_detail(self, soup, card: Dict, url: str) -> Optional[Dict]:
        data = self._event_jsonld(soup)
        # Dates come as "2026-10-15T09:00:00Z"; the day is what matters
        start = (data.get("startDate") or card.get("date") or "")[:10]
        end = (data.get("endDate") or card.get("end") or "")[:10] or start
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", start):
            return None  # never invent a date

        title = (data.get("name") or card["name"]).strip()
        if self.is_non_cycling(title):
            return None

        location = data.get("location") or {}
        address = location.get("address") or {}
        place = (location.get("name") or "").strip()
        region_text = " ".join(filter(None, [address.get("addressLocality"), address.get("addressRegion"), card["location"]]))
        if self.is_foreign(f"{place} {region_text}") or (address.get("addressCountry") not in (None, "", "CL")):
            return None
        region_code, _, keep = self.locate(place, region_text)
        if not keep:
            return None

        description = re.sub(r"\s+", " ", data.get("description") or "").strip()
        if len(description) > MAX_DESCRIPTION:
            description = description[:MAX_DESCRIPTION].rsplit(" ", 1)[0] + "…"

        # The page has the whole text; the structured-data description is cut short
        body = soup.select_one(".rc-prose") or soup.select_one(".show2-description")
        full_text = body.get_text(" ", strip=True) if body else data.get("description") or ""

        official = self._official_link(soup, data)
        event = self.build_event(
            elevation_gain_m=extract_elevation(full_text),
            title=title,
            date=start,
            end_date=end,
            place=place,
            region_code=region_code,
            disciplines=card["disciplines"],
            distances=card["tags"],
            url=url,
            registration_url=official or url,
            description=description or f"{title}. {card['sport']}.",
        )
        if card.get("canceled") or str(data.get("eventStatus", "")).endswith("EventCancelled"):
            event["status"] = "cancelled"
        return event
