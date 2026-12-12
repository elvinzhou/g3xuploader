"""
FlySto flight data uploader.

Uploads flight data to FlySto using OAuth2 authentication.
"""

import json
import logging
import os
import time
import zipfile
import tempfile
import requests
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from avcardtool.flight_data.base import FlightData, FlightDataUploader, UploadResult
from avcardtool.flight_data.base.uploader import is_network_error, network_failure

logger = logging.getLogger(__name__)


class FlyStoUploader(FlightDataUploader):
    """
    Upload flight data to FlySto (flysto.net).

    Authentication (recommended): a static API token.
    Generate one at https://www.flysto.net/account/api and set it as
    `api_token`. It is sent as `Authorization: Bearer <token>`; nothing else
    is needed.

    Legacy OAuth2 (client_id / client_secret / refresh_token) is still
    accepted when no api_token is set.

    Configuration:
        enabled: bool - Enable/disable this uploader
        api_token: str - FlySto API token (https://www.flysto.net/account/api)
        check_duplicates: bool - Before uploading, ask FlySto for its most
            recent log and only upload flights dated (UTC) after that day.
            Assumes the card is loaded about once a day. Default True; needs
            api_token. If the query fails the upload is held back and
            retried the next time the card is read.
        client_id, client_secret, redirect_uri, refresh_token:
            legacy OAuth2 settings, only used when api_token is empty
    """

    OAUTH_TOKEN_URL = "https://www.flysto.net/oauth/token"
    UPLOAD_URL = "https://www.flysto.net/public-api/log-upload"
    LOGS_URL = "https://www.flysto.net/public-api/logs"
    SERVICE_NAME = "FlySto"
    HOSTS = ("www.flysto.net",)

    def __init__(self, config: dict):
        """
        Initialize FlySto uploader.

        Args:
            config: Configuration dictionary with OAuth2 credentials
        """
        super().__init__(config)
        self.client_id = config.get('client_id', '')
        self.client_secret = config.get('client_secret', '')
        self.redirect_uri = config.get('redirect_uri', 'http://localhost:8080/callback')
        # Static API token (preferred). When set, OAuth is not used at all.
        self.api_token = (config.get('api_token') or '').strip()
        self.check_duplicates = bool(config.get('check_duplicates', True))
        self._latest_cache: Optional[Tuple[Optional[date], Optional[Dict[str, Any]]]] = None
        # Why the last latest_uploaded() query failed (None if it didn't)
        self._latest_error: Optional[str] = None
        self._latest_error_is_network = False

        # Legacy OAuth tokens - from config or the token file
        self.access_token = config.get('access_token', '')
        self.refresh_token = config.get('refresh_token', '')
        self.token_expires_at = 0

        # Token storage file
        data_dir = config.get('data_dir', '/var/lib/avcardtool')
        self.token_file = Path(data_dir) / 'flysto_tokens.json'

        # Try to load tokens from file if not in config
        if not self.api_token and (not self.access_token or not self.refresh_token):
            self._load_tokens()

    def _load_tokens(self):
        """Load tokens from persistent storage"""
        try:
            if self.token_file.exists():
                with open(self.token_file, 'r') as f:
                    data = json.load(f)
                    self.access_token = data.get('access_token', '')
                    self.refresh_token = data.get('refresh_token', '')
                    self.token_expires_at = data.get('expires_at', 0)
        except Exception as e:
            logger.warning(f"Could not load FlySto tokens: {e}")

    def _save_tokens(self):
        """Save tokens to persistent storage"""
        try:
            self.token_file.parent.mkdir(parents=True, exist_ok=True)

            with open(self.token_file, 'w') as f:
                json.dump({
                    'access_token': self.access_token,
                    'refresh_token': self.refresh_token,
                    'expires_at': self.token_expires_at
                }, f)

            # Secure the token file
            os.chmod(self.token_file, 0o600)
        except Exception as e:
            logger.warning(f"Could not save FlySto tokens: {e}")

    def _refresh_access_token(self) -> bool:
        """Refresh the access token using the refresh token"""
        if not self.refresh_token:
            logger.error("No FlySto refresh token available")
            return False

        try:
            response = requests.post(
                self.OAUTH_TOKEN_URL,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                data={
                    'grant_type': 'refresh_token',
                    'client_id': self.client_id,
                    'client_secret': self.client_secret,
                    'refresh_token': self.refresh_token
                },
                timeout=30
            )

            if response.status_code == 200:
                token_data = response.json()
                self.access_token = token_data.get('access_token', '')
                # Update refresh token if a new one is provided
                if 'refresh_token' in token_data:
                    self.refresh_token = token_data['refresh_token']
                # Calculate expiration time (subtract 60 seconds for safety margin)
                expires_in = token_data.get('expires_in', 3600)
                self.token_expires_at = time.time() + expires_in - 60

                self._save_tokens()
                logger.info("Successfully refreshed FlySto access token")
                return True
            else:
                logger.error(f"Failed to refresh FlySto token: {response.status_code} - {response.text}")
                return False

        except Exception as e:
            logger.error(f"Error refreshing FlySto token: {e}")
            return False

    def _ensure_valid_token(self) -> bool:
        """Ensure we have a valid access token, refreshing if necessary"""
        if self.api_token:
            return True
        if not self.access_token or time.time() >= self.token_expires_at:
            return self._refresh_access_token()
        return True

    def _bearer(self) -> str:
        """The bearer token to send: the API token, else the OAuth access token."""
        return self.api_token or self.access_token

    def authenticate(self) -> bool:
        """
        Verify authentication credentials.

        Returns:
            True if credentials are valid and we can obtain a valid access token
        """
        if self.api_token:
            return True

        if not self.client_id or not self.client_secret:
            logger.error("FlySto api_token not configured (create one at https://www.flysto.net/account/api)")
            return False

        if not self.refresh_token:
            logger.error("FlySto refresh_token not configured. Run OAuth setup first.")
            return False

        return self._ensure_valid_token()

    def get_authorization_url(self) -> str:
        """Get the URL to start the OAuth authorization flow"""
        return (
            f"https://www.flysto.net/oauth/authorize?"
            f"response_type=code&"
            f"client_id={self.client_id}&"
            f"redirect_uri={self.redirect_uri}"
        )

    def exchange_code_for_tokens(self, authorization_code: str) -> Tuple[bool, str]:
        """
        Exchange an authorization code for access and refresh tokens.
        This is used during initial setup.

        Usage:
            1. Open browser to get authorization code
            2. Call this method with the code
            3. Tokens are saved automatically

        Args:
            authorization_code: Authorization code from OAuth callback

        Returns:
            Tuple of (success, message)
        """
        try:
            response = requests.post(
                self.OAUTH_TOKEN_URL,
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                data={
                    'grant_type': 'authorization_code',
                    'client_id': self.client_id,
                    'client_secret': self.client_secret,
                    'code': authorization_code,
                    'redirect_uri': self.redirect_uri
                },
                timeout=30
            )

            if response.status_code == 200:
                token_data = response.json()
                self.access_token = token_data.get('access_token', '')
                self.refresh_token = token_data.get('refresh_token', '')
                expires_in = token_data.get('expires_in', 3600)
                self.token_expires_at = time.time() + expires_in - 60

                self._save_tokens()
                logger.info("Successfully obtained FlySto tokens")
                return True, "Tokens obtained and saved successfully"
            else:
                error_msg = f"Failed to exchange code: {response.status_code} - {response.text}"
                logger.error(error_msg)
                return False, error_msg

        except Exception as e:
            error_msg = f"Error exchanging code for tokens: {e}"
            logger.error(error_msg)
            return False, error_msg

    # ------------------------------------------------------------------
    # "Only upload what's newer than FlySto's latest log"
    # ------------------------------------------------------------------

    @staticmethod
    def _log_date(log: Dict[str, Any]) -> Optional[date]:
        """UTC date of a FlySto log, from its takeoff/landing times (else its 'date')."""
        days = []
        for event in list(log.get('takeoffs') or []) + list(log.get('approaches') or []):
            try:
                t = datetime.fromisoformat(str(event.get('time', '')).replace('Z', '+00:00'))
            except ValueError:
                continue
            if t.tzinfo:
                t = t.astimezone(timezone.utc)
            days.append(t.date())
        if days:
            return max(days)
        try:
            return datetime.strptime(str(log.get('date', '')), '%d %b %Y').date()
        except ValueError:
            return None

    def latest_uploaded(self) -> Tuple[Optional[date], Optional[Dict[str, Any]]]:
        """
        Date (and log) of the most recent flight already on FlySto.

        Looks at the newest page of logs and takes the latest date among them,
        so it doesn't matter whether FlySto orders by flight date or upload
        time. Returns (None, None) if FlySto has no logs or the query fails
        (then ``_latest_error`` says why). A successful answer is cached for
        the lifetime of the uploader; a failure is asked again next time.
        """
        if self._latest_cache is not None:
            return self._latest_cache

        result: Tuple[Optional[date], Optional[Dict[str, Any]]] = (None, None)
        self._latest_error = None
        self._latest_error_is_network = False
        try:
            response = requests.get(
                self.LOGS_URL,
                headers={'Authorization': f'Bearer {self._bearer()}'},
                params={'type': 'all'},
                timeout=30,
            )
            if response.status_code != 200:
                self._latest_error = f"HTTP {response.status_code}"
                logger.warning(f"FlySto log query failed: {self._latest_error}")
                return result  # not cached: try again next time
            best = None
            for log in response.json().get('logs', []):
                d = self._log_date(log)
                if d and (best is None or d > best[0]):
                    best = (d, log)
            if best:
                result = best
        except Exception as e:
            self._latest_error = str(e)
            self._latest_error_is_network = is_network_error(e)
            logger.warning(f"FlySto log query failed: {e}")
            return result

        self._latest_cache = result
        return result

    def already_uploaded(self, flight_data: FlightData) -> Optional[Dict[str, Any]]:
        """
        Return FlySto's latest log if this flight is not newer than it, else None.

        "Newer" means the local log starts on a later UTC day than FlySto's
        most recent log. With no data points, no FlySto logs, or a failed
        query, returns None (i.e. upload).
        """
        if not flight_data.data_points:
            return None
        latest_day, latest_log = self.latest_uploaded()
        if latest_day is None:
            return None
        ts = flight_data.data_points[0].timestamp
        if ts.tzinfo:
            ts = ts.astimezone(timezone.utc)
        return latest_log if ts.date() <= latest_day else None

    def _build_zip_payload(self, flight_data: FlightData) -> bytes:
        """Build the ZIP payload that would be sent to FlySto."""
        with tempfile.NamedTemporaryFile(suffix='.zip', delete=False) as tmp_zip:
            zip_path = tmp_zip.name
        try:
            with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED) as zf:
                zf.write(flight_data.file_path, Path(flight_data.file_path).name)
            with open(zip_path, 'rb') as f:
                return f.read()
        finally:
            try:
                os.unlink(zip_path)
            except OSError:
                pass

    def upload_flight(
        self,
        flight_data: FlightData,
        analysis_results: Optional[dict] = None
    ) -> UploadResult:
        """
        Upload flight data to FlySto.

        The file must be uploaded as a ZIP (one log file per ZIP).

        Args:
            flight_data: Parsed flight data with file path
            analysis_results: Optional analysis results (not used by FlySto)

        Returns:
            UploadResult with success status and details
        """
        if not self.enabled:
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="FlySto upload not enabled"
            )

        # In debug mode, build and save the exact payload regardless of credentials
        if self.debug:
            try:
                zip_content = self._build_zip_payload(flight_data)
                debug_filename = f"flysto_{Path(flight_data.file_path).stem}.zip"
                self._save_debug_payload(debug_filename, zip_content)
                logger.info(f"[DEBUG] FlySto payload saved: {debug_filename} ({len(zip_content)} bytes, contains {Path(flight_data.file_path).name})")
            except Exception as e:
                logger.warning(f"[DEBUG] Could not build FlySto debug payload: {e}")

        if not self.api_token and (not self.client_id or not self.client_secret):
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="FlySto api_token not configured (create one at https://www.flysto.net/account/api)"
            )

        if not self.api_token and not self.refresh_token:
            # Provide setup instructions
            auth_url = self.get_authorization_url()
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message=(
                    f"FlySto not authorized. Complete OAuth setup:\n"
                    f"1. Open: {auth_url}\n"
                    f"2. Grant permission\n"
                    f"3. Copy the 'code' parameter from redirect URL\n"
                    f"4. Run: avcardtool flight flysto-auth <code>"
                )
            )

        # Checked before the token refresh, which is itself a network call
        if self.dry_run:
            return self._dry_run_result(self.SERVICE_NAME, f"payload: debug/flysto_{Path(flight_data.file_path).stem}.zip")

        # Ensure we have a valid access token
        if not self._ensure_valid_token():
            return UploadResult(
                success=False,
                service=self.SERVICE_NAME,
                message="Failed to obtain valid FlySto access token"
            )

        # Only upload flights newer than FlySto's most recent log
        if self.api_token and self.check_duplicates:
            existing = self.already_uploaded(flight_data)
            if not existing and self._latest_error and flight_data.data_points:
                # Couldn't ask FlySto what it has: hold the upload back rather
                # than risk a duplicate. It is retried the next time the card
                # is read (the check runs again first).
                prefix = "Network unavailable (will retry)" if self._latest_error_is_network \
                    else "Not uploaded (will retry)"
                message = f"{prefix}: could not check FlySto for flights it already has: {self._latest_error}"
                logger.warning(f"FlySto {message}")
                return UploadResult(success=False, service=self.SERVICE_NAME,
                                    message=message, metadata={'retry': True})
            if existing:
                latest_day, _ = self.latest_uploaded()
                logger.info(
                    f"Skipping {Path(flight_data.file_path).name}: FlySto already has "
                    f"flights through {latest_day} ({existing.get('url')})"
                )
                return UploadResult(
                    success=True,
                    service=self.SERVICE_NAME,
                    message=f"Skipped: FlySto already has flights through {latest_day}",
                    upload_id=existing.get('id'),
                    url=existing.get('url'),
                    metadata={'duplicate': True},
                )

        try:
            zip_content = self._build_zip_payload(flight_data)

            response = requests.post(
                self.UPLOAD_URL,
                headers={
                    'Authorization': f'Bearer {self._bearer()}',
                    'Content-Type': 'application/zip'
                },
                data=zip_content,
                timeout=120
            )

            if response.status_code in [200, 201]:
                logger.info(f"Successfully uploaded to FlySto: {flight_data.file_path.name}")
                return UploadResult(
                    success=True,
                    service=self.SERVICE_NAME,
                    message="Upload successful"
                )
            elif response.status_code == 401 and self.api_token:
                error_msg = "Authentication failed: FlySto rejected the API token (401). Check api_token."
                logger.error(f"FlySto {error_msg}")
                return UploadResult(success=False, service=self.SERVICE_NAME, message=error_msg)
            elif response.status_code == 401:
                # Token might have expired, try refreshing
                if self._refresh_access_token():
                    # Retry upload with new token
                    response = requests.post(
                        self.UPLOAD_URL,
                        headers={
                            'Authorization': f'Bearer {self._bearer()}',
                            'Content-Type': 'application/zip'
                        },
                        data=zip_content,
                        timeout=120
                    )
                    if response.status_code in [200, 201]:
                        logger.info(f"Successfully uploaded to FlySto (after token refresh): {flight_data.file_path.name}")
                        return UploadResult(
                            success=True,
                            service=self.SERVICE_NAME,
                            message="Upload successful (after token refresh)"
                        )

                error_msg = f"Authentication failed: {response.status_code}"
                logger.error(f"FlySto {error_msg}")
                return UploadResult(
                    success=False,
                    service=self.SERVICE_NAME,
                    message=error_msg
                )
            else:
                error_msg = f"Upload failed: {response.status_code} - {response.text}"
                logger.error(f"FlySto {error_msg}")
                return UploadResult(
                    success=False,
                    service=self.SERVICE_NAME,
                    message=error_msg
                )

        except Exception as e:
            result = network_failure(self.SERVICE_NAME, e)
            logger.error(f"FlySto {result.message}")
            return result
