from __future__ import annotations

import json
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from media_dedup.pipeline import DedupConfig

PRESET_HAMMING = {"strict": 6, "balanced": 12, "deep": 15}
STAGE2_MODES = ("smart", "all", "off")
QUARANTINE_MODES = ("per_volume", "custom")
UI_LANGUAGES = ("auto", "en", "ru", "zh")
SETTINGS_FILE = "settings.json"


@dataclass(slots=True)
class AppSettings:
    sensitivity_preset: str = "balanced"
    min_duration_sec: float = 3.0
    min_file_size_kb: int = 128
    include_images: bool = False
    stage2_mode: str = "smart"
    workers: int = 0  # 0 = auto
    quarantine_mode: str = "per_volume"
    custom_quarantine_dir: str = ""
    ui_language: str = "auto"


def _sanitize(s: AppSettings) -> AppSettings:
    defaults = AppSettings()
    if s.sensitivity_preset not in PRESET_HAMMING:
        s.sensitivity_preset = defaults.sensitivity_preset
    if s.stage2_mode not in STAGE2_MODES:
        s.stage2_mode = defaults.stage2_mode
    if s.quarantine_mode not in QUARANTINE_MODES:
        s.quarantine_mode = defaults.quarantine_mode
    if s.ui_language not in UI_LANGUAGES:
        s.ui_language = defaults.ui_language
    s.min_duration_sec = max(0.0, float(s.min_duration_sec))
    s.min_file_size_kb = max(0, int(s.min_file_size_kb))
    s.workers = max(0, int(s.workers))
    s.include_images = bool(s.include_images)
    s.custom_quarantine_dir = str(s.custom_quarantine_dir or "")
    return s


def load_settings(data_dir: Path) -> AppSettings:
    path = Path(data_dir) / SETTINGS_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError
    except (OSError, ValueError):
        return AppSettings()
    known = {f.name for f in fields(AppSettings)}
    try:
        return _sanitize(AppSettings(**{k: v for k, v in raw.items() if k in known}))
    except (TypeError, ValueError):
        return AppSettings()


def save_settings(data_dir: Path, settings: AppSettings) -> AppSettings:
    settings = _sanitize(settings)
    d = Path(data_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (SETTINGS_FILE + ".tmp")
    tmp.write_text(json.dumps(asdict(settings), ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(d / SETTINGS_FILE)
    return settings


def settings_to_dedup_config(settings: AppSettings) -> DedupConfig:
    cfg = DedupConfig(
        max_hamming=PRESET_HAMMING[settings.sensitivity_preset],
        include_images=settings.include_images,
        stage2_mode=settings.stage2_mode,
        use_stage2=settings.stage2_mode != "off",
    )
    if settings.workers > 0:
        cfg.workers = settings.workers
    return cfg
