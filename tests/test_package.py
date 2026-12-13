import json
from pathlib import Path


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
    assert json.loads((root / "hacs.json").read_text())["name"] == manifest["name"]
    assert (integration / "brand/icon.png").read_bytes().startswith(b"\x89PNG")
    js = (integration / "frontend/hvac-manager.js").read_text(encoding="utf-8")
    assert "hvac-manager-card" in js and "hvac-manager-panel" in js
    assert "hvac_manager/subscribe" in js
    for service in (
        "set_hold",
        "set_ready_by",
        "resume",
        "release_peak",
        "undo_learning",
    ):
        assert service in js
