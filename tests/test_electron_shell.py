import json
from pathlib import Path


ROOT = Path(__file__).parents[1]
ELECTRON = ROOT / "desktop/electron"


def test_electron_package_targets_deb_and_pins_security_surface():
    package = json.loads((ELECTRON / "package.json").read_text())
    assert package["build"]["appId"] == "com.aevra.desktop"
    assert package["build"]["linux"]["target"] == ["deb"]
    assert package["devDependencies"]["electron"] == "39.2.6"
    assert package["build"]["afterPack"] == "after-pack.cjs"
    assert "permissions.cjs" in package["build"]["files"]
    assert "downloads.cjs" in package["build"]["files"]
    assert (ELECTRON / "after-pack.cjs").read_text().find("0o4755") >= 0

    main = (ELECTRON / "main.cjs").read_text()
    assert "contextIsolation: true" in main
    assert "sandbox: true" in main
    assert "nodeIntegration: false" in main
    assert "webviewTag: false" in main
    assert 'new URL("/healthz", origin)' in main
    assert 'window.loadURL(origin + "/")' in main
    assert 'process.env.AEVRA_WEB_URL || "http://127.0.0.1:7090"' in main
    # The help page names the stack guard, which runs the app natively with voice and extraction.
    assert 'START_COMMAND = "stacks/bin/aevra-stack up core"' in main
    assert "docker-compose.web.yaml" not in main
    assert 'parsed.pathname !== "/"' in main and "parsed.search" in main
    assert "spawn" not in main and "child_process" not in main
    assert "installPermissions(session.defaultSession, origin)" in main
    assert "setPermissionRequestHandler" not in main
    assert "downloads.onWillDownload(event, item)" in main
    assert "ipcMain.handle(OPEN_CHANNEL" in main
    downloads = (ELECTRON / "downloads.cjs").read_text()
    assert "blob:${origin}/" in downloads
    assert '"/api/v1/harness/generations/"' in downloads
    assert '"/api/v1/harness/artifacts/"' in downloads
    assert "shell.openPath(target)" in downloads
    assert "require(" not in downloads
    assert "Authorization" not in downloads and "token" not in downloads.lower()
    assert "Authorization" not in main
    assert "token" not in main.lower()


def test_electron_renderer_only_receives_metadata_and_the_open_artifact_call():
    """The preload exposes product metadata and one invoke channel; no listeners, sends or environment."""
    preload = (ELECTRON / "preload.cjs").read_text()
    assert "contextBridge.exposeInMainWorld" in preload
    assert preload.count("ipcRenderer.") == 1
    assert 'ipcRenderer.invoke("aevra:open-artifact", String(id))' in preload
    assert "process.env" not in preload
    assert "shell" not in preload


def test_electron_permissions_grant_audio_only_from_the_aevra_origin():
    """Only clipboard writes and microphone-only capture from the Aevra page are granted (ADR-201 S5)."""
    permissions = (ELECTRON / "permissions.cjs").read_text()
    assert (
        'details.mediaTypes.length === 1 && details.mediaTypes[0] === "audio"'
        in permissions
    )
    assert 'details?.mediaType === "audio"' in permissions
    assert "fromAevra(origin, webContents)" in permissions
    assert 'permission === "clipboard-sanitized-write"' in permissions
    assert "setDisplayMediaRequestHandler" not in permissions
    assert "video" not in permissions.replace("video, screen", "")
    assert "require(" not in permissions
