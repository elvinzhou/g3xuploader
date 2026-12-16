"""
Unified configuration management for aviation tools.

Handles loading, saving, and validating configuration for both flight data
processing and navigation database management.
"""

import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Dict, Any, Optional
import logging

logger = logging.getLogger(__name__)


@dataclass
class EngineTimeConfig:
    """
    Engine Time (Tach Time) Configuration.

    The computed tach is an estimate: wherever the avionics recorded its own
    engine hours (the next log's header), that value is used instead.

    mode: "variable" or "fixed"
    - variable: Time accrues at (RPM / reference_rpm) rate
    - fixed: Time accrues at 1:1 with clock when RPM > minimum_recording_rpm
    reference_rpm: the G3X's Standard Recording RPM — 1 tach hour per hour at
        this RPM. Not redline: setting it to redline makes tach run low.
    """
    mode: str = "variable"
    minimum_recording_rpm: int = 500
    reference_rpm: int = 2300   # the G3X manual's example Standard Recording RPM


@dataclass
class AirframeTimeConfig:
    """
    Total Airframe Time (Hobbs) Configuration

    trigger: "rpm", "oil_pressure", or "flight_time"
    """
    trigger: str = "oil_pressure"
    rpm_threshold: int = 500
    oil_pressure_threshold: float = 5.0
    airborne_speed_threshold: float = 50.0


@dataclass
class OOOIConfig:
    """Out/Off/On/In Detection Configuration"""
    engine_start_rpm: int = 500
    engine_start_oil_psi: float = 10.0
    takeoff_speed_kts: float = 50.0
    landing_speed_kts: float = 50.0
    engine_stop_rpm: int = 300  # RPM threshold for engine shutdown detection


@dataclass
class FlightDetectionConfig:
    """Configuration for determining if a log contains an actual flight"""
    minimum_flight_time_minutes: float = 5.0
    minimum_ground_speed_kts: float = 50.0
    minimum_altitude_change_ft: float = 200.0
    minimum_data_points: int = 300


@dataclass
class UploaderConfig:
    """Individual uploader configuration"""
    enabled: bool = False
    config: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FlightDataConfig:
    """Flight data processing configuration"""
    enabled: bool = True
    engine_time: EngineTimeConfig = field(default_factory=EngineTimeConfig)
    airframe_time: AirframeTimeConfig = field(default_factory=AirframeTimeConfig)
    oooi: OOOIConfig = field(default_factory=OOOIConfig)
    flight_detection: FlightDetectionConfig = field(default_factory=FlightDetectionConfig)
    uploaders: Dict[str, UploaderConfig] = field(default_factory=dict)


@dataclass
class NavdataConfig:
    """Navigation database configuration"""
    enabled: bool = True
    auto_download: bool = False
    garmin: Dict[str, Any] = field(default_factory=dict)


@dataclass
class FirmwareConfig:
    """
    Avionics firmware (system software) handling.

    enabled: check Garmin's public download pages, cache new packages, notify.
    auto_install: also write them to inserted cards (false = check, download
        and notify only; cards are never written).
    remove_after_install: delete the GCD files this feature copied once the
        display's own log shows the new version is running.
    products: per-product settings, keyed by product key (g3x_touch, gtn_xi):
        {"enabled": true, "page_url": "<override of the Garmin version page>"}
    database_card_cycle: for loader-card products (GTN Xi), update the avionics'
        own database card: wipe it, write the loader, block navdata for that card
        until the pilot confirms. Only with a recorded baseline version.
    confirm_url: public base URL of 'firmware confirm-server' (empty = no link;
        notifications then give the CLI commands).
    confirm_listen: host:port the confirm server binds to.
    """
    enabled: bool = True
    auto_install: bool = True
    remove_after_install: bool = True
    products: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    database_card_cycle: bool = True
    confirm_url: str = ""
    confirm_listen: str = "127.0.0.1:8765"

    def product_enabled(self, key: str) -> bool:
        return bool((self.products.get(key) or {}).get("enabled", True))

    def product_page_url(self, key: str) -> Optional[str]:
        return (self.products.get(key) or {}).get("page_url") or None


@dataclass
class NotificationsConfig:
    """Notification delivery configuration (see NOTIFICATIONS_DESIGN.md)"""
    enabled: bool = False
    events: Dict[str, bool] = field(default_factory=lambda: {
        "flights_processed": True,
        "navdata_updated": True,
        "navdata_update_failed": True,
        "firmware_available": True,
        "firmware_card_written": True,
        "firmware_update_failed": True,
        "firmware_confirm_needed": True,
        "card_safe_to_remove": True,
        "card_do_not_remove": True,
        "garmin_auth_expired": True,
        "processing_error": True,
    })
    backends: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Append recent log lines and kernel messages to warning and error emails.
    include_log_details: bool = True


@dataclass
class SystemConfig:
    """System-level configuration"""
    data_dir: str = field(default_factory=lambda: str(Path.home() / ".local" / "share" / "avcardtool"))
    log_file: str = field(default_factory=lambda: str(Path.home() / ".local" / "share" / "avcardtool" / "avcardtool.log"))
    log_level: str = "INFO"
    debug: bool = False
    mark_historical_on_first_run: bool = False
    auto_process_flights: bool = False
    auto_update_navdata: bool = False
    auto_self_update: bool = True
    # auto-process waits up to this long for the upload services' host names
    # to resolve before uploading (a card read at boot can beat the network).
    network_wait_seconds: int = 300
    # Dry run: read everything, write nothing (no uploads, no dedup/state
    # writes, no card writes, notifications printed instead of sent).
    dry_run: bool = False
    # Only meaningful with dry_run: actually send notifications, tagged
    # "[DRY RUN]", so email formatting can be checked against real data.
    dry_run_send_notifications: bool = False


class Config:
    """
    Unified configuration manager for aviation tools.

    Handles loading, saving, validation, and migration of configuration files.
    """

    DEFAULT_CONFIG_PATHS = [
        Path("/etc/avcardtool/config.json"),
        Path.home() / ".config" / "avcardtool" / "config.json",
        Path.home() / ".avcardtool" / "config.json",
    ]

    LEGACY_PATHS = [
        Path("/etc/aviation_tools/config.json"),
        Path("/etc/g3x_processor/config.json"),
    ]

    @staticmethod
    def get_base_dir() -> Path:
        """Get the base directory of the application, handling standalone binary mode."""
        import sys
        if getattr(sys, 'frozen', False):
            # Running as a bundled binary (Nuitka/PyInstaller)
            return Path(sys.executable).parent
        return Path(__file__).parent.parent.parent

    def __init__(self, config_path: Optional[Path] = None):
        """
        Initialize configuration.

        Args:
            config_path: Optional path to config file. If not provided, searches default locations.
        """
        self.config_path = config_path or self._find_config()
        self.flight_data = FlightDataConfig()
        self.navdata = NavdataConfig()
        self.firmware = FirmwareConfig()
        self.notifications = NotificationsConfig()
        self.system = SystemConfig()
        # Original values of system fields overridden from the command line;
        # to_dict() restores these so a save never persists a CLI override.
        self._system_overrides: Dict[str, Any] = {}

        if self.config_path and self.config_path.exists():
            self.load()
        else:
            logger.info(f"No config file found, using defaults")

    def _find_config(self) -> Optional[Path]:
        """Search for config file in default locations."""
        # Check default paths
        for path in self.DEFAULT_CONFIG_PATHS:
            if path.exists():
                logger.info(f"Found config at {path}")
                return path

        # Check legacy paths
        for path in self.LEGACY_PATHS:
            if path.exists():
                logger.info(f"Found legacy config at {path}, will migrate")
                return path

        return None

    def load(self, path: Optional[Path] = None) -> None:
        """
        Load configuration from file.

        Args:
            path: Optional path to load from. Uses self.config_path if not provided.
        """
        load_path = path or self.config_path
        if not load_path or not load_path.exists():
            raise FileNotFoundError(f"Config file not found: {load_path}")

        logger.info(f"Loading config from {load_path}")

        with open(load_path, 'r') as f:
            data = json.load(f)

        # Check if this is a legacy config and migrate if needed
        if self._is_legacy_config(data):
            logger.info("Detected legacy config format, migrating...")
            data = self._migrate_legacy_config(data)

        # Load flight data config
        if "flight_data" in data:
            fd = data["flight_data"]
            if "engine_time" in fd:
                self.flight_data.engine_time = EngineTimeConfig(**fd["engine_time"])
            if "airframe_time" in fd:
                self.flight_data.airframe_time = AirframeTimeConfig(**fd["airframe_time"])
            if "oooi" in fd:
                self.flight_data.oooi = OOOIConfig(**fd["oooi"])
            if "flight_detection" in fd:
                self.flight_data.flight_detection = FlightDetectionConfig(**fd["flight_detection"])
            if "uploaders" in fd:
                self.flight_data.uploaders = {
                    name: UploaderConfig(enabled=cfg.get("enabled", False), config=cfg)
                    for name, cfg in fd["uploaders"].items()
                }
            if "enabled" in fd:
                self.flight_data.enabled = fd["enabled"]

        # Load navdata config
        if "navdata" in data:
            nd = data["navdata"]
            self.navdata.enabled = nd.get("enabled", True)
            self.navdata.auto_download = nd.get("auto_download", False)
            self.navdata.garmin = nd.get("garmin", {})

        # Load firmware config
        if "firmware" in data:
            fw = data["firmware"]
            self.firmware.enabled = fw.get("enabled", True)
            self.firmware.auto_install = fw.get("auto_install", True)
            self.firmware.remove_after_install = fw.get("remove_after_install", True)
            self.firmware.products = fw.get("products", {}) or {}
            self.firmware.database_card_cycle = fw.get("database_card_cycle", True)
            self.firmware.confirm_url = fw.get("confirm_url", "") or ""
            self.firmware.confirm_listen = fw.get("confirm_listen", "127.0.0.1:8765") or "127.0.0.1:8765"

        # Load notifications config
        if "notifications" in data:
            nc = data["notifications"]
            self.notifications.enabled = nc.get("enabled", False)
            if "events" in nc:
                self.notifications.events.update(nc["events"])
            if "backends" in nc:
                self.notifications.backends = nc["backends"]
            self.notifications.include_log_details = bool(
                nc.get("include_log_details", self.notifications.include_log_details))

        # Load system config
        if "system" in data:
            sys = data["system"]
            self.system.data_dir = sys.get("data_dir", self.system.data_dir)
            self.system.log_file = sys.get("log_file", self.system.log_file)
            self.system.log_level = sys.get("log_level", self.system.log_level)
            self.system.debug = sys.get("debug", self.system.debug)
            self.system.mark_historical_on_first_run = sys.get("mark_historical_on_first_run", self.system.mark_historical_on_first_run)
            self.system.auto_process_flights = sys.get("auto_process_flights", self.system.auto_process_flights)
            self.system.auto_update_navdata = sys.get("auto_update_navdata", self.system.auto_update_navdata)
            self.system.auto_self_update = sys.get("auto_self_update", self.system.auto_self_update)
            self.system.network_wait_seconds = sys.get("network_wait_seconds", self.system.network_wait_seconds)
            self.system.dry_run = sys.get("dry_run", self.system.dry_run)
            self.system.dry_run_send_notifications = sys.get(
                "dry_run_send_notifications", self.system.dry_run_send_notifications
            )

    def override_system(self, **values: Any) -> None:
        """
        Apply runtime-only overrides to system settings (e.g. --dry-run).

        Overridden values take effect for this process but are never written
        back by save(), so a dry-run invocation of a command that saves the
        config cannot leave production silently in dry-run mode.
        """
        # setdefault: the setup wizard builds Config via __new__, skipping __init__
        originals = self.__dict__.setdefault("_system_overrides", {})
        for key, value in values.items():
            if key not in originals:
                originals[key] = getattr(self.system, key)
            setattr(self.system, key, value)

    def save(self, path: Optional[Path] = None) -> None:
        """
        Save configuration to file.

        Args:
            path: Optional path to save to. Uses self.config_path if not provided.
        """
        save_path = path or self.config_path
        if not save_path:
            save_path = self.DEFAULT_CONFIG_PATHS[0]

        # Ensure directory exists
        save_path.parent.mkdir(parents=True, exist_ok=True)

        data = self.to_dict()

        logger.info(f"Saving config to {save_path}")
        with open(save_path, 'w') as f:
            json.dump(data, f, indent=2)

        self.config_path = save_path

    def to_dict(self) -> Dict[str, Any]:
        """Convert configuration to dictionary."""
        return {
            "flight_data": {
                "enabled": self.flight_data.enabled,
                "engine_time": asdict(self.flight_data.engine_time),
                "airframe_time": asdict(self.flight_data.airframe_time),
                "oooi": asdict(self.flight_data.oooi),
                "flight_detection": asdict(self.flight_data.flight_detection),
                "uploaders": {
                    name: cfg.config
                    for name, cfg in self.flight_data.uploaders.items()
                }
            },
            "navdata": {
                "enabled": self.navdata.enabled,
                "auto_download": self.navdata.auto_download,
                "garmin": self.navdata.garmin
            },
            "firmware": asdict(getattr(self, "firmware", None) or FirmwareConfig()),
            "notifications": asdict(self.notifications),
            "system": {**asdict(self.system), **getattr(self, "_system_overrides", {})}
        }

    def _is_legacy_config(self, data: Dict[str, Any]) -> bool:
        """Check if this is a legacy config format."""
        # Legacy configs have top-level keys like engine_time, airframe_time
        legacy_keys = ["engine_time", "airframe_time", "savvy_aviation", "cloudahoy", "flysto"]
        return any(key in data for key in legacy_keys)

    def _migrate_legacy_config(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Migrate legacy config format to new format."""
        new_config = {
            "flight_data": {
                "enabled": True,
                "uploaders": {}
            },
            "navdata": {
                "enabled": True,
                "auto_download": False,
                "garmin": {}
            },
            "system": {
                "data_dir": str(Path.home() / ".local" / "share" / "avcardtool"),
                "log_file": str(Path.home() / ".local" / "share" / "avcardtool" / "avcardtool.log"),
                "log_level": "INFO"
            }
        }

        # Migrate flight data configs
        if "engine_time" in data:
            new_config["flight_data"]["engine_time"] = data["engine_time"]
        if "airframe_time" in data:
            new_config["flight_data"]["airframe_time"] = data["airframe_time"]
        if "oooi" in data:
            new_config["flight_data"]["oooi"] = data["oooi"]
        if "flight_detection" in data:
            new_config["flight_data"]["flight_detection"] = data["flight_detection"]

        # Migrate uploaders
        for uploader in ["savvy_aviation", "cloudahoy", "flysto", "carryd"]:
            if uploader in data:
                new_config["flight_data"]["uploaders"][uploader] = data[uploader]

        # Migrate database updater config if present
        if "database_updater" in data:
            new_config["navdata"] = data["database_updater"]

        return new_config

    def validate(self) -> bool:
        """
        Validate configuration.

        Returns:
            True if configuration is valid, raises ValueError otherwise.
        """
        # Validate engine time config
        if self.flight_data.engine_time.mode not in ["variable", "fixed"]:
            raise ValueError(f"Invalid engine_time mode: {self.flight_data.engine_time.mode}")

        # Validate airframe time config
        if self.flight_data.airframe_time.trigger not in ["rpm", "oil_pressure", "flight_time"]:
            raise ValueError(f"Invalid airframe_time trigger: {self.flight_data.airframe_time.trigger}")

        # Validate firmware settings
        from avcardtool.firmware.registry import PRODUCTS
        for key, prod_cfg in (getattr(self, "firmware", None) or FirmwareConfig()).products.items():
            if key not in PRODUCTS:
                raise ValueError(f"Unknown firmware product: {key} (known: {', '.join(PRODUCTS)})")
            if not isinstance(prod_cfg, dict):
                raise ValueError(f"firmware.products.{key} must be an object")
            url = prod_cfg.get("page_url")
            if url is not None and not str(url).startswith("https://"):
                raise ValueError(f"firmware.products.{key}.page_url must be an https URL")

        fwc = getattr(self, "firmware", None) or FirmwareConfig()
        if fwc.confirm_url and not fwc.confirm_url.startswith(("http://", "https://")):
            raise ValueError("firmware.confirm_url must start with http:// or https://")
        host, _, port = fwc.confirm_listen.rpartition(":")
        if not host or not port.isdigit() or not 0 < int(port) < 65536:
            raise ValueError("firmware.confirm_listen must look like host:port")

        # Validate system paths
        data_dir = Path(self.system.data_dir)
        if not data_dir.parent.exists():
            raise ValueError(f"Parent directory does not exist: {data_dir.parent}")

        # Validate enabled notification backends
        if self.notifications.enabled:
            from avcardtool.notifications import BACKENDS
            problems = []
            for name, backend_cfg in self.notifications.backends.items():
                if not isinstance(backend_cfg, dict) or not backend_cfg.get("enabled"):
                    continue
                backend_cls = BACKENDS.get(name)
                if backend_cls is None:
                    problems.append(f"unknown notification backend: {name}")
                    continue
                problems.extend(backend_cls(backend_cfg).validate_config())
            if problems:
                raise ValueError("; ".join(problems))

        return True

    @classmethod
    def generate_default(cls, path: Path) -> "Config":
        """
        Generate and save a default configuration file.

        Args:
            path: Path where to save the config

        Returns:
            Config instance with defaults
        """
        config = cls.__new__(cls)
        config.config_path = path
        config.flight_data = FlightDataConfig()
        config.navdata = NavdataConfig()
        config.firmware = FirmwareConfig()
        config.notifications = NotificationsConfig()
        config.system = SystemConfig()  # always fresh defaults, never inherits a stale config

        # Enable debug by default for initial setup/debugging
        config.system.debug = True

        # Set some example uploader configs
        config.flight_data.uploaders = {
            "cloudahoy": UploaderConfig(
                enabled=False,
                config={"api_token": "your-oauth-token"}
            ),
            "flysto": UploaderConfig(
                enabled=False,
                config={"api_token": "your-flysto-api-token"}
            ),
            "savvy_aviation": UploaderConfig(
                enabled=False,
                config={
                    "email": "your-email@example.com",
                    "password": "your-password"
                }
            ),
            "carryd": UploaderConfig(
                enabled=False,
                config={
                    "api_key": "eab_your-api-key",
                    "engine_logbooks": []
                }
            )
        }

        config.navdata.garmin = {
            "email": "your-flygarmin-email@example.com",
            "databases": ["navdata", "terrain", "obstacles"]
        }

        config.firmware.products = {
            "g3x_touch": {"enabled": True},
            "gtn_xi": {"enabled": True},
        }

        config.notifications.backends = {
            "email": {
                "enabled": False,
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 587,
                "use_tls": True,
                "username": "your-email@example.com",
                "password": "your-app-password",
                "from_addr": "your-email@example.com",
                "to_addrs": ["your-email@example.com"]
            },
            "ntfy": {
                "enabled": False,
                "server": "https://ntfy.sh",
                "topic": "avcardtool-your-unguessable-topic",
                "token": ""
            }
        }

        config.save(path)
        return config
