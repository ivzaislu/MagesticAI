"""Centralized path helpers for OpenMagic AI data directory."""
from pathlib import Path

OPENMAGIC_AI_DIR = Path.home() / ".openmagic-ai"


def get_data_dir() -> Path:
    """Return the OpenMagic AI data directory, creating it if needed."""
    OPENMAGIC_AI_DIR.mkdir(parents=True, exist_ok=True)
    return OPENMAGIC_AI_DIR


def get_data_file(filename: str) -> Path:
    """Get a file path in the OpenMagic AI data directory."""
    return OPENMAGIC_AI_DIR / filename
