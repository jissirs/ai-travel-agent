"""
Duffel API Client — แทนที่ Amadeus (self-service API ปิดถาวรตั้งแต่ 17 ก.ค. 2026)

Duffel เป็น self-service API เดียวที่ครอบคลุมทั้งเที่ยวบิน (300+ สายการบิน ผ่าน GDS/NDC/โลว์คอสต์)
และที่พัก (Stays) — สมัครเองได้ทันทีที่ https://duffel.com ไม่ต้องเป็นพาร์ทเนอร์

เพื่อลด blast radius ต่อระบบเดิม โมดูลนี้แปลผลลัพธ์จาก Duffel ให้อยู่ใน "รูปทรงแบบ Amadeus"
(field names เดียวกับที่ app/services/data_aggregator.py._normalize_flight / _normalize_hotel คาดหวัง)
เพื่อไม่ต้องแก้ normalizer, StandardizedItem, หรือ frontend เลย
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.core.exceptions import AgentException

logger = get_logger(__name__)


class DuffelException(AgentException):
    """ข้อผิดพลาดจากการเรียก Duffel API"""


class DuffelClient:
    """
    ไคลเอนต์ Duffel API แบบ async
    ใช้ DUFFEL_API_KEY จาก .env (duffel_test_... = sandbox, duffel_live_... = จริง)
    """

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = (api_key or settings.duffel_api_key or "").strip()
        self.base_url = settings.duffel_base_url.rstrip("/") or "https://api.duffel.com"
        self.api_version = settings.duffel_api_version or "v2"
        self.client = httpx.AsyncClient(timeout=30.0)

    def _check_key(self) -> None:
        if not self.api_key:
            raise DuffelException(
                "DUFFEL_API_KEY ไม่ได้ตั้งค่า — สมัครที่ https://duffel.com แล้วใส่ใน .env"
            )

    @property
    def is_test_mode(self) -> bool:
        return self.api_key.startswith("duffel_test_")

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Duffel-Version": self.api_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def close(self) -> None:
        try:
            await self.client.aclose()
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # ✈️ เที่ยวบิน (Air)
    # -------------------------------------------------------------------------

    async def search_flight_offers(
        self,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int = 1,
        children: int = 0,
        infants: int = 0,
        cabin_class: Optional[str] = None,
        return_date: Optional[str] = None,
        non_stop: bool = False,
        max_price: Optional[float] = None,
        max_results: int = 10,
    ) -> List[Dict[str, Any]]:
        """
        ค้นหาเที่ยวบินผ่าน Duffel Offer Requests API
        คืนผลลัพธ์เป็น list ของ dict ที่มีโครงสร้างแบบ Amadeus flight-offer
        (เพื่อให้ _normalize_flight() ใน data_aggregator.py ใช้ได้โดยไม่ต้องแก้)
        """
        self._check_key()

        slices = [{"origin": origin, "destination": destination, "departure_date": departure_date}]
        if return_date:
            slices.append({"origin": destination, "destination": origin, "departure_date": return_date})

        passengers: List[Dict[str, Any]] = [{"type": "adult"} for _ in range(max(1, adults))]
        passengers += [{"type": "child"} for _ in range(max(0, children))]
        passengers += [{"type": "infant_without_seat"} for _ in range(max(0, infants))]

        body: Dict[str, Any] = {
            "data": {
                "slices": slices,
                "passengers": passengers,
                "max_connections": 0 if non_stop else 1,
            }
        }
        cabin_map = {
            "ECONOMY": "economy",
            "PREMIUM_ECONOMY": "premium_economy",
            "BUSINESS": "business",
            "FIRST": "first",
        }
        if cabin_class:
            mapped = cabin_map.get(str(cabin_class).upper())
            if mapped:
                body["data"]["cabin_class"] = mapped

        try:
            logger.info(
                f"🔍 Duffel Flight Search ({'test' if self.is_test_mode else 'live'}): "
                f"{origin} → {destination} on {departure_date}"
                + (f" (return {return_date})" if return_date else "")
            )
            resp = await self.client.post(
                f"{self.base_url}/air/offer_requests",
                params={"return_offers": "true", "supplier_timeout": 20000},
                json=body,
                headers=self._headers(),
            )
            if resp.status_code >= 400:
                logger.error(f"❌ Duffel offer_requests error {resp.status_code}: {resp.text[:800]}")
                resp.raise_for_status()

            payload = resp.json().get("data", {})
            offers = payload.get("offers") or []
            logger.info(f"✅ Duffel returned {len(offers)} flight offers for {origin} → {destination}")

            if max_price:
                before = len(offers)
                offers = [o for o in offers if _safe_float(o.get("total_amount")) <= float(max_price)]
                if len(offers) < before:
                    logger.info(f"💰 Filtered {before - len(offers)} Duffel offers exceeding max_price={max_price}")

            offers = offers[:max_results]
            return [self._offer_to_amadeus_shape(o) for o in offers]
        except httpx.HTTPStatusError:
            raise
        except Exception as e:
            logger.error(f"Duffel flight search failed: {e}", exc_info=True)
            return []

    @staticmethod
    def _offer_to_amadeus_shape(offer: Dict[str, Any]) -> Dict[str, Any]:
        """แปลง Duffel offer object ให้มีหน้าตาแบบ Amadeus flight-offer (field names ตรงกับที่ _normalize_flight ใช้)"""
        itineraries = []
        for sl in offer.get("slices") or []:
            segments = []
            for seg in sl.get("segments") or []:
                op_carrier = seg.get("operating_carrier") or seg.get("marketing_carrier") or {}
                flight_number = (
                    seg.get("operating_carrier_flight_number")
                    or seg.get("marketing_carrier_flight_number")
                    or seg.get("flight_number")
                )
                origin_info = seg.get("origin") or {}
                dest_info = seg.get("destination") or {}
                segments.append({
                    "carrierCode": op_carrier.get("iata_code") or op_carrier.get("name"),
                    "number": flight_number,
                    "departure": {
                        "iataCode": origin_info.get("iata_code"),
                        "at": seg.get("departing_at"),
                    },
                    "arrival": {
                        "iataCode": dest_info.get("iata_code"),
                        "at": seg.get("arriving_at"),
                    },
                    "duration": seg.get("duration"),
                })
            itineraries.append({
                "duration": sl.get("duration"),
                "segments": segments,
            })

        # cabin class / baggage: ดึงจาก passenger cabin แรกที่เจอใน segments (best-effort)
        cabin = None
        baggage: Dict[str, Any] = {}
        for sl in offer.get("slices") or []:
            for seg in sl.get("segments") or []:
                for p in seg.get("passengers") or []:
                    if not cabin and p.get("cabin_class"):
                        cabin = str(p["cabin_class"]).upper()
                    bags = p.get("baggages") or []
                    if bags and not baggage:
                        checked = next((b for b in bags if b.get("type") == "checked"), bags[0])
                        qty = checked.get("quantity")
                        if qty:
                            baggage = {"quantity": qty}
                if cabin and baggage:
                    break

        pay_req = offer.get("payment_requirements") or {}

        return {
            "id": offer.get("id"),
            "price": {
                "total": offer.get("total_amount"),
                "grandTotal": offer.get("total_amount"),
                "currency": offer.get("total_currency"),
            },
            "itineraries": itineraries,
            "travelerPricings": [{
                "fareDetailsBySegment": [{
                    "cabin": cabin or "ECONOMY",
                    "includedCheckedBags": baggage,
                }]
            }],
            "pricingOptions": {
                # Duffel ไม่มีฟิลด์นี้ตรงๆ — ใช้ requires_instant_payment เป็นตัวประมาณความยืดหยุ่น (อนุรักษ์นิยม)
                "refundableFare": False,
                "noRestrictionFare": not pay_req.get("requires_instant_payment", True),
            },
            "_source": "duffel",
            "_duffel_offer_id": offer.get("id"),
            # Duffel ต้องใช้ passenger id ที่ Duffel เป็นคนออกให้ตอน offer_request (ผูกกับ offer นี้โดยเฉพาะ)
            # ห้ามสร้าง id เองตอนสั่งจอง ไม่งั้นจะได้ 422 "Linked record(s) not found"
            "_duffel_passenger_ids": [p.get("id") for p in (offer.get("passengers") or []) if p.get("id")],
            "_duffel_live_mode": offer.get("live_mode"),
            "_duffel_requires_instant_payment": pay_req.get("requires_instant_payment"),
            "_duffel_payment_required_by": pay_req.get("payment_required_by"),
        }

    async def create_flight_order(
        self,
        flight_offer: Dict[str, Any],
        travelers: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        สร้างคำสั่งจองเที่ยวบินจริงผ่าน Duffel (test mode = sandbox, ไม่คิดเงินจริง)

        รับ flight_offer แบบ "Amadeus-shaped" ที่ได้จาก search_flight_offers() (มี _duffel_offer_id ฝังอยู่)
        เพื่อให้ app/api/booking.py เรียกด้วยรูปแบบเดิมโดยไม่ต้องแก้โค้ด

        คืนค่าในรูปแบบ {"data": {"id": ..., "booking_reference": ...}} ให้ตรงกับที่ booking.py คาดหวัง
        (result["data"]["id"])
        """
        self._check_key()

        offer_id = flight_offer.get("_duffel_offer_id") or flight_offer.get("id")
        if not offer_id or not str(offer_id).startswith("off_"):
            raise DuffelException(f"Invalid Duffel offer id for booking: {offer_id!r}")

        # Duffel ต้องใช้ passenger id ที่ Duffel ออกให้ตอน offer_request เอง (ผูกกับ offer นี้)
        # ถ้าใช้ id ที่เราสร้างเอง (เช่น "pas_0" เฉยๆ) จะได้ 422 "Linked record(s) not found"
        real_ids: List[str] = flight_offer.get("_duffel_passenger_ids") or []
        if not real_ids:
            raise DuffelException(
                "Flight offer ไม่มี Duffel passenger id ที่ผูกไว้ (offer อาจหมดอายุ) — ต้องค้นหาใหม่ก่อนจอง"
            )

        passengers = []
        for i, t in enumerate(travelers):
            name = t.get("name") or {}
            dob = t.get("dateOfBirth") or "1990-01-01"
            gender_raw = str(t.get("gender") or "M").upper()
            passenger_id = real_ids[i] if i < len(real_ids) else real_ids[-1]
            passengers.append({
                "id": passenger_id,
                "given_name": name.get("firstName") or "Traveler",
                "family_name": name.get("lastName") or f"Adult{i + 1}",
                "born_on": dob,
                "gender": "m" if gender_raw.startswith("M") else "f",
                "title": "mr" if gender_raw.startswith("M") else "mrs",
                "email": t.get("email") or "guest@example.com",
                "phone_number": t.get("phone") or "+66800000000",
            })

        requires_instant = bool(flight_offer.get("_duffel_requires_instant_payment"))
        order_body: Dict[str, Any] = {
            "data": {
                "type": "hold" if not requires_instant else "instant",
                "selected_offers": [offer_id],
                "passengers": passengers,
            }
        }
        # instant-payment offers ในโหมด test มักไม่มี test balance ให้จ่ายจริง — ไม่ใส่ payments
        # และปล่อยให้ Duffel ตอบ error ที่ชัดเจนแทนการเดี้ยงเงียบๆ (booking.py จับ per-segment exception อยู่แล้ว)

        try:
            resp = await self.client.post(
                f"{self.base_url}/air/orders",
                json=order_body,
                headers=self._headers(),
            )
            if resp.status_code >= 400:
                logger.error(f"❌ Duffel create order error {resp.status_code}: {resp.text[:800]}")
                resp.raise_for_status()
            data = resp.json().get("data", {})
            logger.info(
                f"✅ Duffel order created: {data.get('id')} (PNR: {data.get('booking_reference')}, "
                f"mode={'test' if self.is_test_mode else 'live'})"
            )
            return {"data": {"id": data.get("id"), "booking_reference": data.get("booking_reference"), **data}}
        except Exception as e:
            logger.error(f"Failed to create Duffel flight order: {e}")
            raise DuffelException(f"Failed to create flight order: {str(e)}")

    # -------------------------------------------------------------------------
    # 🏨 ที่พัก (Stays) — ค้นหาข้อมูลจริง; การจองยังเป็น best-effort (ดู create_hotel_booking)
    # -------------------------------------------------------------------------

    async def search_stays(
        self,
        lat: float,
        lng: float,
        check_in: str,
        check_out: str,
        guests: int = 1,
        radius_km: int = 5,
        max_results: int = 15,
    ) -> List[Dict[str, Any]]:
        """
        ค้นหาที่พักผ่าน Duffel Stays Search API
        คืนผลลัพธ์เป็น list ของ dict ที่มีโครงสร้างแบบ Amadeus hotel-offer
        (เพื่อให้ _normalize_hotel() ใน data_aggregator.py ใช้ได้โดยไม่ต้องแก้)
        """
        self._check_key()

        body = {
            "data": {
                "location": {
                    "radius": radius_km,
                    "geographic_coordinates": {"latitude": lat, "longitude": lng},
                },
                "check_in_date": check_in,
                "check_out_date": check_out,
                "guests": [{"type": "adult"} for _ in range(max(1, guests))],
                "rooms": 1,
            }
        }

        try:
            logger.info(f"🔍 Duffel Stays Search: lat={lat},lng={lng} {check_in}→{check_out}")
            resp = await self.client.post(
                f"{self.base_url}/v2/search/stays-search",
                json=body,
                headers=self._headers(),
            )
            if resp.status_code >= 400:
                logger.error(f"❌ Duffel stays-search error {resp.status_code}: {resp.text[:800]}")
                resp.raise_for_status()

            results = resp.json().get("data", {}).get("results") or []
            logger.info(f"✅ Duffel returned {len(results)} stay results")
            results = results[:max_results]
            return [self._stay_result_to_amadeus_shape(r) for r in results]
        except httpx.HTTPStatusError:
            raise
        except Exception as e:
            logger.error(f"Duffel stays search failed: {e}", exc_info=True)
            return []

    @staticmethod
    def _stay_result_to_amadeus_shape(result: Dict[str, Any]) -> Dict[str, Any]:
        """แปลง Duffel stays search result ให้มีหน้าตาแบบ Amadeus hotel-offer"""
        acc = result.get("accommodation") or {}
        location = acc.get("location") or {}
        address = location.get("address") or {}
        line1 = address.get("line_one") or address.get("city_name") or acc.get("name") or ""

        cheapest_amount = (
            result.get("cheapest_rate_total_amount")
            or acc.get("cheapest_rate_total_amount")
            or (result.get("cheapest_rate") or {}).get("total_amount")
        )
        cheapest_currency = (
            result.get("cheapest_rate_currency")
            or acc.get("cheapest_rate_currency")
            or (result.get("cheapest_rate") or {}).get("total_currency")
            or "THB"
        )

        amenities_raw = acc.get("amenities") or []
        amenities = [
            (a.get("type") or a.get("description") or "") if isinstance(a, dict) else str(a)
            for a in amenities_raw
        ]

        return {
            "hotel": {
                "hotelId": acc.get("id") or result.get("id") or "unknown_duffel_stay",
                "name": acc.get("name") or "Unknown Hotel",
                "chainCode": (acc.get("chain") or {}).get("name") if isinstance(acc.get("chain"), dict) else None,
                "rating": acc.get("rating") or acc.get("review_score"),
                "address": {"lines": [line1] if line1 else [""]},
                "amenities": [a for a in amenities if a],
            },
            "offers": [{
                "price": {
                    "total": cheapest_amount,
                    "currency": cheapest_currency,
                }
            }] if cheapest_amount else [],
            "_source": "duffel",
            "_duffel_search_result_id": result.get("id"),
            "_duffel_accommodation_id": acc.get("id"),
        }

    async def create_hotel_booking(self, hotel_offer: Dict[str, Any], guests: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        การจองที่พักผ่าน Duffel Stays ต้องผ่านขั้นตอน quote (ยืนยันเรทจริง) ก่อนสร้าง booking จริง
        ซึ่งซับซ้อนกว่าการค้นหา — ยังไม่ implement เต็มรูปแบบในรอบนี้
        คืน error ที่ชัดเจนแทนการเดี้ยงเงียบๆ — booking.py จะข้าม hotel นี้ไปแต่ไม่ทำให้การจองทั้งหมดล้ม
        """
        raise DuffelException(
            "Duffel Stays booking (create order) ยังไม่รองรับในระบบนี้ — "
            "ค้นหาที่พัก (search) ใช้ข้อมูลจริงจาก Duffel ได้แล้ว แต่การจองที่พักยังต้องทำ manual หรือรอ implement เพิ่ม"
        )


def _safe_float(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# Global instance (lazy)
_duffel_client: Optional[DuffelClient] = None


def get_duffel_client() -> DuffelClient:
    global _duffel_client
    if _duffel_client is None:
        _duffel_client = DuffelClient()
    return _duffel_client
