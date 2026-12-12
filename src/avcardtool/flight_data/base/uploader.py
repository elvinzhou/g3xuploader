"""
Abstract base class for flight data uploaders.

This module defines the interface that all upload service integrations must implement.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Dict, Any, Union
import logging

from avcardtool.flight_data.base.processor import FlightData

logger = logging.getLogger(__name__)


@dataclass
class UploadResult:
    """Result of an upload operation."""
    success: bool
    message: str
    service: Optional[str] = None
    upload_id: Optional[str] = None
    url: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}

    @property
    def retry(self) -> bool:
        """True if the upload failed only because the service could not be reached."""
        return bool(self.metadata.get('retry'))


def is_network_error(exc: BaseException) -> bool:
    """
    True if ``exc`` means the service could not be reached (no DNS, no route,
    connection refused or timed out), as opposed to the service refusing the
    upload. Such uploads are retried the next time the logs are read.
    """
    try:
        import requests
        if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.Timeout)):
            return True
    except ImportError:  # pragma: no cover
        pass
    import socket
    return isinstance(exc, (socket.gaierror, socket.timeout, ConnectionError, TimeoutError))


def network_failure(service: str, exc: BaseException) -> "UploadResult":
    """The result for an upload that raised ``exc``; marked for retry when it is a network error."""
    retry = is_network_error(exc)
    return UploadResult(
        success=False,
        service=service,
        message=("Network unavailable (will retry): " if retry else "Upload error: ") + str(exc),
        metadata={'retry': True} if retry else {},
    )


class FlightDataUploader(ABC):
    """
    Abstract base class for flight data uploaders.

    Each upload service (CloudAhoy, FlySto, etc.) implements this interface.

    Example:
        class CloudAhoyUploader(FlightDataUploader):
            def __init__(self, config):
                self.api_token = config.get('api_token')

            def authenticate(self):
                # Verify API token
                ...

            def upload_flight(self, flight_data, analysis_results):
                # Upload to CloudAhoy
                ...
    """

    # Hostnames the uploader talks to; auto-process waits for these to resolve
    # before uploading (a card read at boot can run before the network is up).
    HOSTS: tuple = ()

    def __init__(self, config: Dict[str, Any]):
        """
        Initialize uploader with configuration.

        Args:
            config: Configuration dictionary for this uploader
        """
        self.config = config
        self.enabled = config.get('enabled', False)
        self.debug = config.get('debug', False)
        self.data_dir = config.get('data_dir', '/var/lib/avcardtool')
        # Dry run: build and save the payload (as debug mode does) but
        # return before any network request.
        self.dry_run = config.get('dry_run', False)
        if self.dry_run:
            self.debug = True

    @abstractmethod
    def authenticate(self) -> bool:
        """
        Authenticate with the upload service.

        Returns:
            True if authentication successful

        Raises:
            AuthenticationError: If authentication fails
        """
        pass

    @abstractmethod
    def upload_flight(
        self,
        flight_data: FlightData,
        analysis_results: Optional[Dict[str, Any]] = None
    ) -> UploadResult:
        """
        Upload flight data to the service.

        Args:
            flight_data: Parsed flight data
            analysis_results: Optional analysis results (Hobbs/Tach/OOOI)

        Returns:
            UploadResult with status and details

        Raises:
            UploadError: If upload fails
        """
        pass

    def network_hosts(self) -> tuple:
        """Hostnames this uploader needs to reach (empty for local-only uploaders)."""
        return tuple(self.HOSTS)

    def is_enabled(self) -> bool:
        """Check if uploader is enabled in configuration."""
        return self.enabled

    def get_name(self) -> str:
        """
        Get human-readable name for this uploader.

        Returns:
            Uploader name (e.g., "CloudAhoy")
        """
        return self.__class__.__name__.replace("Uploader", "")

    def validate_config(self) -> bool:
        """
        Validate uploader configuration.

        Returns:
            True if configuration is valid

        Raises:
            ValueError: If configuration is invalid
        """
        return True

    def supports_format(self, format_type: str) -> bool:
        """
        Check if uploader supports a specific data format.

        Args:
            format_type: Format type (e.g., 'csv', 'gpx', 'kml')

        Returns:
            True if format is supported
        """
        return False

    def prepare_upload_data(
        self,
        flight_data: FlightData,
        analysis_results: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Prepare data for upload in service-specific format.

        Args:
            flight_data: Parsed flight data
            analysis_results: Optional analysis results

        Returns:
            Dictionary with data in service-specific format
        """
        data = {
            'aircraft_ident': flight_data.metadata.aircraft_ident,
            'date': flight_data.metadata.date,
            'duration_seconds': flight_data.duration_seconds,
            'max_altitude_ft': flight_data.max_altitude_ft,
            'max_ground_speed_kts': flight_data.max_ground_speed_kts,
        }

        if analysis_results:
            data.update(analysis_results)

        return data

    def _save_debug_payload(self, filename: str, content: Union[bytes, str]) -> None:
        """
        Save a payload to the debug directory for inspection.

        Args:
            filename: Name of the file to save (e.g. 'flysto_log.zip')
            content: Bytes or string content to write
        """
        try:
            debug_dir = Path(self.data_dir) / 'debug'
            debug_dir.mkdir(parents=True, exist_ok=True)
            dest = debug_dir / filename
            mode = 'wb' if isinstance(content, bytes) else 'w'
            with open(dest, mode) as f:
                f.write(content)
            logger.debug(f"[DEBUG] Saved payload to {dest}")
        except Exception as e:
            logger.warning(f"Could not save debug payload: {e}")

    def _dry_run_result(self, service: str, detail: str = "") -> UploadResult:
        """Result returned in place of a real upload when dry_run is set."""
        message = "Dry run — not sent"
        if detail:
            message += f" ({detail})"
        logger.info(f"[DRY RUN] {service}: {message}")
        return UploadResult(success=True, service=service, message=message,
                            metadata={'dry_run': True})

    def should_upload(self, flight_data: FlightData) -> bool:
        """
        Determine if this flight should be uploaded.

        Override to implement service-specific filtering logic.

        Args:
            flight_data: Parsed flight data

        Returns:
            True if flight should be uploaded
        """
        return True


class AuthenticationError(Exception):
    """Raised when authentication with upload service fails."""
    pass


class UploadError(Exception):
    """Raised when upload to service fails."""
    pass


class DuplicateFlightError(UploadError):
    """Raised when flight has already been uploaded."""
    pass
