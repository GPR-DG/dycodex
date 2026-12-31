from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

from app_state import AppForegroundState, parse_foreground_from_dumpsys
from adb_device import run_device_adb
from config import AppConfig, DEFAULT_DOUYIN_PACKAGE_ALLOWLIST
from page_snapshot import PageSnapshot

DEFAULT_OVERLAY_PACKAGES = [
    "com.google.android.accessibility.switchaccess",
    "com.android.systemui",
    "com.google.android.inputmethod.latin",
    "com.sohu.inputmethod.sogou",
    "com.baidu.input",
    "com.iflytek.inputmethod",
    "android",
    "com.miui.securitycenter",
    "com.miui.home",
]


@dataclass(frozen=True)
class ForegroundEvidence:
    app_current_package: str | None = None
    app_current_activity: str | None = None
    dumpsys_top_package: str | None = None
    dumpsys_top_activity: str | None = None
    xml_package_distribution: dict[str, int] = field(default_factory=dict)
    douyin_node_ratio: float = 0.0
    overlay_package_detected: bool = False
    overlay_package_name: str | None = None
    is_system_overlay: bool = False
    is_input_method_overlay: bool = False
    is_accessibility_overlay: bool = False
    is_permission_dialog: bool = False
    final_foreground_status: str = "unknown"
    confidence: float = 0.0
    reason: str = "no evidence"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _allowlist(_config: AppConfig | None) -> list[str]:
    return list(DEFAULT_DOUYIN_PACKAGE_ALLOWLIST)


def _overlay_packages(config: AppConfig | None) -> list[str]:
    configured = getattr(config, "overlay_package_allowlist", None) if config else None
    return list(configured or DEFAULT_OVERLAY_PACKAGES)


def _is_douyin(package: str | None, config: AppConfig | None) -> bool:
    return bool(package and package in _allowlist(config))


def _overlay_kind(package: str | None, config: AppConfig | None) -> tuple[bool, bool, bool, bool]:
    if not package:
        return False, False, False, False
    overlays = _overlay_packages(config)
    overlay = package in overlays or package.startswith("com.android.") or package.startswith("com.miui.")
    accessibility = "accessibility" in package or "switchaccess" in package
    input_method = "input" in package or "sogou" in package or "iflytek" in package
    system = package == "android" or package.startswith("com.android.") or package.startswith("com.miui.")
    return overlay, system, input_method, accessibility


def _dumpsys_foreground(serial: str, config: AppConfig) -> tuple[str | None, str | None, str]:
    result = run_device_adb(serial, ["shell", "dumpsys", "window"], timeout=config.app_state_timeout_seconds, adb_path=config.adb_path)
    raw = "\n".join(item for item in [result.stdout, result.stderr] if item)
    package, activity = parse_foreground_from_dumpsys(raw) if result.ok else (None, None)
    return package, activity, raw


def verify_foreground(
    serial: str,
    config: AppConfig,
    app_state: AppForegroundState | None,
    snapshot: PageSnapshot | None,
    force_dumpsys: bool = False,
) -> ForegroundEvidence:
    app_package = app_state.package_name if app_state else None
    app_activity = app_state.activity_name if app_state else None
    overlay, is_system, is_input, is_accessibility = _overlay_kind(app_package, config)
    dumpsys_package = None
    dumpsys_activity = None
    if force_dumpsys:
        dumpsys_package, dumpsys_activity, _ = _dumpsys_foreground(serial, config)
    xml_distribution = snapshot.package_distribution if snapshot else {}
    douyin_ratio = snapshot.douyin_node_ratio if snapshot else 0.0
    xml_says_douyin = douyin_ratio >= 0.25 or any(_is_douyin(pkg, config) and count > 0 for pkg, count in xml_distribution.items())
    app_says_douyin = _is_douyin(app_package, config)
    dumpsys_says_douyin = _is_douyin(dumpsys_package, config)

    if app_says_douyin or dumpsys_says_douyin:
        return ForegroundEvidence(app_package, app_activity, dumpsys_package, dumpsys_activity, xml_distribution, douyin_ratio, overlay, app_package if overlay else None, is_system, is_input, is_accessibility, False, "douyin_foreground", 0.95, "app_current_or_dumpsys_douyin")
    if overlay and xml_says_douyin:
        return ForegroundEvidence(app_package, app_activity, dumpsys_package, dumpsys_activity, xml_distribution, douyin_ratio, True, app_package, is_system, is_input, is_accessibility, app_package == "android" or app_package == "com.android.permissioncontroller", "overlay_on_douyin", 0.85, "overlay_package_but_xml_douyin_nodes_high")
    if force_dumpsys and not app_says_douyin and not dumpsys_says_douyin and not xml_says_douyin and app_package:
        return ForegroundEvidence(app_package, app_activity, dumpsys_package, dumpsys_activity, xml_distribution, douyin_ratio, overlay, app_package if overlay else None, is_system, is_input, is_accessibility, False, "not_douyin_foreground", 0.90, "app_current_dumpsys_xml_all_not_douyin")
    if app_package and not _is_douyin(app_package, config) and xml_says_douyin:
        return ForegroundEvidence(app_package, app_activity, dumpsys_package, dumpsys_activity, xml_distribution, douyin_ratio, overlay, app_package if overlay else None, is_system, is_input, is_accessibility, False, "foreground_uncertain", 0.55, "app_current_not_douyin_but_xml_douyin_nodes_present")
    return ForegroundEvidence(app_package, app_activity, dumpsys_package, dumpsys_activity, xml_distribution, douyin_ratio, overlay, app_package if overlay else None, is_system, is_input, is_accessibility, False, "unknown", 0.30, "insufficient_foreground_evidence")
