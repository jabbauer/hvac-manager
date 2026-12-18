import json
from pathlib import Path

import yaml

from custom_components.hvac_manager.const import ASSET_MODULE


def test_t14_package_assets_and_service_contract():
    root = Path(__file__).resolve().parents[1]
    custom = root / "custom_components"
    assert [
        path.name for path in custom.iterdir() if (path / "manifest.json").exists()
    ] == ["hvac_manager"]
    integration = custom / "hvac_manager"
    manifest = json.loads((integration / "manifest.json").read_text())
    assert manifest["config_flow"] and manifest["domain"] == "hvac_manager"
    assert (
        manifest["version"] and manifest["documentation"] and manifest["issue_tracker"]
    )
    hacs = json.loads((root / "hacs.json").read_text())
    assert hacs["name"] == manifest["name"] and hacs["homeassistant"] == "2026.2.0"
    assert (
        ASSET_MODULE == f"/hvac_manager_assets/hvac-manager.js?v={manifest['version']}"
    )
    assert (integration / "strings.json").read_bytes() == (
        integration / "translations/en.json"
    ).read_bytes()
    assert (integration / "brand/icon.png").read_bytes().startswith(b"\x89PNG")
    js = (integration / "frontend/hvac-manager.js").read_text(encoding="utf-8")
    assert "hvac-manager-card" in js and "hvac-manager-panel" in js
    assert "hvac_manager/subscribe" in js
    services = yaml.safe_load(
        (integration / "services.yaml").read_text(encoding="utf-8")
    )
    for service in (
        "set_hold",
        "set_ready_by",
        "resume",
        "release_peak",
        "undo_learning",
    ):
        assert service in services and service in js
