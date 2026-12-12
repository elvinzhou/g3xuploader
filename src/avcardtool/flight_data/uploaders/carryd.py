"""
Carryd flight data uploader.

Pushes flight time data (Hobbs and engine tach) to the Carryd maintenance
tracking platform via its public API.
"""

import json
import logging
import requests
from pathlib import Path
from typing import Optional

from avcardtool.flight_data.base import FlightData, FlightDataUploader, UploadResult
from avcardtool.flight_data.base.uploader import network_failure

logger = logging.getLogger(__name__)

CARRYD_BASE_URL = "https://carryd.app"


def _with_utc_offset(timestamp: Optional[str], utc_offset: Optional[str]) -> Optional[str]:
    """
    Add the log's UTC offset to a local ISO timestamp ("2026-09-17T16:27:01"
    + "-07:00"). Without it Carryd's server reads the time as UTC. Leaves
    dates, timestamps that already carry a zone, and unknown offsets alone.
    """
    if not timestamp or not utc_offset or "T" not in timestamp:
        return timestamp
    time_part = timestamp.split("T", 1)[1]
    if time_part.endswith("Z") or "+" in time_part or "-" in time_part:
        return timestamp
    return timestamp + utc_offset


class CarrydUploader(FlightDataUploader):
    """
    Upload flight time data to Carryd.

    Sends Hobbs (total airframe time) and engine tach times to the Carryd
    API after each flight. Engine logbook UUIDs must be configured in advance
    (find them under Logbook → Settings in the Carryd dashboard).

    Configuration:
        enabled: bool - Enable/disable this uploader
        api_key: str - Carryd API key (format: eab_...)
        aircraft_id: str - Aircraft UUID. Takes precedence over registration
            when supplied; useful when multiple aircraft share a tail number.
        engine_logbooks: list[str] - Ordered list of engine logbook UUIDs.
            Index 0 is the primary engine. Omit to update only total time.
        base_url: str - Carryd server (default https://carryd.app); point it
            at a staging or local server to test without touching real data.
    """

    SERVICE_NAME = "Carryd"

    def __init__(self, config: dict):
        super().__init__(config)
        self.api_key = config.get('api_key', '')
        self.aircraft_id: str = config.get('aircraft_id', '')
        self.engine_logbooks: list = config.get('engine_logbooks', [])
        self.base_url: str = (config.get('base_url') or CARRYD_BASE_URL).rstrip('/')

    # def get_current_times(
    #     self,
    #     registration: Optional[str] = None,
    # ) -> Optional[dict]:
    #     """
    #     Fetch the aircraft's current recorded times from Carryd.
    #
    #     Future API — endpoint not yet implemented on the Carryd side.
    #     Anticipated shape:
    #       GET /api/v1/aircraft/<id>          (when self.aircraft_id is set)
    #       GET /api/v1/aircraft?registration= (fallback)
    #     Expected response: {
    #       "aircraft": {
    #         "id": "...",
    #         "registration": "N12345",
    #         "totalTime": 110.4,
    #         "engineTimes": {"<logbook-uuid>": 98.2}
    #       }
    #     }
    #
    #     Returns:
    #         dict with 'totalTime' and 'engineTimes', or None if unavailable.
    #     """
    #     if not self.api_key:
    #         return None
    #     try:
    #         if self.aircraft_id:
    #             url = f"{CARRYD_BASE_URL}/api/v1/aircraft/{self.aircraft_id}"
    #         elif registration:
    #             url = f"{CARRYD_BASE_URL}/api/v1/aircraft?registration={registration}"
    #         else:
    #             return None
    #         resp = requests.get(
    #             url,
    #             headers={"Authorization": f"Bearer {self.api_key}"},
    #             timeout=15,
    #         )
    #         if resp.status_code == 200:
    #             aircraft = resp.json().get('aircraft', {})
    #             return {
    #                 'totalTime': aircraft.get('totalTime'),
    #                 'engineTimes': aircraft.get('engineTimes', {}),
    #             }
    #     except Exception as e:
    #         logger.warning(f"Carryd get_current_times failed: {e}")
    #     return None

    def network_hosts(self) -> tuple:
        from urllib.parse import urlparse
        host = urlparse(self.base_url).hostname
        return (host,) if host else ()

    def authenticate(self) -> bool:
        if not self.api_key:
            logger.error("Carryd API key not configured")
            return False
        return True

    def upload_flight(
        self,
        flight_data: FlightData,
        analysis_results: Optional[dict] = None
    ) -> UploadResult:
        """
        Upload flight time to Carryd.

        Maps Hobbs ending hours to totalTime and tach ending hours to
        engineTimes using the configured logbook UUIDs.

        Args:
            flight_data: Parsed flight data
            analysis_results: Dictionary from FlightDataAnalyzer.analyze_summary

        Returns:
            UploadResult with success status and details
        """
        if not self.enabled:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="Carryd upload not enabled"
            )

        if not analysis_results:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="No analysis results provided"
            )

        hobbs = analysis_results.get('hobbs')
        if not hobbs:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="No Hobbs data in analysis results"
            )

        registration = analysis_results.get('aircraft_ident')
        if not registration and not self.aircraft_id:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="No aircraft registration in analysis results"
            )

        # Build engineTimes from tach result and configured logbook UUIDs
        engine_times = {}
        tach = analysis_results.get('tach')
        if tach and self.engine_logbooks:
            engine_times[self.engine_logbooks[0]] = round(tach['ending_hours'], 2)

        # Prefer wheels-off time for recordedAt, fall back to out_time then date
        recorded_at = None
        oooi = analysis_results.get('oooi')
        if oooi:
            recorded_at = oooi.get('off_time') or oooi.get('out_time')
        if not recorded_at:
            recorded_at = analysis_results.get('date')
        recorded_at = _with_utc_offset(recorded_at, analysis_results.get('utc_offset'))

        # aircraftId takes precedence over registration when both are available
        payload: dict = {"totalTime": round(hobbs['ending_hours'], 2)}
        if self.aircraft_id:
            payload["aircraftId"] = self.aircraft_id
        else:
            payload["registration"] = registration
        if engine_times:
            payload["engineTimes"] = engine_times
        if recorded_at:
            payload["recordedAt"] = recorded_at

        if self.debug:
            debug_filename = f"carryd_{Path(flight_data.file_path).stem}.json"
            self._save_debug_payload(debug_filename, json.dumps(payload, indent=2, default=str))
            logger.info(f"[DEBUG] Carryd payload saved: {debug_filename}")

        if not self.api_key:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="Carryd API key not configured"
            )

        if self.dry_run:
            return self._dry_run_result(self.SERVICE_NAME, json.dumps(payload, default=str))

        # Uncomment once GET /api/v1/aircraft is available to skip redundant pushes.
        # current = self.get_current_times(registration=registration)
        # if current is not None:
        #     times_match = current.get('totalTime') == payload['totalTime']
        #     engines_match = all(
        #         current.get('engineTimes', {}).get(k) == v
        #         for k, v in payload.get('engineTimes', {}).items()
        #     )
        #     if times_match and engines_match:
        #         logger.info("Carryd: times already current, skipping upload")
        #         return UploadResult(
        #             success=True,
        #             service=self.SERVICE_NAME,
        #             message="Already current (no update needed)",
        #         )

        try:
            response = requests.post(
                f"{self.base_url}/api/v1/flight-times",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=30
            )

            body = {}
            try:
                body = response.json()
            except Exception:
                pass

            if response.status_code == 200 and body.get('success'):
                aircraft = body.get('aircraft', {})
                logger.info(
                    f"Carryd upload successful: {aircraft.get('registration')} "
                    f"total time {aircraft.get('totalTime')}"
                )
                return UploadResult(
                    success=True,
                    service=self.SERVICE_NAME,
                    message="Upload successful",
                    metadata={"aircraft": aircraft}
                )
            elif response.status_code == 409:
                # Carryd refuses times lower than it already has — this card is
                # older than the last upload. Expected after re-reading an old
                # card, so a warning, and nothing on Carryd changed.
                error = body.get('error') or response.text
                logger.warning(f"Carryd kept its newer times: {error}")
                return UploadResult(
                    success=False,
                    service=self.SERVICE_NAME,
                    message=f"Not updated — Carryd already has newer times ({error})",
                    metadata={"stale": True},
                )
            else:
                error = body.get('error') or response.text
                error_msg = f"Upload failed: {response.status_code} - {error}"
                logger.error(f"Carryd {error_msg}")
                return UploadResult(
                    success=False,
                    service=self.SERVICE_NAME,
                    message=error_msg
                )

        except Exception as e:
            result = network_failure(self.SERVICE_NAME, e)
            logger.error(f"Carryd {result.message}")
            return result
