"""Runtime configuration, all driven by environment variables."""
import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("CONFIG_DIR", "/config"))
DB_PATH = CONFIG_DIR / "protonsync.db"
LOG_DIR = CONFIG_DIR / "logs"
TMP_DIR = CONFIG_DIR / "tmp"

# Where Proton Drive CLI keeps its cache / app data / logs.
os.environ.setdefault("PROTON_DRIVE_CACHE_DIR", str(CONFIG_DIR / "proton-drive"))
os.environ.setdefault("PROTON_DRIVE_CREDENTIALS_STORE", "pass")
os.environ.setdefault("PROTON_DRIVE_LOG_LEVEL", "INFO")

PROTON_DRIVE_BIN = os.environ.get("PROTON_DRIVE_BIN", "proton-drive")

# Local folders the GUI lets you pick from (comma separated). Mount your
# datasets under one of these, read-only.
SOURCE_ROOTS = [p.strip() for p in os.environ.get("SOURCE_ROOTS", "/mnt").split(",") if p.strip()]
# Writable folder for restores.
RESTORE_ROOT = os.environ.get("RESTORE_ROOT", "/restore")

PORT = int(os.environ.get("PORT", "8080"))

# Upload batching: one CLI invocation handles at most this many files / bytes.
CHUNK_MAX_FILES = int(os.environ.get("CHUNK_MAX_FILES", "100"))
CHUNK_MAX_BYTES = int(os.environ.get("CHUNK_MAX_BYTES", str(4 * 1024**3)))

DEFAULT_EXCLUDES = [
    ".zfs",
    ".zfs/**",
    "@eaDir",
    "@eaDir/**",
    "**/@eaDir/**",
    "**/.DS_Store",
    "**/Thumbs.db",
    "**/desktop.ini",
    "**/._*",
    "**/.Trash-*/**",
    "**/.recycle/**",
    "**/*.tmp",
    "**/~$*",
    "**/.hist/**",       # copyparty upload database + thumbnails
    "**/.wdtmp/**",      # copyparty WebDAV temp files
    "**/.stfolder/**",   # Syncthing marker
    "**/.stversions/**", # Syncthing old versions
]


def ensure_dirs() -> None:
    for d in (CONFIG_DIR, LOG_DIR, TMP_DIR, Path(os.environ["PROTON_DRIVE_CACHE_DIR"])):
        d.mkdir(parents=True, exist_ok=True)
