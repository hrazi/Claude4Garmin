"""Official Personal API for verified fields; legacy access for remaining data."""

import threading
import time
from datetime import datetime, timezone

import httpx


class PersonalAPIError(RuntimeError):
    def __init__(self, message: str, *, unavailable: bool = False):
        super().__init__(message)
        self.unavailable = unavailable


def _value(obj: dict, path: str):
    for key in path.split("."):
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


class PersonalGarmin:
    HOST = "https://personal.connectapi.garmin.com"

    def __init__(self, key: str, *, transport=None):
        self._key = key
        self._http = httpx.Client(timeout=40, follow_redirects=False, transport=transport)
        self._token = None
        self._expires = 0
        self._lock = threading.RLock()
        self._daily = {}

    def _authenticate(self) -> None:
        try:
            response = self._http.post(
                self.HOST + "/personalapitoken-service/personal-api/personal-api-key/token",
                headers={"Authorization": "ApiKey " + self._key, "Accept": "*/*"},
            )
        except httpx.HTTPError:
            raise PersonalAPIError("Personal API token request failed", unavailable=True) from None
        if response.status_code != 200 or not response.text.strip():
            raise PersonalAPIError(f"Personal API token HTTP {response.status_code}", unavailable=True)
        self._token = response.text.strip()
        # Official tokens last 24h; renew early. Key expiry/revocation is also
        # handled by a single 401 retry. Never save the key or bearer to disk.
        self._expires = time.monotonic() + 23 * 3600

    def _get(self, path: str, params: dict | None = None):
        with self._lock:
            for attempt in range(2):
                if not self._token or time.monotonic() >= self._expires:
                    self._authenticate()
                try:
                    response = self._http.get(
                        self.HOST + path, params=params,
                        headers={"Authorization": "Bearer " + self._token},
                    )
                except httpx.HTTPError:
                    raise PersonalAPIError("Personal API request failed", unavailable=True) from None
                if response.status_code == 401 and attempt == 0:
                    self._token = None
                    continue
                if response.status_code != 200:
                    raise PersonalAPIError(f"Personal API HTTP {response.status_code}",
                                           unavailable=response.status_code in (401, 403, 429)
                                           or response.status_code >= 500)
                try:
                    return response.json()
                except ValueError:
                    raise PersonalAPIError("Invalid Personal API response") from None

    def prefetch_daily(self, dates: list[str]) -> None:
        with self._lock:
            self._daily.clear()
            if not dates:
                return
            response = self._get("/usersummary-service/v2/dailysummaries",
                                 {"startDate": min(dates), "endDate": max(dates)})
            if not isinstance(response, dict) or not isinstance(response.get("data"), list):
                raise PersonalAPIError("Invalid daily summaries response")
            for row in response["data"]:
                if isinstance(row, dict) and row.get("calendarDate") in dates:
                    self._daily[row["calendarDate"]] = row

    def get_stats(self, day: str) -> dict:
        with self._lock:
            if day not in self._daily:
                # Missing rows are not evidence of zero steps or zero stress.
                response = self._get("/usersummary-service/v2/dailysummaries",
                                     {"startDate": day, "endDate": day})
                for entry in response.get("data", []) if isinstance(response, dict) else []:
                    if isinstance(entry, dict) and entry.get("calendarDate") == day:
                        self._daily[day] = entry
            row = self._daily.get(day)
            if row is None:
                raise PersonalAPIError("Missing daily row")
            fields = {
                "totalSteps": "movement.steps.value",
                "totalKilocalories": "calories.burnedTotal",
                "activeKilocalories": "calories.burnedActive",
                "averageStressLevel": "stress.avgLevel",
                "maxStressLevel": "stress.maxLevel",
                "bodyBatteryMostRecentValue": "bodyBattery.latestValue",
                "restingHeartRate": "heartRate.restingValue",
                "totalDistanceMeters": "movement.steps.distanceInMeters",
            }
            return {key: _value(row, path) for key, path in fields.items()}

    def get_sleep_data(self, day: str) -> dict:
        dto = self._get("/sleep-service/sleep/dailySleep", {"date": day})
        if not isinstance(dto, dict) or dto.get("calendarDate") != day:
            raise PersonalAPIError("Missing or invalid sleep record")
        for field in ("sleepStartTimestampLocal", "sleepEndTimestampLocal"):
            value = dto.get(field)
            if isinstance(value, str):
                try:
                    # Local fields represent wall-clock time, not UTC instants.
                    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
                    dto[field] = int(parsed.replace(tzinfo=timezone.utc).timestamp() * 1000)
                except ValueError:
                    raise PersonalAPIError("Invalid sleep timestamp") from None
        return {"dailySleepDTO": dto}

    def get_hrv_data(self, day: str) -> dict:
        result = self._get("/hrv-service/hrv/" + day)
        if not isinstance(result, dict) or not isinstance(result.get("hrvSummary"), dict):
            raise PersonalAPIError("Missing or invalid HRV record")
        return result

    def get_heart_rates(self, day: str) -> dict:
        result = self._get("/wellness-service/wellness/dailyHeartRate", {"date": day})
        if not isinstance(result, dict) or not isinstance(result.get("heartRateValues"), list):
            raise PersonalAPIError("Missing or invalid heart-rate time series")
        return result

    def get_activities(self, start: int, limit: int) -> list:
        result = self._get("/activitylist-service/activities/search/activities",
                           {"start": start, "limit": limit})
        if not isinstance(result, list) or any(
                not isinstance(row, dict) or not row.get("activityId") for row in result):
            raise PersonalAPIError("Invalid activity list")
        return result


class HybridGarmin:
    def __init__(self, legacy, personal: PersonalGarmin):
        self._legacy = legacy
        self._personal = personal
        self.source_counts = {"personal": 0, "legacy_fallback": 0}
        self.fallback_reasons = {}
        self._personal_unavailable = False

    def __getattr__(self, name):
        return getattr(self._legacy, name)

    def prefetch_daily(self, dates: list[str]) -> None:
        self._personal_unavailable = False
        try:
            self._personal.prefetch_daily(dates)
        except PersonalAPIError as error:
            self._personal_unavailable = error.unavailable
            self.fallback_reasons[str(error)] = self.fallback_reasons.get(str(error), 0) + 1

    def _read(self, method: str, *args):
        if not self._personal_unavailable:
            try:
                value = getattr(self._personal, method)(*args)
                self.source_counts["personal"] += 1
                return value
            except PersonalAPIError as error:
                # Avoid hammering a denied/rate-limited endpoint during a backfill.
                # Retry the official service at the next refresh.
                self._personal_unavailable = error.unavailable
                self.fallback_reasons[str(error)] = self.fallback_reasons.get(str(error), 0) + 1
        self.source_counts["legacy_fallback"] += 1
        return getattr(self._legacy, method)(*args)

    def get_stats(self, day: str) -> dict:
        return self._read("get_stats", day)

    def get_sleep_data(self, day: str) -> dict:
        return self._read("get_sleep_data", day)

    def get_sleep_details(self, day: str) -> dict:
        # The Personal sleep DTO omits the overnight pulse series and skin temperature.
        return self._legacy.get_sleep_data(day)

    def get_hrv_data(self, day: str) -> dict:
        return self._read("get_hrv_data", day)

    def get_heart_rates(self, day: str) -> dict:
        return self._read("get_heart_rates", day)

    def get_activities(self, start: int, limit: int) -> list:
        return self._read("get_activities", start, limit)


def hybrid_if_enabled(legacy):
    from . import credentials_manager as cm, settings_manager as sm
    if not sm.load_settings().get("garmin_personal_api_enabled", False):
        return legacy
    key = cm.load_credential("garmin_personal_api_key")
    if not key:
        return legacy
    return HybridGarmin(legacy, PersonalGarmin(key))
