"""Configuration, path resolution, and Skyrim install discovery."""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass
from pathlib import Path

APP_NAME = "skyrim-modding-mcp"
HOME_DIR_NAME = ".skyrim-modding-mcp"
CONFIG_VERSION = 1

CANONICAL_MASTERS = (
    "Skyrim.esm",
    "Update.esm",
    "Dawnguard.esm",
    "HearthFires.esm",
    "Dragonborn.esm",
)

PLUGIN_SUFFIXES = {".esm", ".esp", ".esl"}
ARCHIVE_SUFFIXES = {".bsa", ".ba2"}

LOAD_ORDER_MODES = ("auto", "plugins_txt", "loadorder")
DEFAULT_LOAD_ORDER_MODE = "auto"


def validate_load_order_mode(value: object) -> str:
    """Return a valid load-order mode key or raise ValueError."""
    mode = str(value).strip().lower()
    if mode not in LOAD_ORDER_MODES:
        allowed = ", ".join(LOAD_ORDER_MODES)
        raise ValueError(f"Invalid load_order_mode: {value!r}. Allowed values: {allowed}.")
    return mode


def home_dir() -> Path:
    override = os.environ.get("SKYRIM_MODDING_MCP_HOME")
    return Path(override).expanduser() if override else Path.home() / HOME_DIR_NAME


def state_dir() -> Path:
    path = home_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir() -> Path:
    path = state_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def index_db_path() -> Path:
    return cache_dir() / "index.sqlite3"


def bounds_dir() -> Path:
    path = cache_dir() / "bounds"
    path.mkdir(parents=True, exist_ok=True)
    return path


def extracted_dir() -> Path:
    path = cache_dir() / "extracted"
    path.mkdir(parents=True, exist_ok=True)
    return path


def config_path() -> Path:
    return home_dir() / "config.json"


@dataclass
class Config:
    """Persistent server configuration."""

    version: int = CONFIG_VERSION
    game_dir: str | None = None
    data_dir: str | None = None
    plugins_txt: str | None = None
    loadorder_txt: str | None = None
    load_order_mode: str = DEFAULT_LOAD_ORDER_MODE

    def save(self) -> None:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls) -> "Config":
        path = config_path()
        if not path.is_file():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        mode = data.get("load_order_mode")
        if not isinstance(mode, str) or mode.strip().lower() not in LOAD_ORDER_MODES:
            mode = DEFAULT_LOAD_ORDER_MODE
        else:
            mode = mode.strip().lower()
        return cls(
            version=CONFIG_VERSION,
            game_dir=data.get("game_dir"),
            data_dir=data.get("data_dir"),
            plugins_txt=data.get("plugins_txt"),
            loadorder_txt=data.get("loadorder_txt"),
            load_order_mode=mode,
        )

    @classmethod
    def load_or_discover(cls) -> "Config":
        saved = cls.load()
        if saved.data_dir and Path(saved.data_dir).is_dir():
            return saved
        found = auto_discover_install()
        if found is not None:
            game, data = found
            return cls(game_dir=str(game), data_dir=str(data))
        return saved


def _has_game_files(folder: Path) -> bool:
    try:
        for child in folder.iterdir():
            if child.is_file() and (
                child.suffix.lower() in PLUGIN_SUFFIXES
                or child.suffix.lower() in ARCHIVE_SUFFIXES
            ):
                return True
    except OSError:
        return False
    return False


def resolve_install(value: str | Path) -> tuple[Path | None, Path]:
    """Resolve a game root or Data folder to (game_dir, data_dir)."""
    raw = str(value).strip().strip('"')
    if not raw:
        raise ValueError("Path is empty.")
    path = Path(raw).expanduser()
    if not path.exists():
        raise ValueError(f"Path does not exist: {path}")
    if path.is_file():
        raise ValueError(f"Expected a folder, got a file: {path}")
    path = path.resolve()

    data_candidate = path / "Data"
    if data_candidate.is_dir() and _has_game_files(data_candidate):
        return path, data_candidate
    if _has_game_files(path):
        game = path.parent if path.name.lower() == "data" else path.parent
        return game, path
    if path.name.lower() == "data" and path.is_dir():
        return path.parent, path
    raise ValueError(
        f"Folder does not look like a Skyrim install or Data folder: {path}. "
        "Pass the folder that holds SkyrimSE.exe and Data, or the Data folder itself."
    )


def _steam_library_roots() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        try:
            import winreg

            for hive, subkey, value_name in (
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            ):
                try:
                    with winreg.OpenKey(hive, subkey) as key:
                        raw = winreg.QueryValueEx(key, value_name)[0]
                        roots.append(Path(raw))
                except OSError:
                    continue
        except ImportError:
            pass
    roots.extend([Path(r"C:\Program Files (x86)\Steam"), Path(r"C:\Program Files\Steam")])

    libraries: list[Path] = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        if root not in libraries:
            libraries.append(root)
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if not vdf.is_file():
            continue
        try:
            text = vdf.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in re.finditer(r'"path"\s*"([^"]+)"', text):
            lib = Path(match.group(1).replace("\\\\", "\\"))
            if lib not in libraries:
                libraries.append(lib)
    return libraries


def _looks_like_skyrim_install(candidate: Path) -> bool:
    """A real install has Data and the Skyrim.esm master file."""
    data = candidate / "Data"
    if not data.is_dir():
        return False
    try:
        return any(
            child.is_file() and child.name.lower() == "skyrim.esm"
            for child in data.iterdir()
        )
    except OSError:
        return False


def auto_discover_install() -> tuple[Path, Path] | None:
    """Find a Skyrim Special Edition install from environment or Steam files."""
    env_data = os.environ.get("SKYRIM_DATA_DIR")
    if env_data:
        try:
            return resolve_install(env_data)
        except ValueError:
            pass
    env_game = os.environ.get("SKYRIM_GAME_DIR")
    if env_game:
        try:
            return resolve_install(env_game)
        except ValueError:
            pass

    for library in _steam_library_roots():
        candidate = library / "steamapps" / "common" / "Skyrim Special Edition"
        try:
            if candidate.is_dir() and _looks_like_skyrim_install(candidate):
                return resolve_install(candidate)
        except (OSError, ValueError):
            continue
    return None


def auto_plugin_lists(data_dir: Path) -> tuple[Path | None, Path | None]:
    """Find plugins.txt and loadorder.txt in the usual local folders."""
    dirs: list[Path] = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "Skyrim Special Edition")
    dirs.append(data_dir)

    plugins: Path | None = None
    loadorder: Path | None = None
    for folder in dirs:
        if plugins is None and (folder / "plugins.txt").is_file():
            plugins = folder / "plugins.txt"
        if loadorder is None and (folder / "loadorder.txt").is_file():
            loadorder = folder / "loadorder.txt"
    return plugins, loadorder


def plugin_list_paths(cfg: Config, data_dir: Path) -> tuple[Path | None, Path | None]:
    """Return the effective (plugins.txt, loadorder.txt) paths."""
    auto_plugins, auto_loadorder = auto_plugin_lists(data_dir)
    plugins = Path(cfg.plugins_txt).expanduser() if cfg.plugins_txt else auto_plugins
    loadorder = Path(cfg.loadorder_txt).expanduser() if cfg.loadorder_txt else auto_loadorder
    if plugins is not None and not plugins.is_file():
        plugins = None
    if loadorder is not None and not loadorder.is_file():
        loadorder = None
    return plugins, loadorder
