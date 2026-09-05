"""
Itinerary Planner — วางแผนเส้นทางเดินทางแบบครอบคลุมทุกสถานการณ์

รับ "คำขอเดินทาง" (ต้นทาง → จุดหมายหนึ่งหรือหลายจุด, วันที่, จำนวนคน, ความชอบ)
แล้วคำนวณออกมาเป็นโครงสร้างที่สมบูรณ์:

    stops     : จุดแวะทั้งหมดตามลำดับ (บ้าน → เมือง 1 → เมือง 2 → ... → บ้าน)
    legs      : ช่วงการเดินทางระหว่างจุด พร้อมยานพาหนะที่เหมาะสม (เครื่องบิน/รถ/รถไฟ/รถบัส/เรือ)
    stays     : ที่พักที่ต้องมี — เกิดจากคืนที่ค้างจริงในแต่ละจุด (ไปเช้าเย็นกลับ = ไม่มีที่พัก)
    transfers : รถรับส่งภายในเมือง (สนามบิน/สถานี/ท่าเรือ ⇄ ที่พัก)

รองรับ:
  • เที่ยวเดียว (one-way) และ ไป-กลับ (round-trip)
  • ในประเทศ และ ต่างประเทศ (ข้ามพรมแดน / ข้ามทะเล)
  • จุดหมายมากกว่า 1 (multi-city) + จำนวนคืนต่อเมืองแยกกัน
  • ที่พักมากกว่า 1 (หนึ่งที่พักต่อหนึ่งช่วงพัก)
  • ยานพาหนะมากกว่า 1 ต่อทริป และหลายโหมดต่อหนึ่งช่วง (เช่น บิน + เรือ ไปเกาะ)

โมดูลนี้ไม่เรียก API เอง — ผู้เรียกส่ง callback เข้ามา (geo_resolver / route_probe)
ทำให้เทสต์ได้และทำงานต่อได้แม้ API ล่ม (degrade gracefully)
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


# =============================================================================
# Constants
# =============================================================================

class Mode:
    """ยานพาหนะที่ระบบรองรับ"""
    FLIGHT = "flight"
    TRAIN = "train"
    BUS = "bus"
    CAR = "car"
    TAXI = "taxi"
    FERRY = "ferry"      # เรือข้ามฟาก / สปีดโบ๊ท
    WALK = "walk"

    GROUND = (TRAIN, BUS, CAR, TAXI)
    ALL = (FLIGHT, TRAIN, BUS, CAR, TAXI, FERRY, WALK)


class LegKind:
    MAIN = "main"           # ช่วงเดินทางหลักระหว่างเมือง
    TRANSFER = "transfer"   # รับส่งภายในเมือง (สนามบิน/ท่าเรือ/สถานี ⇄ ที่พัก)


# ระยะทาง (กม.) ที่ใช้ตัดสินใจโหมดสำหรับเส้นทางที่มีถนนเชื่อม
D_WALKABLE = 3.0
D_LOCAL = 30.0
D_SHORT = 180.0
D_MEDIUM = 450.0
D_LONG = 900.0

# ความเร็วเฉลี่ยโดยประมาณ (กม./ชม.) ใช้ประเมินเวลาเดินทางเมื่อไม่มีข้อมูลจริง
AVG_SPEED = {
    Mode.FLIGHT: 700.0,
    Mode.TRAIN: 80.0,
    Mode.BUS: 60.0,
    Mode.CAR: 70.0,
    Mode.TAXI: 45.0,
    Mode.FERRY: 35.0,
    Mode.WALK: 4.5,
}


# =============================================================================
# ฐานความรู้: เกาะ / จุดที่ต้องใช้เรือ
# key = คำที่พบในชื่อสถานที่ (lowercase)
# =============================================================================

@dataclass(frozen=True)
class IslandInfo:
    name: str
    country: str
    gateway: str                      # เมือง/ท่าเรือฝั่งแผ่นดินที่ใช้ลงเรือ
    pier: str                         # ท่าเรือต้นทาง
    has_airport: bool = False
    airport_code: Optional[str] = None
    ferry_minutes: int = 90


ISLANDS: Dict[str, IslandInfo] = {
    # ไทย — อันดามัน
    "phi phi": IslandInfo("Koh Phi Phi", "TH", "Krabi", "Klong Jilad Pier, Krabi", ferry_minutes=105),
    "พีพี": IslandInfo("Koh Phi Phi", "TH", "Krabi", "ท่าเรือคลองจิหลาด กระบี่", ferry_minutes=105),
    "lanta": IslandInfo("Koh Lanta", "TH", "Krabi", "Klong Jilad Pier, Krabi", ferry_minutes=120),
    "ลันตา": IslandInfo("Koh Lanta", "TH", "Krabi", "ท่าเรือคลองจิหลาด กระบี่", ferry_minutes=120),
    "lipe": IslandInfo("Koh Lipe", "TH", "Satun", "Pak Bara Pier, Satun", ferry_minutes=90),
    "หลีเป๊ะ": IslandInfo("Koh Lipe", "TH", "Satun", "ท่าเรือปากบารา สตูล", ferry_minutes=90),
    "koh yao": IslandInfo("Koh Yao", "TH", "Phuket", "Bang Rong Pier, Phuket", ferry_minutes=45),
    "racha": IslandInfo("Racha Island", "TH", "Phuket", "Chalong Pier, Phuket", ferry_minutes=50),
    "similan": IslandInfo("Similan Islands", "TH", "Phang Nga", "Tap Lamu Pier, Phang Nga", ferry_minutes=90),
    # ไทย — อ่าวไทย
    "samui": IslandInfo("Koh Samui", "TH", "Surat Thani", "Donsak Pier, Surat Thani",
                        has_airport=True, airport_code="USM", ferry_minutes=90),
    "สมุย": IslandInfo("Koh Samui", "TH", "Surat Thani", "ท่าเรือดอนสัก สุราษฎร์ธานี",
                       has_airport=True, airport_code="USM", ferry_minutes=90),
    "phangan": IslandInfo("Koh Phangan", "TH", "Surat Thani", "Donsak Pier, Surat Thani", ferry_minutes=150),
    "พะงัน": IslandInfo("Koh Phangan", "TH", "Surat Thani", "ท่าเรือดอนสัก สุราษฎร์ธานี", ferry_minutes=150),
    "koh tao": IslandInfo("Koh Tao", "TH", "Chumphon", "Chumphon Pier", ferry_minutes=105),
    "เกาะเต่า": IslandInfo("Koh Tao", "TH", "Chumphon", "ท่าเรือชุมพร", ferry_minutes=105),
    "koh chang": IslandInfo("Koh Chang", "TH", "Trat", "Ao Thammachat Pier, Trat", ferry_minutes=45),
    "เกาะช้าง": IslandInfo("Koh Chang", "TH", "Trat", "ท่าเรืออ่าวธรรมชาติ ตราด", ferry_minutes=45),
    "koh kood": IslandInfo("Koh Kood", "TH", "Trat", "Laem Sok Pier, Trat", ferry_minutes=75),
    "เกาะกูด": IslandInfo("Koh Kood", "TH", "Trat", "ท่าเรือแหลมศอก ตราด", ferry_minutes=75),
    "koh mak": IslandInfo("Koh Mak", "TH", "Trat", "Laem Ngop Pier, Trat", ferry_minutes=60),
    "koh samet": IslandInfo("Koh Samet", "TH", "Rayong", "Ban Phe Pier, Rayong", ferry_minutes=40),
    "เกาะเสม็ด": IslandInfo("Koh Samet", "TH", "Rayong", "ท่าเรือบ้านเพ ระยอง", ferry_minutes=40),
    "koh sichang": IslandInfo("Koh Sichang", "TH", "Chonburi", "Si Racha Pier, Chonburi", ferry_minutes=45),
    # ต่างประเทศที่นิยม
    "gili": IslandInfo("Gili Islands", "ID", "Bali", "Padang Bai Pier, Bali", ferry_minutes=120),
    "nusa penida": IslandInfo("Nusa Penida", "ID", "Bali", "Sanur Pier, Bali", ferry_minutes=45),
    "langkawi": IslandInfo("Langkawi", "MY", "Kuala Perlis", "Kuala Perlis Jetty",
                           has_airport=True, airport_code="LGK", ferry_minutes=75),
    "boracay": IslandInfo("Boracay", "PH", "Caticlan", "Caticlan Jetty Port",
                          has_airport=True, airport_code="MPH", ferry_minutes=20),
    "miyajima": IslandInfo("Miyajima", "JP", "Hiroshima", "Miyajimaguchi Pier", ferry_minutes=15),
    "capri": IslandInfo("Capri", "IT", "Naples", "Naples Port", ferry_minutes=50),
    "santorini": IslandInfo("Santorini", "GR", "Athens", "Piraeus Port, Athens",
                            has_airport=True, airport_code="JTR", ferry_minutes=300),
}

# ประเทศที่มีพรมแดนทางบกติดกัน (ใช้ตัดสินว่าขับรถ/นั่งรถไฟข้ามประเทศได้ไหม)
LAND_BORDERS: Dict[str, set] = {
    "TH": {"MY", "LA", "KH", "MM"},
    "MY": {"TH", "SG", "BN", "ID"},
    "SG": {"MY"},
    "LA": {"TH", "VN", "KH", "CN", "MM"},
    "KH": {"TH", "VN", "LA"},
    "VN": {"KH", "LA", "CN"},
    "MM": {"TH", "LA", "CN", "IN", "BD"},
    "CN": {"VN", "LA", "MM", "IN", "NP", "KZ", "MN", "RU"},
    "FR": {"ES", "IT", "DE", "BE", "CH", "LU", "AD", "MC"},
    "DE": {"FR", "NL", "BE", "CH", "AT", "PL", "CZ", "DK", "LU"},
    "IT": {"FR", "CH", "AT", "SI"},
    "ES": {"FR", "PT", "AD"},
    "PT": {"ES"},
    "NL": {"DE", "BE"},
    "BE": {"FR", "DE", "NL", "LU"},
    "CH": {"FR", "DE", "IT", "AT"},
    "AT": {"DE", "IT", "CH", "CZ", "SK", "HU", "SI"},
    "US": {"CA", "MX"},
    "CA": {"US"},
    "MX": {"US", "GT", "BZ"},
}

# ประเทศ/เขตที่เป็นเกาะทั้งหมด — ออกไปทางบกไม่ได้
ISLAND_COUNTRIES = {"JP", "TW", "PH", "ID", "LK", "MV", "SG", "HK", "MO", "GB", "IE",
                    "IS", "NZ", "AU", "CY", "MT", "BN"}

# ประเทศที่มีรถไฟระหว่างเมืองใช้งานได้ดี (เปิดตัวเลือกรถไฟสำหรับระยะกลาง–ไกล)
GOOD_RAIL_COUNTRIES = {"TH", "JP", "KR", "CN", "TW", "MY", "VN", "IN", "DE", "FR",
                       "IT", "ES", "GB", "CH", "AT", "NL", "BE", "SE", "TR"}


# =============================================================================
# Data classes
# =============================================================================

@dataclass
class Stop:
    """จุดแวะหนึ่งจุดในทริป"""
    name: str
    nights: int = 0
    arrive_date: Optional[str] = None
    depart_date: Optional[str] = None
    is_home: bool = False
    lat: Optional[float] = None
    lng: Optional[float] = None
    country_code: Optional[str] = None
    airport_code: Optional[str] = None
    island: Optional[IslandInfo] = None
    # ชื่อที่ใช้ค้นที่พัก (เก็บ landmark ไว้) — ต่างจาก name ที่ใช้ค้นเส้นทาง
    search_name: Optional[str] = None

    @property
    def hotel_location(self) -> str:
        return self.search_name or self.name

    @property
    def is_island(self) -> bool:
        return self.island is not None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "nights": self.nights,
            "arrive_date": self.arrive_date,
            "depart_date": self.depart_date,
            "is_home": self.is_home,
            "country_code": self.country_code,
            "airport_code": self.airport_code,
            "is_island": self.is_island,
        }


@dataclass
class Leg:
    """ช่วงการเดินทางหนึ่งช่วง (จากจุดหนึ่งไปอีกจุด) ในวันหนึ่ง"""
    index: int
    origin: str
    destination: str
    date: Optional[str] = None
    modes: List[str] = field(default_factory=list)      # โหมดที่เป็นไปได้ เรียงตามความเหมาะสม
    kind: str = LegKind.MAIN
    distance_km: Optional[float] = None
    duration_min: Optional[int] = None
    cross_border: bool = False
    is_return: bool = False                              # ขากลับบ้าน
    origin_airport: Optional[str] = None
    dest_airport: Optional[str] = None
    from_stop: Optional[int] = None
    to_stop: Optional[int] = None
    note: Optional[str] = None
    reason: Optional[str] = None                         # เหตุผลที่เลือกโหมดนี้ (อธิบายผู้ใช้ได้)

    @property
    def primary_mode(self) -> str:
        return self.modes[0] if self.modes else Mode.CAR

    @property
    def is_flight(self) -> bool:
        return self.primary_mode == Mode.FLIGHT

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "origin": self.origin,
            "destination": self.destination,
            "date": self.date,
            "modes": self.modes,
            "primary_mode": self.primary_mode,
            "kind": self.kind,
            "distance_km": self.distance_km,
            "duration_min": self.duration_min,
            "cross_border": self.cross_border,
            "is_return": self.is_return,
            "origin_airport": self.origin_airport,
            "dest_airport": self.dest_airport,
            "note": self.note,
            "reason": self.reason,
        }


@dataclass
class Stay:
    """ช่วงพักหนึ่งช่วง = ที่พักหนึ่งแห่ง"""
    location: str
    check_in: str
    check_out: str
    nights: int
    stop_index: int
    country_code: Optional[str] = None
    note: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "location": self.location,
            "check_in": self.check_in,
            "check_out": self.check_out,
            "nights": self.nights,
            "stop_index": self.stop_index,
            "country_code": self.country_code,
            "note": self.note,
        }


@dataclass
class ItinerarySpec:
    """ผลลัพธ์การวางแผน — โครงสร้างทริปที่สมบูรณ์"""
    stops: List[Stop] = field(default_factory=list)
    legs: List[Leg] = field(default_factory=list)
    stays: List[Stay] = field(default_factory=list)
    trip_type: str = "round_trip"
    is_international: bool = False
    countries: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def main_legs(self) -> List[Leg]:
        return [leg for leg in self.legs if leg.kind == LegKind.MAIN]

    @property
    def transfer_legs(self) -> List[Leg]:
        return [leg for leg in self.legs if leg.kind == LegKind.TRANSFER]

    @property
    def flight_legs(self) -> List[Leg]:
        return [leg for leg in self.main_legs if leg.is_flight]

    @property
    def surface_legs(self) -> List[Leg]:
        """ช่วงที่ไม่ใช่เครื่องบิน (รถ/รถไฟ/รถบัส/เรือ) รวมรถรับส่ง"""
        return [leg for leg in self.legs if not leg.is_flight]

    @property
    def modes_used(self) -> List[str]:
        seen: List[str] = []
        for leg in self.legs:
            if leg.primary_mode not in seen:
                seen.append(leg.primary_mode)
        return seen

    def summary(self) -> Dict[str, Any]:
        return {
            "trip_type": self.trip_type,
            "is_international": self.is_international,
            "countries": self.countries,
            "stops": [s.to_dict() for s in self.stops],
            "legs": [leg.to_dict() for leg in self.legs],
            "stays": [s.to_dict() for s in self.stays],
            "modes_used": self.modes_used,
            "total_nights": sum(s.nights for s in self.stays),
            "warnings": self.warnings,
            "notes": self.notes,
        }


# =============================================================================
# Helpers
# =============================================================================

_SPLIT_PATTERN = re.compile(
    r"\s*(?:->|→|=>|,|;|\||\bและ\b|\bกับ\b|\bแล้วไป\b|\bต่อไป\b|\band\b|\bthen\b)\s*",
    re.IGNORECASE,
)


def split_destination_text(text: Any) -> List[str]:
    """แยกข้อความปลายทางหลายเมือง เช่น 'โตเกียว และ โอซาก้า' → ['โตเกียว', 'โอซาก้า']"""
    if not text:
        return []
    parts = [p.strip() for p in _SPLIT_PATTERN.split(str(text)) if p and p.strip()]
    parts = [p for p in parts if len(p) > 1]
    return parts or ([str(text).strip()] if str(text).strip() else [])


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """ระยะทางเส้นตรงบนผิวโลก (กม.)"""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def detect_island(name: Any) -> Optional[IslandInfo]:
    """ตรวจว่าสถานที่นี้เป็นเกาะที่ต้องนั่งเรือหรือไม่"""
    if not name:
        return None
    low = str(name).lower()
    for key, info in ISLANDS.items():
        if key in low:
            return info
    return None


def estimate_duration_min(mode: str, distance_km: Optional[float]) -> Optional[int]:
    """ประเมินเวลาเดินทางจากระยะทาง (ใช้เมื่อไม่มีข้อมูลจริงจาก API)"""
    if not distance_km or distance_km <= 0:
        return None
    speed = AVG_SPEED.get(mode, 60.0)
    overhead = 120 if mode == Mode.FLIGHT else (25 if mode == Mode.FERRY else 10)
    return int(round(distance_km / speed * 60 + overhead))


def add_days(date_str: str, days: int) -> str:
    return (datetime.strptime(date_str, "%Y-%m-%d") + timedelta(days=days)).strftime("%Y-%m-%d")


def days_between(start: str, end: str) -> int:
    return (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days


def normalize_date(value: Any) -> Optional[str]:
    """รับ date string หลายรูปแบบ → YYYY-MM-DD (คืน None ถ้าอ่านไม่ได้)"""
    if not value:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    s = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s[:10]).strftime("%Y-%m-%d")
    except ValueError:
        return None


def same_place(a: Any, b: Any) -> bool:
    """เทียบชื่อสถานที่แบบหลวม ๆ (กันเคส 'BKK' vs 'Bangkok' ไม่ได้ แต่กัน case/ช่องว่างได้)"""
    if not a or not b:
        return False
    return str(a).strip().lower() == str(b).strip().lower()


# =============================================================================
# Request
# =============================================================================

@dataclass
class TripRequest:
    """คำขอเดินทางแบบ normalize แล้ว — input ของ planner"""
    origin: str = "Bangkok"
    destinations: List[Dict[str, Any]] = field(default_factory=list)  # [{name, nights?, arrive_date?}]
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    trip_type: str = "round_trip"           # one_way | round_trip
    travel_mode: str = "auto"               # auto | flight_only | car_only | train_only | bus_only | ferry_only
    adults: int = 1
    children: int = 0
    infants: int = 0
    focus: List[str] = field(default_factory=lambda: ["flights", "hotels", "transfers"])
    explicit_legs: List[Dict[str, Any]] = field(default_factory=list)  # flight_legs จาก LLM (ถ้ามี)

    @property
    def guests(self) -> int:
        return max(1, self.adults + self.children)

    @property
    def wants_hotels(self) -> bool:
        return any(f in self.focus for f in ("hotels", "rentals", "accommodation"))

    @property
    def wants_transfers(self) -> bool:
        return "transfers" in self.focus

    @property
    def wants_flights(self) -> bool:
        return "flights" in self.focus


_LEGACY_MODE_MAP = {
    "flight_only": "flight_only",
    "car_only": "car_only",
    "both": "auto",
    "auto": "auto",
    "multi_modal": "auto",
    "train_only": "train_only",
    "bus_only": "bus_only",
    "ferry_only": "ferry_only",
    "boat_only": "ferry_only",
}


def build_trip_request(payload: Dict[str, Any]) -> TripRequest:
    """
    แปลง payload ของ CREATE_ITINERARY (ซึ่งมาจาก LLM ได้หลายรูปแบบ) เป็น TripRequest
    รองรับ destination เดี่ยว, destinations[] (ระบุคืนต่อเมือง), waypoints[], flight_legs[]
    """
    payload = payload or {}

    origin_given = str(payload.get("origin") or "").strip()
    origin = origin_given or "Bangkok"
    start_date = normalize_date(payload.get("start_date"))
    end_date = normalize_date(payload.get("end_date"))

    destinations: List[Dict[str, Any]] = []

    # 1) destinations[] — รูปแบบละเอียดที่สุด (ระบุคืนต่อเมืองได้)
    raw_dests = payload.get("destinations") or payload.get("stops")
    if isinstance(raw_dests, list) and raw_dests:
        for item in raw_dests:
            if isinstance(item, dict):
                name = str(item.get("name") or item.get("city") or item.get("destination") or "").strip()
                if not name:
                    continue
                entry: Dict[str, Any] = {"name": name}
                nights = item.get("nights") if item.get("nights") is not None else item.get("days")
                if nights is not None:
                    try:
                        entry["nights"] = max(0, int(nights))
                    except (TypeError, ValueError):
                        pass
                if item.get("arrive_date"):
                    entry["arrive_date"] = normalize_date(item.get("arrive_date"))
                area = item.get("area") or item.get("district") or item.get("zone")
                if area and str(area).strip():
                    entry["area"] = str(area).strip()
                if item.get("search_name"):
                    entry["search_name"] = str(item["search_name"]).strip()
                destinations.append(entry)
            elif isinstance(item, str) and item.strip():
                destinations.append({"name": item.strip()})

    # 2) flight_legs[] — ดึงลำดับเมืองจาก legs (ข้ามขากลับบ้าน)
    explicit_legs: List[Dict[str, Any]] = []
    raw_legs = payload.get("flight_legs") or payload.get("legs")
    if isinstance(raw_legs, list):
        for leg in raw_legs:
            if not isinstance(leg, dict):
                continue
            o = str(leg.get("origin") or "").strip()
            d = str(leg.get("destination") or "").strip()
            if o and d:
                explicit_legs.append({
                    "origin": o,
                    "destination": d,
                    "departure_date": normalize_date(leg.get("departure_date") or leg.get("date")),
                    "mode": (str(leg.get("mode") or leg.get("transport_mode") or "").strip().lower() or None),
                })

    if not destinations and explicit_legs:
        home = explicit_legs[0]["origin"]
        seen: set = set()
        for i, leg in enumerate(explicit_legs):
            d = leg["destination"]
            if same_place(d, home) and i == len(explicit_legs) - 1:
                continue  # ขากลับบ้าน ไม่ใช่จุดหมายใหม่
            if d.lower() in seen:
                continue
            seen.add(d.lower())
            entry = {"name": d}
            if leg.get("departure_date"):
                entry["arrive_date"] = leg["departure_date"]
                nxt = explicit_legs[i + 1] if i + 1 < len(explicit_legs) else None
                if nxt and nxt.get("departure_date"):
                    try:
                        entry["nights"] = max(0, days_between(leg["departure_date"], nxt["departure_date"]))
                    except ValueError:
                        pass
            destinations.append(entry)

    # 3) waypoints[] + destination — จุดแวะระหว่างทาง (ไม่ค้างคืน เว้นแต่ระบุ)
    if not destinations:
        waypoints = payload.get("waypoints") or payload.get("plan_through") or []
        if isinstance(waypoints, str):
            waypoints = [waypoints]
        for wp in waypoints:
            if wp and str(wp).strip():
                destinations.append({"name": str(wp).strip(), "nights": 0})
        for name in split_destination_text(payload.get("destination")):
            destinations.append({"name": name})

    # เติมวันที่/ชนิดทริปจาก flight_legs เมื่อ payload ไม่ได้ระบุมาตรง ๆ
    returns_home = bool(
        explicit_legs and same_place(explicit_legs[-1]["destination"], explicit_legs[0]["origin"])
    )
    if explicit_legs:
        if not origin_given:
            origin = explicit_legs[0]["origin"]
        if not start_date:
            start_date = explicit_legs[0].get("departure_date")
        if not end_date and returns_home:
            end_date = explicit_legs[-1].get("departure_date")

    # trip_type
    trip_type = str(payload.get("trip_type") or "").strip().lower()
    if trip_type not in ("one_way", "round_trip"):
        if returns_home:
            trip_type = "round_trip"
        else:
            trip_type = "round_trip" if end_date else "one_way"

    travel_mode = _LEGACY_MODE_MAP.get(
        str(payload.get("travel_mode") or "auto").strip().lower(), "auto"
    )

    focus = payload.get("focus")
    if not isinstance(focus, list) or not focus:
        focus = ["flights", "hotels", "transfers"]
    focus = [str(f).strip().lower() for f in focus if f] or ["flights", "hotels", "transfers"]

    def _int(v: Any, default: int = 0) -> int:
        try:
            return max(0, int(v))
        except (TypeError, ValueError):
            return default

    adults = _int(payload.get("adults"), 0) or _int(payload.get("guests"), 1) or 1
    children = _int(payload.get("children"), 0)
    infants = _int(payload.get("infants"), 0)

    return TripRequest(
        origin=origin,
        destinations=destinations,
        start_date=start_date,
        end_date=end_date,
        trip_type=trip_type,
        travel_mode=travel_mode,
        adults=adults,
        children=children,
        infants=infants,
        focus=focus,
        explicit_legs=explicit_legs,
    )


# =============================================================================
# Mode selection
# =============================================================================

# โหมดที่ผู้ใช้ "บังคับ" ไว้ → โหมดจริงที่ใช้
_FORCED_MODE = {
    "flight_only": Mode.FLIGHT,
    "car_only": Mode.CAR,
    "train_only": Mode.TRAIN,
    "bus_only": Mode.BUS,
    "ferry_only": Mode.FERRY,
}


def land_connected(country_a: Optional[str], country_b: Optional[str]) -> Optional[bool]:
    """
    มีเส้นทางบกเชื่อมสองประเทศไหม
    คืน None เมื่อไม่รู้ (ไม่มีข้อมูลประเทศ) เพื่อให้ผู้เรียกเลือกใช้สัญญาณอื่น
    """
    if not country_a or not country_b:
        return None
    a, b = country_a.upper(), country_b.upper()
    if a == b:
        return True
    if a in ISLAND_COUNTRIES or b in ISLAND_COUNTRIES:
        return False
    if b in LAND_BORDERS.get(a, set()) or a in LAND_BORDERS.get(b, set()):
        return True
    # ทวีปเดียวกันแต่ไม่ติดกัน: ถือว่ายังเชื่อมทางบกได้ (ผ่านประเทศที่สาม) ถ้าอยู่ในตาราง
    if a in LAND_BORDERS and b in LAND_BORDERS:
        return True
    return None


def choose_modes(
    origin_stop: Stop,
    dest_stop: Stop,
    distance_km: Optional[float],
    has_road_route: Optional[bool],
    forced: Optional[str] = None,
) -> tuple:
    """
    เลือกยานพาหนะที่เหมาะสมสำหรับหนึ่งช่วง

    Returns: (modes: List[str], reason: str, warnings: List[str])
      modes[0] = โหมดหลัก, ที่เหลือคือทางเลือกสำรองเรียงตามความเหมาะสม
    """
    warnings: List[str] = []
    oc = (origin_stop.country_code or "").upper() or None
    dc = (dest_stop.country_code or "").upper() or None
    cross_border = bool(oc and dc and oc != dc)
    connected = land_connected(oc, dc)
    if has_road_route is not None:
        # ผลจาก Directions API เชื่อถือได้มากกว่าตารางประเทศ
        connected = has_road_route

    # --- ไม่มีเส้นทางบก (ข้ามทะเล/คนละแผ่นดิน) ---
    if connected is False:
        modes = [Mode.FLIGHT]
        if (distance_km or 0) < 400:
            modes.append(Mode.FERRY)
        reason = "ไม่มีเส้นทางบกเชื่อมถึงกัน (ข้ามทะเล/คนละแผ่นดิน) — ต้องใช้เครื่องบิน"
        return modes, reason, warnings

    d = distance_km

    # --- ไม่รู้ระยะทางเลย: เดาจากบริบทประเทศ ---
    if d is None:
        if cross_border:
            return [Mode.FLIGHT, Mode.BUS], "เดินทางข้ามประเทศ — เครื่องบินสะดวกที่สุด", warnings
        return ([Mode.CAR, Mode.BUS, Mode.TRAIN],
                "เดินทางในประเทศเดียวกัน — เริ่มจากทางรถ", warnings)

    rail_ok = (oc in GOOD_RAIL_COUNTRIES) or (dc in GOOD_RAIL_COUNTRIES)

    if d <= D_WALKABLE:
        # ใกล้มาก — เดินได้ แต่ตั้งรถรับส่งเป็นหลักเพราะมักมีสัมภาระ (เช่น ย้ายที่พัก)
        return [Mode.TAXI, Mode.WALK], f"ระยะใกล้มาก ({d:.1f} กม.) นั่งรถสั้น ๆ หรือเดินก็ถึง", warnings
    if d <= D_LOCAL:
        return [Mode.TAXI, Mode.CAR], f"ระยะในเมือง ({d:.0f} กม.) ใช้รถรับส่ง/แท็กซี่", warnings
    if d <= D_SHORT:
        modes = [Mode.CAR, Mode.BUS] + ([Mode.TRAIN] if rail_ok else [])
        return modes, f"ระยะสั้น ({d:.0f} กม.) ขับรถ/รถบัสคุ้มกว่าบิน", warnings
    if d <= D_MEDIUM:
        modes = ([Mode.TRAIN] if rail_ok else []) + [Mode.CAR, Mode.BUS]
        if cross_border:
            modes.insert(0, Mode.FLIGHT)
        return modes, f"ระยะกลาง ({d:.0f} กม.) รถไฟ/รถยนต์เหมาะสม", warnings
    if d <= D_LONG:
        modes = [Mode.FLIGHT] + ([Mode.TRAIN] if rail_ok else []) + [Mode.BUS, Mode.CAR]
        return modes, f"ระยะไกล ({d:.0f} กม.) บินประหยัดเวลาที่สุด แต่ยังมีทางรถ/รถไฟ", warnings

    modes = [Mode.FLIGHT]
    if rail_ok and d <= 1500:
        modes.append(Mode.TRAIN)
    return modes, f"ระยะไกลมาก ({d:.0f} กม.) ต้องใช้เครื่องบิน", warnings


_MODE_LABEL_TH = {
    Mode.FLIGHT: "เครื่องบิน",
    Mode.TRAIN: "รถไฟ",
    Mode.BUS: "รถบัส",
    Mode.CAR: "รถยนต์",
    Mode.TAXI: "รถรับส่ง",
    Mode.FERRY: "เรือ",
    Mode.WALK: "เดิน",
}


def mode_label(mode: str) -> str:
    return _MODE_LABEL_TH.get(mode, mode)


def apply_forced_mode(
    modes: List[str],
    forced: Optional[str],
    leg_label: str,
    warnings: List[str],
) -> tuple:
    """
    ผู้ใช้ระบุยานพาหนะมาเอง — เคารพความต้องการ แต่เตือนเมื่อเส้นทางไปแบบนั้นไม่ได้จริง

    Returns: (modes, reason_override|None)
    """
    if not forced:
        return modes, None
    target = _FORCED_MODE.get(forced)
    if not target:
        return modes, None

    label = mode_label(target)
    if target in modes:
        return ([target] + [m for m in modes if m != target],
                f"ผู้ใช้เลือกเดินทางด้วย{label} — จัดให้ตามที่ขอ")

    # โหมดที่ขอไม่อยู่ในตัวเลือกที่เป็นไปได้
    if target in (Mode.CAR, Mode.BUS, Mode.TRAIN) and Mode.FERRY in modes:
        warnings.append(f"⚠️ {leg_label}: เส้นทางนี้ต้องข้ามน้ำ — เพิ่มช่วงเรือให้อัตโนมัติ")
        return ([target, Mode.FERRY] + [m for m in modes if m not in (target, Mode.FERRY)],
                f"ใช้{label}ตามที่ขอ แต่ต้องต่อเรือในช่วงข้ามน้ำ")
    if target in (Mode.CAR, Mode.BUS, Mode.TRAIN) and modes == [Mode.FLIGHT]:
        warnings.append(
            f"⚠️ {leg_label}: เส้นทางนี้ไม่มีทางบก จำเป็นต้องใช้เครื่องบิน (ข้ามคำขอ '{forced}')"
        )
        return modes, "ไม่มีเส้นทางบก — จำเป็นต้องใช้เครื่องบินแทนที่ผู้ใช้ขอ"
    if target == Mode.FERRY:
        # ขอเรือแต่ช่วงนี้ไม่ได้ข้ามน้ำ — ไม่ยัดเรือให้ เพราะจะค้นหาไม่เจอจริง
        warnings.append(
            f"⚠️ {leg_label}: ช่วงนี้ไม่มีเส้นทางเรือ (ไม่ได้ข้ามน้ำ) — ใช้{mode_label(modes[0])}แทน"
        )
        return modes, f"ไม่มีเส้นทางเรือในช่วงนี้ จึงใช้{mode_label(modes[0])}แทน"
    return [target] + modes, f"ผู้ใช้เลือกเดินทางด้วย{label} — จัดให้ตามที่ขอ"


# =============================================================================
# Planner
# =============================================================================

GeoResolver = Callable[[str], Awaitable[Optional[Dict[str, Any]]]]
RouteProbe = Callable[[str, str], Awaitable[Optional[Dict[str, Any]]]]
AirportResolver = Callable[[str], Awaitable[Optional[str]]]


def terminal_name(stop: "Stop", mode: str) -> str:
    """ชื่อจุดขึ้น/ลงยานพาหนะของเมืองนั้น (ใช้สร้างช่วงรับส่ง)"""
    city = stop.name
    if mode == Mode.FLIGHT:
        return stop.airport_code or f"{city} Airport"
    if mode == Mode.FERRY:
        if stop.island:
            return f"{stop.island.name} Pier"
        return f"{city} Pier"
    if mode == Mode.TRAIN:
        return f"{city} Train Station"
    if mode == Mode.BUS:
        return f"{city} Bus Terminal"
    return city


class ItineraryPlanner:
    """
    วางแผนทริปจาก TripRequest → ItinerarySpec

    Callbacks (optional ทุกตัว — ไม่มีก็ยังวางแผนได้ด้วยฐานความรู้ในไฟล์นี้):
      geo_resolver(name)        -> {"lat","lng","country_code"}
      route_probe(origin, dest) -> {"ok","distance_km","duration_min"}  (เส้นทางขับรถ)
      airport_resolver(city)    -> "BKK"
    """

    def __init__(
        self,
        geo_resolver: Optional[GeoResolver] = None,
        route_probe: Optional[RouteProbe] = None,
        airport_resolver: Optional[AirportResolver] = None,
        assume_overnight_when_unknown: bool = True,
    ):
        self.geo_resolver = geo_resolver
        self.route_probe = route_probe
        self.airport_resolver = airport_resolver
        self.assume_overnight_when_unknown = assume_overnight_when_unknown
        self._geo_cache: Dict[str, Optional[Dict[str, Any]]] = {}

    # ------------------------------------------------------------------ public

    async def plan(self, req: TripRequest) -> ItinerarySpec:
        spec = ItinerarySpec(trip_type=req.trip_type)

        stops = self._build_stops(req, spec)
        if len(stops) < 2:
            spec.warnings.append("⚠️ ยังไม่มีจุดหมายเพียงพอสำหรับวางแผน (ต้องมีต้นทางและปลายทาง)")
            spec.stops = stops
            return spec

        await self._resolve_geo(stops)
        self._allocate_dates(req, stops, spec)

        spec.stops = stops
        countries: List[str] = []
        for s in stops:
            if s.country_code and s.country_code not in countries:
                countries.append(s.country_code)
        spec.countries = countries
        spec.is_international = len(countries) > 1
        if spec.is_international:
            spec.notes.append("เดินทางข้ามประเทศ — ตรวจสอบพาสปอร์ต/วีซ่าและเผื่อเวลาที่สนามบิน")

        await self._build_legs(req, stops, spec)
        self._build_stays(req, stops, spec)
        self._build_transfers(req, stops, spec)

        # เรียงทุกช่วงตามวันที่ เพื่อให้ลำดับในแผนอ่านง่าย
        spec.legs.sort(key=lambda l: (l.date or "9999-12-31",
                                      0 if l.kind == LegKind.MAIN else 1,
                                      l.index))
        for i, leg in enumerate(spec.legs):
            leg.index = i

        spec.notes = list(dict.fromkeys(spec.notes))
        spec.warnings = list(dict.fromkeys(spec.warnings))
        return spec

    # ------------------------------------------------------------------ stops

    def _build_stops(self, req: TripRequest, spec: ItinerarySpec) -> List[Stop]:
        home_name = (req.origin or "Bangkok").strip()
        stops: List[Stop] = [Stop(name=home_name, is_home=True, island=detect_island(home_name))]

        for entry in req.destinations:
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            area = str(entry.get("area") or "").strip()
            search_name = entry.get("search_name") or (f"{area}, {name}" if area else name)
            # ปลายทางซ้ำกับจุดก่อนหน้า → ข้าม เว้นแต่ตั้งใจแยกช่วงพัก
            # (เช่น โตเกียว 2 คืนย่านชินจูกุ แล้วย้ายไปอีก 2 คืนย่านอาซากุสะ)
            if same_place(name, stops[-1].name):
                deliberate_split = bool(area) or entry.get("nights") is not None or entry.get("search_name")
                if not deliberate_split:
                    continue
            stop = Stop(
                name=name,
                search_name=search_name,
                island=detect_island(name),
            )
            if entry.get("nights") is not None:
                try:
                    stop.nights = max(0, int(entry["nights"]))
                    stop.nights_explicit = True
                except (TypeError, ValueError):
                    pass
            if entry.get("arrive_date"):
                stop.arrive_date = entry["arrive_date"]
                stop.arrive_explicit = True
            stops.append(stop)

        # ขากลับบ้าน
        if req.trip_type == "round_trip" and len(stops) > 1 and not same_place(stops[-1].name, home_name):
            stops.append(Stop(name=home_name, is_home=True, island=detect_island(home_name)))

        return stops

    async def _resolve_geo(self, stops: List[Stop]) -> None:
        """หาพิกัด/ประเทศ/สนามบินของทุกจุด (ทำขนานกัน, ล้มเหลวได้โดยไม่พัง)"""
        names: List[str] = []
        for s in stops:
            if s.name not in names:
                names.append(s.name)

        async def _one(name: str) -> None:
            if name in self._geo_cache:
                return
            info: Optional[Dict[str, Any]] = None
            if self.geo_resolver:
                try:
                    info = await self.geo_resolver(name)
                except Exception as e:  # noqa: BLE001 — geo เป็น best-effort
                    logger.warning(f"geo_resolver failed for {name}: {e}")
            self._geo_cache[name] = info

        if self.geo_resolver:
            await asyncio.gather(*[_one(n) for n in names], return_exceptions=True)

        for s in stops:
            info = self._geo_cache.get(s.name) or {}
            if info:
                s.lat = info.get("lat", info.get("latitude"))
                s.lng = info.get("lng", info.get("longitude"))
                cc = info.get("country_code") or info.get("countryCode")
                s.country_code = str(cc).upper() if cc else None
                s.airport_code = s.airport_code or info.get("airport_code") or info.get("iata")
            # ฐานความรู้เกาะช่วยเติมประเทศ/สนามบินเมื่อ geocode ไม่ได้
            if s.island:
                s.country_code = s.country_code or s.island.country
                s.airport_code = s.airport_code or (s.island.airport_code if s.island.has_airport else None)

    # ------------------------------------------------------------------ dates

    def _allocate_dates(self, req: TripRequest, stops: List[Stop], spec: ItinerarySpec) -> None:
        """
        กระจายจำนวนคืนและวันที่เข้า/ออกของแต่ละจุด

        กติกา:
          • คืนที่ผู้ใช้ระบุมาเองมาก่อนเสมอ
          • คืนที่เหลือกระจายให้จุดที่ยังไม่ระบุอย่างเท่า ๆ กัน (เศษให้จุดแรก ๆ)
          • จุดแวะระหว่างทาง (nights=0) = ผ่าน ไม่ค้างคืน → ไม่มีที่พัก
        """
        start = req.start_date
        middles = [s for s in stops if not s.is_home]
        if not middles:
            return

        total_nights: Optional[int] = None
        if start and req.end_date:
            try:
                total_nights = max(0, days_between(start, req.end_date))
            except ValueError:
                total_nights = None

        explicit = [s for s in middles if getattr(s, "nights_explicit", False)]
        implicit = [s for s in middles if not getattr(s, "nights_explicit", False)]
        explicit_sum = sum(s.nights for s in explicit)

        if total_nights is not None:
            remaining = total_nights - explicit_sum
            if remaining < 0:
                spec.warnings.append(
                    f"⚠️ จำนวนคืนที่ระบุรวม {explicit_sum} คืน มากกว่าช่วงวันเดินทาง {total_nights} คืน — ปรับให้พอดีอัตโนมัติ"
                )
                over = -remaining
                for s in reversed(explicit):
                    take = min(over, s.nights)
                    s.nights -= take
                    over -= take
                    if over <= 0:
                        break
                remaining = 0
            if implicit:
                per = remaining // len(implicit)
                extra = remaining % len(implicit)
                for i, s in enumerate(implicit):
                    s.nights = per + (1 if i < extra else 0)
            elif remaining > 0:
                middles[-1].nights += remaining
        else:
            # ไม่มีวันสิ้นสุด — เที่ยวเดียว หรือยังไม่ระบุวันกลับ
            for s in implicit:
                if s.nights:
                    continue
                if s is middles[-1] and self.assume_overnight_when_unknown and req.wants_hotels:
                    s.nights = 1
                    spec.notes.append(
                        f"ยังไม่ระบุวันกลับ — ตั้งที่พักที่ {s.name} ไว้ 1 คืนก่อน ปรับแก้ได้ภายหลัง"
                    )
                else:
                    s.nights = 0

        # ไล่วันที่ตามลำดับจุด
        if not start:
            return
        cursor = start
        for idx, s in enumerate(stops):
            if idx == 0 and s.is_home:
                s.depart_date = cursor
                continue
            if getattr(s, "arrive_explicit", False) and s.arrive_date:
                cursor = s.arrive_date
            s.arrive_date = cursor
            if s.is_home:  # กลับถึงบ้าน = จุดสุดท้าย
                s.depart_date = cursor
                break
            s.depart_date = add_days(cursor, s.nights)
            cursor = s.depart_date

        # ถ้า end_date ระบุมาแล้วคำนวณไม่ตรง ให้ยึด end_date เป็นวันกลับ
        if req.end_date and len(stops) > 1 and stops[-1].is_home:
            if stops[-1].arrive_date != req.end_date:
                stops[-1].arrive_date = req.end_date
                stops[-1].depart_date = req.end_date
                if not stops[-2].is_home:
                    stops[-2].depart_date = req.end_date

    # ------------------------------------------------------------------- legs

    async def _build_legs(self, req: TripRequest, stops: List[Stop], spec: ItinerarySpec) -> None:
        forced = req.travel_mode if req.travel_mode in _FORCED_MODE else None
        explicit_modes = {
            (leg["origin"].lower(), leg["destination"].lower()): leg.get("mode")
            for leg in req.explicit_legs if leg.get("mode")
        }

        index = 0
        for i in range(len(stops) - 1):
            a, b = stops[i], stops[i + 1]
            date = a.depart_date or a.arrive_date or req.start_date
            label = f"{a.name} → {b.name}"

            distance_km, duration_min, has_road = await self._measure(a, b)
            cross_border = bool(a.country_code and b.country_code and a.country_code != b.country_code)

            direct = explicit_modes.get((a.name.lower(), b.name.lower()))

            # ---- ปลายทาง/ต้นทางเป็นเกาะ: ต้องมีช่วงเรือ (หรือบินตรงถ้าเกาะมีสนามบิน) ----
            island_legs = await self._island_legs(
                a, b, i, date, distance_km, cross_border, forced, direct, spec, index
            )
            if island_legs is not None:
                spec.legs.extend(island_legs)
                index += len(island_legs)
                continue

            modes, reason, warns = choose_modes(a, b, distance_km, has_road, forced)
            spec.warnings.extend(warns)

            if direct and direct in Mode.ALL:
                modes = [direct] + [m for m in modes if m != direct]
                reason = f"ผู้ใช้ระบุให้เดินทางช่วงนี้ด้วย{mode_label(direct)}"
            else:
                modes, forced_reason = apply_forced_mode(modes, forced, label, spec.warnings)
                if forced_reason:
                    reason = forced_reason

            leg = Leg(
                index=index,
                origin=a.name,
                destination=b.name,
                date=date,
                modes=modes,
                kind=LegKind.MAIN,
                distance_km=distance_km,
                duration_min=duration_min or estimate_duration_min(modes[0], distance_km),
                cross_border=cross_border,
                is_return=bool(b.is_home and i > 0),
                origin_airport=a.airport_code,
                dest_airport=b.airport_code,
                from_stop=i,
                to_stop=i + 1,
                reason=reason,
            )
            if cross_border:
                leg.note = "ข้ามพรมแดน — เตรียมพาสปอร์ต/วีซ่า"
            spec.legs.append(leg)
            index += 1

    async def _island_legs(
        self,
        a: Stop,
        b: Stop,
        stop_index: int,
        date: Optional[str],
        distance_km: Optional[float],
        cross_border: bool,
        forced: Optional[str],
        direct_mode: Optional[str],
        spec: ItinerarySpec,
        start_index: int,
    ) -> Optional[List[Leg]]:
        """
        สร้างช่วงเดินทางเมื่อปลายทาง (หรือต้นทาง) เป็นเกาะ

        คืน None ถ้าไม่เกี่ยวกับเกาะ → ให้ผู้เรียกใช้ logic ปกติ

        กติกา:
          • เกาะ ↔ เกาะ (คนละเกาะ)  → เรือตรง
          • เกาะมีสนามบิน + ระยะไกล → บินตรง (ยังเสนอเรือเป็นทางเลือก)
          • นอกนั้น                 → แยกเป็น 2 ช่วงจริง: ไปท่าเรือ (บิน/รถ/รถไฟ) + เรือเข้าเกาะ
        """
        island = b.island or a.island
        if island is None:
            return None
        if a.island and b.island and a.island.name == b.island.name:
            return None  # อยู่เกาะเดียวกัน ไม่ต้องข้ามน้ำ

        leaving_island = bool(a.island) and not b.island
        legs: List[Leg] = []
        index = start_index

        # เกาะ ↔ เกาะ คนละเกาะ → เรือตรง
        if a.island and b.island:
            return [Leg(
                index=index, origin=a.name, destination=b.name, date=date,
                modes=[Mode.FERRY], kind=LegKind.MAIN,
                duration_min=island.ferry_minutes, distance_km=distance_km,
                from_stop=stop_index, to_stop=stop_index + 1,
                is_return=bool(b.is_home and stop_index > 0),
                reason=f"เดินทางระหว่างเกาะ — ใช้เรือจาก{a.name}ไป{b.name}",
            )]

        far = (distance_km or 0) > D_MEDIUM
        forced_ground = forced in ("car_only", "bus_only", "train_only", "ferry_only")

        # เกาะมีสนามบินและอยู่ไกล → บินตรงจบในช่วงเดียว
        if island.has_airport and (far or cross_border) and not forced_ground and direct_mode != Mode.FERRY:
            return [Leg(
                index=index, origin=a.name, destination=b.name, date=date,
                modes=[Mode.FLIGHT, Mode.FERRY], kind=LegKind.MAIN,
                distance_km=distance_km,
                duration_min=estimate_duration_min(Mode.FLIGHT, distance_km),
                cross_border=cross_border,
                is_return=bool(b.is_home and stop_index > 0),
                origin_airport=a.airport_code, dest_airport=b.airport_code or island.airport_code,
                from_stop=stop_index, to_stop=stop_index + 1,
                reason=f"{island.name} มีสนามบิน ({island.airport_code}) — บินตรงเร็วที่สุด (มีเรือเป็นทางเลือก)",
            )]

        # --- แยกเป็น 2 ช่วง: ช่วงไป/กลับท่าเรือ + ช่วงเรือ ---
        gateway = island.gateway
        gw_airport = None
        access_modes: List[str]
        if forced_ground and forced != "ferry_only":
            access_modes = [_FORCED_MODE[forced], Mode.CAR]
            access_reason = f"เดินทางไป{gateway}ด้วย{mode_label(_FORCED_MODE[forced])}ตามที่ขอ"
        elif far or cross_border:
            if self.airport_resolver:
                try:
                    gw_airport = await self.airport_resolver(gateway)
                except Exception:  # noqa: BLE001
                    gw_airport = None
            access_modes = [Mode.FLIGHT, Mode.BUS, Mode.CAR]
            access_reason = f"ระยะไกล — บินไป{gateway} ซึ่งเป็นประตูสู่{island.name}"
        else:
            access_modes = [Mode.CAR, Mode.BUS]
            access_reason = f"ระยะไม่ไกล — เดินทางทางรถไปยัง{island.pier}"

        access_primary = access_modes[0]
        # ขึ้นเครื่องบินต้องระบุ "เมือง" (เพื่อหารหัสสนามบิน) ส่วนทางรถให้ไปจอดที่ท่าเรือเลย
        landing_point = gateway if access_primary == Mode.FLIGHT else island.pier
        access_leg = Leg(
            index=index,
            origin=(gateway if leaving_island else a.name),
            destination=(b.name if leaving_island else landing_point),
            date=date,
            modes=access_modes,
            kind=LegKind.MAIN,
            distance_km=distance_km,
            duration_min=estimate_duration_min(access_primary, distance_km),
            cross_border=cross_border,
            is_return=bool(leaving_island and b.is_home),
            origin_airport=(gw_airport if leaving_island else a.airport_code),
            dest_airport=(b.airport_code if leaving_island else gw_airport),
            from_stop=stop_index,
            to_stop=stop_index + 1,
            reason=(f"จาก{gateway}เดินทางต่อไปยัง{b.name}" if leaving_island else access_reason),
            note=(f"ต่อจากเรือที่{island.pier}" if leaving_island else f"ต่อเรือที่{island.pier}"),
        )
        index += 1

        ferry_leg = Leg(
            index=index,
            origin=(a.name if leaving_island else island.pier),
            destination=(island.pier if leaving_island else b.name),
            date=date,
            modes=[Mode.FERRY],
            kind=LegKind.MAIN,
            duration_min=island.ferry_minutes,
            from_stop=stop_index,
            to_stop=stop_index + 1,
            reason=(f"นั่งเรือออกจาก{island.name} มายัง{island.pier}"
                    if leaving_island
                    else f"{island.name} เป็นเกาะ — ต้องนั่งเรือจาก{island.pier}"),
        )
        index += 1

        spec.notes.append(
            f"{island.name}: ต้องต่อเรือที่{island.pier} (ใช้เวลาราว {island.ferry_minutes} นาที) — เผื่อเวลาระหว่างต่อเที่ยว"
        )

        # ถ้าฝั่งแผ่นดินคือจุดเดียวกับต้นทาง/ปลายทางอยู่แล้ว ไม่ต้องมีช่วงเดินทางไปท่าเรือซ้ำ
        mainland = b.name if leaving_island else a.name
        if same_place(mainland, gateway) or same_place(mainland, island.pier):
            legs = [ferry_leg]
        else:
            legs = [ferry_leg, access_leg] if leaving_island else [access_leg, ferry_leg]
        for k, leg in enumerate(legs):
            leg.index = start_index + k   # ให้ลำดับตรงกับลำดับการเดินทางจริง
        return legs

    async def _measure(self, a: Stop, b: Stop):
        """คืน (distance_km, duration_min, has_road_route)"""
        distance_km: Optional[float] = None
        duration_min: Optional[int] = None
        has_road: Optional[bool] = None

        if self.route_probe:
            try:
                res = await self.route_probe(a.name, b.name)
                if res:
                    if res.get("ok") is False:
                        has_road = False
                    if res.get("distance_km"):
                        distance_km = float(res["distance_km"])
                        has_road = True if has_road is None else has_road
                    if res.get("duration_min"):
                        duration_min = int(res["duration_min"])
            except Exception as e:  # noqa: BLE001 — route probe เป็น best-effort
                logger.warning(f"route_probe failed {a.name}->{b.name}: {e}")

        if distance_km is None and None not in (a.lat, a.lng, b.lat, b.lng):
            distance_km = haversine_km(a.lat, a.lng, b.lat, b.lng)

        return distance_km, duration_min, has_road

    # ------------------------------------------------------------------ stays

    def _build_stays(self, req: TripRequest, stops: List[Stop], spec: ItinerarySpec) -> None:
        """ที่พักหนึ่งรายการต่อหนึ่งช่วงพัก — จุดที่ไม่ค้างคืนจะไม่มีที่พัก"""
        if not req.wants_hotels:
            return
        for i, s in enumerate(stops):
            if s.is_home or s.nights <= 0:
                continue
            check_in = s.arrive_date
            check_out = s.depart_date or (add_days(check_in, s.nights) if check_in else None)
            if not check_in or not check_out:
                spec.warnings.append(f"⚠️ ยังไม่มีวันที่สำหรับที่พักที่ {s.name} — ระบุวันเดินทางเพิ่มเติม")
                continue
            spec.stays.append(Stay(
                location=s.hotel_location,
                check_in=check_in,
                check_out=check_out,
                nights=max(1, days_between(check_in, check_out)),
                stop_index=i,
                country_code=s.country_code,
            ))

        passthrough = [s.name for s in stops if not s.is_home and s.nights == 0]
        if passthrough:
            spec.notes.append("แวะผ่านไม่ค้างคืน: " + ", ".join(passthrough))

    # -------------------------------------------------------------- transfers

    def _build_transfers(self, req: TripRequest, stops: List[Stop], spec: ItinerarySpec) -> None:
        """
        รถรับส่งภายในเมือง — สร้างเฉพาะเมื่อมาถึงด้วยยานพาหนะที่ไม่ส่งถึงหน้าที่พัก
        (เครื่องบิน/รถไฟ/รถบัส/เรือ) และเมืองนั้นมีที่พัก
        """
        if not req.wants_transfers:
            return

        needs_transfer = (Mode.FLIGHT, Mode.TRAIN, Mode.BUS, Mode.FERRY)
        stays_by_stop = {s.stop_index: s for s in spec.stays}
        main_legs = sorted(
            [leg for leg in spec.legs if leg.kind == LegKind.MAIN],
            key=lambda l: (l.date or "9999-12-31", l.index),
        )

        # ช่วงที่ "มาถึง" จุดหนึ่ง = ช่วงสุดท้ายที่วิ่งเข้าจุดนั้น (เช่น บิน→ต่อเรือ ให้ใช้เรือ)
        # ช่วงที่ "ออกจาก" จุดหนึ่ง = ช่วงแรกที่ออกจากจุดนั้น
        arrival_leg: Dict[int, Leg] = {}
        departure_leg: Dict[int, Leg] = {}
        for leg in main_legs:
            if leg.to_stop is not None:
                arrival_leg[leg.to_stop] = leg
            if leg.from_stop is not None and leg.from_stop not in departure_leg:
                departure_leg[leg.from_stop] = leg

        next_index = len(spec.legs)
        for stop_idx, stay in sorted(stays_by_stop.items()):
            if stop_idx >= len(stops):
                continue
            stop = stops[stop_idx]
            if stop.is_home:
                continue

            arr = arrival_leg.get(stop_idx)
            if arr and arr.primary_mode in needs_transfer:
                terminal = terminal_name(stop, arr.primary_mode)
                spec.legs.append(Leg(
                    index=next_index,
                    origin=terminal,
                    destination=stay.location,
                    date=arr.date or stay.check_in,
                    modes=[Mode.TAXI, Mode.CAR],
                    kind=LegKind.TRANSFER,
                    from_stop=stop_idx,
                    to_stop=stop_idx,
                    reason=f"รับจาก{terminal}ไปยังที่พัก",
                ))
                next_index += 1

            dep = departure_leg.get(stop_idx)
            if dep and dep.primary_mode in needs_transfer:
                terminal = terminal_name(stop, dep.primary_mode)
                spec.legs.append(Leg(
                    index=next_index,
                    origin=stay.location,
                    destination=terminal,
                    date=dep.date or stay.check_out,
                    modes=[Mode.TAXI, Mode.CAR],
                    kind=LegKind.TRANSFER,
                    from_stop=stop_idx,
                    to_stop=stop_idx,
                    reason=f"ส่งจากที่พักไป{terminal}",
                ))
                next_index += 1


async def plan_itinerary(
    payload: Dict[str, Any],
    geo_resolver: Optional[GeoResolver] = None,
    route_probe: Optional[RouteProbe] = None,
    airport_resolver: Optional[AirportResolver] = None,
) -> ItinerarySpec:
    """ทางลัด: payload ของ CREATE_ITINERARY → ItinerarySpec"""
    req = build_trip_request(payload)
    planner = ItineraryPlanner(
        geo_resolver=geo_resolver,
        route_probe=route_probe,
        airport_resolver=airport_resolver,
    )
    return await planner.plan(req)
