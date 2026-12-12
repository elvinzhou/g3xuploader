"""
Processed files database for deduplication.

Tracks which files have been processed to avoid duplicate processing.
"""

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, Optional

logger = logging.getLogger(__name__)


class ProcessedFilesDatabase:
    """
    Track which files have been processed to avoid duplicates.

    Files are identified by their SHA256 hash, ensuring that the same file
    is never processed twice even if copied or renamed.
    """

    def __init__(self, db_path: Path, read_only: bool = False):
        """
        Initialize the processed files database.

        Args:
            db_path: Path to JSON database file
            read_only: Load from disk once and keep every change in memory
                (used by --dry-run). Within one run, dedup behaves exactly
                as it would for real; nothing is ever written.
        """
        self.db_path = Path(db_path)
        self.read_only = read_only
        self._memory: Optional[Dict[str, Any]] = None
        if read_only:
            self._memory = self._load_from_disk()
        else:
            self._ensure_db_exists()

    def _ensure_db_exists(self):
        """Ensure the database file and directory exist."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        if not self.db_path.exists():
            self._save({'processed': {}, 'version': 1})

    def _load(self) -> Dict[str, Any]:
        """Load database (from memory in read-only mode)."""
        if self.read_only:
            return self._memory
        return self._load_from_disk()

    def _load_from_disk(self) -> Dict[str, Any]:
        """Load database from disk."""
        if not self.db_path.exists():
            return {'processed': {}, 'version': 1}
        try:
            with open(self.db_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except (json.JSONDecodeError, FileNotFoundError) as e:
            logger.warning(f"Could not load processed files database: {e}")
            return {'processed': {}, 'version': 1}

    def _save(self, data: Dict[str, Any]):
        """Save database to disk (to memory only in read-only mode)."""
        if self.read_only:
            self._memory = data
            return
        try:
            with open(self.db_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
        except Exception as e:
            logger.error(f"Could not save processed files database: {e}")

    def is_processed(self, file_hash: str) -> bool:
        """
        Check if a file has already been processed by its hash.

        Args:
            file_hash: SHA256 hash of the file

        Returns:
            True if file has been processed
        """
        data = self._load()
        return file_hash in data.get('processed', {})

    def is_duplicate_flight(self, fingerprint: str) -> bool:
        """
        Check whether a flight with this fingerprint has already been uploaded.

        Used to deduplicate flights recorded by multiple G3X display units
        on the same aircraft. Each unit produces a different file (different
        name, slightly different data), but they share a fingerprint derived
        from aircraft_ident, system_id, and the UTC start minute.

        Args:
            fingerprint: Value returned by FlightData.flight_fingerprint()

        Returns:
            True if a flight with this fingerprint was already uploaded
        """
        data = self._load()
        for record in data.get('processed', {}).values():
            if record.get('flight_fingerprint') == fingerprint:
                # Match uploaded flights AND historical skips — both mean
                # this physical flight should not be uploaded again.
                if record.get('is_flight') or record.get('historical'):
                    return True
        return False

    def services_to_retry(self, file_hash: str) -> list:
        """
        Services whose upload of this file failed only because the network was
        unavailable (recorded with ``retry``). They are tried again the next
        time the file is read.
        """
        record = self.get_record(file_hash) or {}
        if not record.get('is_flight'):
            return []
        return [name for name, result in (record.get('uploads') or {}).items()
                if isinstance(result, dict) and not result.get('success') and result.get('retry')]

    def get_record(self, file_hash: str) -> Optional[Dict[str, Any]]:
        """
        Get the processing record for a file.

        Args:
            file_hash: SHA256 hash of the file

        Returns:
            Processing record dict, or None if not found
        """
        data = self._load()
        return data.get('processed', {}).get(file_hash)

    def mark_processed(
        self,
        file_hash: str,
        file_path: Path,
        aircraft_ident: str,
        is_flight: bool,
        upload_results: Optional[Dict[str, Any]] = None,
        flight_fingerprint: Optional[str] = None
    ):
        """
        Mark a file as processed.

        Args:
            file_hash: SHA256 hash of the file
            file_path: Path to the file
            aircraft_ident: Aircraft identifier
            is_flight: Whether this was detected as a flight
            upload_results: Optional dict of upload results
            flight_fingerprint: Optional fingerprint from FlightData.flight_fingerprint()
        """
        data = self._load()

        if 'processed' not in data:
            data['processed'] = {}

        # Keep earlier results for services this run did not try (a retry
        # only re-sends the services whose upload failed for lack of network).
        previous = data['processed'].get(file_hash) or {}
        uploads = dict(previous.get('uploads') or {}) if previous.get('is_flight') else {}
        uploads.update(upload_results or {})

        record = {
            'filename': file_path.name,
            'file_path': str(file_path),
            'aircraft': aircraft_ident,
            'is_flight': is_flight,
            'processed_at': datetime.now().isoformat(),
            'uploads': uploads
        }
        if flight_fingerprint:
            record['flight_fingerprint'] = flight_fingerprint

        data['processed'][file_hash] = record

        self._save(data)
        suffix = " [dry run: in memory only]" if self.read_only else ""
        logger.info(f"Marked file as processed: {file_path.name} ({file_hash[:8]}...){suffix}")

    def mark_historical(self, file_hash: str, file_path: Path, flight_fingerprint: Optional[str] = None):
        """
        Mark a file as historical — it existed before the first run and
        was intentionally skipped rather than uploaded.

        Storing the flight_fingerprint is important for multi-display setups:
        if card A is inserted first and its files are marked historical, cards B
        and C (which have different hashes but the same fingerprint) will still
        be caught as duplicates when they are inserted later.

        Args:
            file_hash: SHA256 hash of the file
            file_path: Path to the file
            flight_fingerprint: Optional fingerprint from FlightData.flight_fingerprint()
        """
        data = self._load()

        if 'processed' not in data:
            data['processed'] = {}

        record = {
            'filename': Path(file_path).name,
            'file_path': str(file_path),
            'aircraft': None,
            'is_flight': False,
            'historical': True,
            'processed_at': datetime.now().isoformat(),
            'uploads': {}
        }
        if flight_fingerprint:
            record['flight_fingerprint'] = flight_fingerprint

        data['processed'][file_hash] = record
        self._save(data)

    def get_statistics(self) -> Dict[str, Any]:
        """
        Get statistics about processed files.

        Returns:
            Dict with statistics
        """
        data = self._load()
        processed = data.get('processed', {})

        total = len(processed)
        historical = sum(1 for record in processed.values() if record.get('historical', False))
        flights = sum(1 for record in processed.values() if record.get('is_flight', False))
        non_flights = total - flights - historical

        # Count uploads by service
        upload_counts = {}
        for record in processed.values():
            for service, result in record.get('uploads', {}).items():
                if service not in upload_counts:
                    upload_counts[service] = {'success': 0, 'skipped': 0, 'failed': 0}
                if result.get('success', False) and result.get('skipped'):
                    upload_counts[service]['skipped'] += 1
                elif result.get('success', False):
                    upload_counts[service]['success'] += 1
                else:
                    upload_counts[service]['failed'] += 1

        return {
            'total_processed': total,
            'flights': flights,
            'non_flights': non_flights,
            'historical': historical,
            'uploads_by_service': upload_counts
        }

    def clear(self):
        """Clear all processed file records."""
        self._save({'processed': {}, 'version': 1})
        logger.info("Cleared processed files database")
