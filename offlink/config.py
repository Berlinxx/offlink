"""OffLink configuration

YAML-based configuration loading with CLI argument merging.
File location: ~/.offlink/config.yaml by default.
"""
from dataclasses import dataclass, field, asdict
from typing import Optional
import logging, os

import yaml

logger = logging.getLogger(__name__)

# ── field name → yaml key mapping ──────────────────────────────────────────
# Used to align CLI argument names (e.g. --chat-port) with config keys
_CLI_KEY_MAP: dict[str, str] = {
    "chat_port": "chat_port",
    "voice_port": "voice_port",
    "web_port": "web_port",
    "auto_accept_delay": "auto_accept_delay",
    "beep_duration_ms": "beep_duration_ms",
    "mute_on_start": "mute_on_start",
    "web_dashboard": "web_dashboard",
}


@dataclass
class Config:
    name: str = "rider1"
    role: str = "auto"  # auto/HOTSPOT/CLIENT
    voice_port: int = 8888
    chat_port: int = 8889
    auto_accept: bool = True
    auto_accept_delay: int = 3
    beep_duration_ms: int = 200
    mute_on_start: bool = False
    web_dashboard: bool = False
    web_port: int = 8080

    # ── serialization ───────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        """Return config fields as a plain dictionary."""
        return asdict(self)

    # ── loading ─────────────────────────────────────────────────────────────

    @classmethod
    def load(
        cls,
        path: Optional[str] = None,
        cli_args: Optional[dict] = None,
    ) -> "Config":
        """Load config from a YAML file, merge CLI overrides, apply defaults.

        Parameters
        ----------
        path : str or None
            Path to the YAML config file.  ``~`` is expanded.  When *None*
            (the default) ``~/.offlink/config.yaml`` is used.
        cli_args : dict or None
            Flat dictionary of CLI argument values (e.g. ``{"name": "alice",
            "voice_port": 9000}``).  Non-*None* values override the file
            contents.  Unknown keys are silently ignored.

        Returns
        -------
        Config
            A fully populated :class:`Config` instance.
        """
        resolved_path = os.path.expanduser(path or "~/.offlink/config.yaml")

        # 1. Try to load YAML from disk ──────────────────────────────────────
        raw: dict = {}
        if os.path.isfile(resolved_path):
            try:
                with open(resolved_path, "r") as f:
                    parsed = yaml.safe_load(f) or {}
                # yaml.safe_load can return None on empty file
                if isinstance(parsed, dict):
                    raw = parsed
                else:
                    logger.warning(
                        "Config file %s is not a mapping (got %s), using defaults",
                        resolved_path,
                        type(parsed).__name__,
                    )
            except (yaml.YAMLError, OSError) as exc:
                logger.error(
                    "Failed to parse config file %s: %s — falling back to defaults",
                    resolved_path,
                    exc,
                )
        else:
            logger.info("Config file %s not found, using defaults", resolved_path)

        # 2. Merge CLI overrides on top of file values ───────────────────────
        if cli_args:
            # Only use recognised field names from the dataclass
            cls_fields = {f.name for f in cls.__dataclass_fields__.values()}
            for key, value in cli_args.items():
                if key in cls_fields and value is not None:
                    raw[key] = value

        return cls(**raw)

    # ── saving ──────────────────────────────────────────────────────────────

    def save(self, path: Optional[str] = None) -> None:
        """Write the current configuration to a YAML file.

        Parent directories are created automatically.
        """
        resolved_path = os.path.expanduser(path or "~/.offlink/config.yaml")
        parent = os.path.dirname(resolved_path)

        try:
            os.makedirs(parent, exist_ok=True)
        except OSError as exc:
            logger.error("Cannot create config directory %s: %s", parent, exc)
            return

        data = self.to_dict()

        try:
            with open(resolved_path, "w") as f:
                yaml.dump(
                    data,
                    f,
                    default_flow_style=False,
                    sort_keys=False,
                    allow_unicode=True,
                )
            logger.info("Config saved to %s", resolved_path)
        except OSError as exc:
            logger.error("Failed to write config to %s: %s", resolved_path, exc)
