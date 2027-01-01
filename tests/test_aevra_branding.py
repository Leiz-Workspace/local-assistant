"""Verify exact Aevra logo provenance, terminal identity and nondestructive web branding across authenticated UI routes."""

import hashlib
import io
import json
import logging
import re
from pathlib import Path

import pytest
from PIL import Image

from apps.branding import identity
from apps.branding.build import SOURCE, prepare
from apps.cli import main as cli
from tests import test_product_harness as harness_tests

product_client = harness_tests.product_client
bearer = harness_tests.bearer
pair = harness_tests.pair
LOGGER = logging.getLogger(__name__)
REPO = Path(__file__).resolve().parents[1]
OWNER_SHA256 = "c008d9494b413c2b852fdd4939f26e721e17caf83722538487a870740f1180ca"


def test_owner_logo_and_icon_manifest_are_exact_and_reproducible(tmp_path):
    """Rebuild from the shipped source copy without requiring the owner's untracked asset folder in CI."""
    source = tmp_path / "source"
    source.mkdir()
    png = identity.resource("logo.png")
    (source / SOURCE).write_bytes(png)
    manifest = prepare(source, tmp_path / "assets")
    packaged = json.loads((identity.ROOT / "manifest.json").read_text())
    assert manifest == packaged
    assert manifest["source_files"] == {SOURCE: hashlib.sha256(png).hexdigest()}
    assert hashlib.sha256(png).hexdigest() == OWNER_SHA256
    assert set(manifest["files"]) == set(identity.FILES)
    assert sorted(p.name for p in identity.ROOT.iterdir()) == sorted(
        {*identity.FILES, "manifest.json"}
    )
    logo = Image.open(io.BytesIO(png))
    assert logo.format == "PNG" and logo.mode == "RGBA" and logo.size == (1024, 1024)
    for name, size in (("icon.png", 512), ("icon-192.png", 192), ("icon-180.png", 180)):
        icon = Image.open(io.BytesIO(identity.resource(name)))
        assert icon.format == "PNG" and icon.size == (size, size)
        assert icon.mode == "RGBA" and icon.getpixel((0, 0))[3] == 0
        assert icon.getextrema()[3] == (0, 255)
        assert len({icon.getpixel((size // 2, y))[:3] for y in range(size)}) > 8
    favicon = Image.open(io.BytesIO(identity.resource("favicon.ico")))
    assert favicon.format == "ICO"
    assert set(favicon.info["sizes"]) == {(16, 16), (32, 32), (48, 48), (64, 64)}
    assert favicon.convert("RGBA").getpixel((0, 0))[3] == 0
    with pytest.raises(FileExistsError):
        prepare(source, tmp_path / "assets")
    LOGGER.info("test_aevra_exact_logo_and_icon_provenance_verified")


def test_owner_source_copy_matches_packaged_logo():
    """Keep the owner's colored dragon source in the asset folder byte-identical to the served logo."""
    stored = REPO / "aevra-logo-assets" / SOURCE
    assert stored.read_bytes() == identity.resource("logo.png")


def test_static_ui_uses_png_brand_files_without_light_theme_inversion():
    """Every UI reference points at a registered PNG/ICO file and the colored logo is never color-inverted."""
    static = REPO / "apps/harness/static"
    texts = {
        path: path.read_text()
        for path in static.rglob("*")
        if path.suffix in {".html", ".js", ".css"} and path.is_file()
    }
    referenced = set()
    for path, text in texts.items():
        assert "logo.svg" not in text and "icon.svg" not in text, path
        referenced.update(re.findall(r"/aevra/brand/([A-Za-z0-9._-]+)", text))
    assert referenced and referenced <= identity.FILES
    assert {"icon-192.png", "icon-180.png", "favicon.ico"} <= referenced
    css = texts[static / "aevra/app.css"]
    assert not re.search(r"(\.brand|\.empty-chat) img[^{]*\{[^}]*invert", css)


def test_build_rejects_wrong_source_format_and_dimensions(tmp_path):
    """Refuse a non-RGBA or wrongly sized source without leaving a partial asset folder."""
    source = tmp_path / "source"
    source.mkdir()
    for index, image in enumerate(
        (Image.new("RGB", (1024, 1024)), Image.new("RGBA", (512, 512)))
    ):
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        (source / SOURCE).write_bytes(buffer.getvalue())
        with pytest.raises(ValueError, match="unsupported_brand_png|dimensions"):
            prepare(source, tmp_path / f"assets-{index}")
        assert not (tmp_path / f"assets-{index}").exists()


def test_removed_svg_brand_resources_are_not_served():
    """Retired white-dragon SVG names are no longer registered resources."""
    for name in ("logo.svg", "icon.svg"):
        with pytest.raises(ValueError, match="unknown"):
            identity.resource(name)


def test_brand_resource_denies_tampering_and_path_escape(tmp_path, monkeypatch):
    """Refuse changed or unregistered packaged bytes without serving arbitrary local paths."""
    monkeypatch.setattr(identity, "ROOT", tmp_path)
    (tmp_path / "manifest.json").write_text(
        json.dumps(dict(files={"logo.png": "0" * 64}))
    )
    (tmp_path / "logo.png").write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        identity.resource("logo.png")
    with pytest.raises(ValueError, match="unknown"):
        identity.resource("../secret")


def test_terminal_logo_and_cli_name_need_no_credentials(capsys, tmp_path):
    """Render the supplied dragon in portable ASCII and expose exact logo metadata in JSON mode."""
    logo = identity.terminal_logo()
    # This form goes to pipes and files, so it has no escape codes at all; the colour art of a
    # real terminal is covered by test_cli_terminal_*.py.
    assert logo.endswith("\nAevra") and "\x1b" not in logo
    art = "\n".join(logo.splitlines()[:-1])
    assert all(ord(char) < 128 for char in art)
    assert len(logo.splitlines()) > 8
    # The colored logo is an opaque disc: an alpha-only rendering would be mostly "@".
    assert len(set(art) - {" "}) >= 5 and art.count("@") < len(art) // 4
    assert cli.main(["--token-file", str(tmp_path / "missing"), "logo"]) == 0
    printed = capsys.readouterr().out
    assert printed == logo + "\n" and "u001b" not in printed
    assert cli.main(["--json", "logo"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["name"] == "Aevra" and payload["logo"].endswith("logo.png")
    assert payload["sha256"] == OWNER_SHA256
    assert cli.parser().prog == "aevra"


def test_brand_index_keeps_upstream_code_and_user_text():
    """Replace only head metadata while retaining source scripts, layout and conversation content byte-for-byte."""
    html = '<html><head><title>llama.cpp</title><link rel="icon" href="old.svg"><link rel="manifest" href="old.webmanifest"><script src="bundle.js"></script></head><body>My llama.cpp conversation</body></html>'
    result = identity.brand_index(html)
    assert "<title>Aevra</title>" in result
    assert "old.svg" not in result and "old.webmanifest" not in result
    assert '<script src="bundle.js"></script>' in result
    assert "<body>My llama.cpp conversation</body>" in result
    assert result.count("/harness-bridge.js") == 1
    with pytest.raises(ValueError, match="head_missing"):
        identity.brand_index("<body>missing head</body>")


def test_web_brand_assets_pairing_and_original_assets_unchanged(product_client):
    """Brand both pairing and chat with the same logo while preserving the upstream signed asset bytes."""
    client, _, settings, assets = product_client
    before = (assets / "index.html").read_bytes()
    assert client.app.title == "Aevra"
    login = client.get("/pair/")
    assert (
        "<title>Aevra</title>" in login.text and "/aevra/brand/icon.png" in login.text
    )
    assert ".svg" not in login.text
    for name in identity.FILES:
        served = client.get(f"/aevra/brand/{name}")
        assert served.status_code == 200 and served.content == identity.resource(name)
    assert (
        client.get("/aevra/brand/icon-192.png").headers["content-type"] == "image/png"
    )
    for retired in ("logo.svg", "icon.svg", "not-registered.svg"):
        assert client.get(f"/aevra/brand/{retired}").status_code == 404
    assert client.get("/aevra/brand.js").status_code == 401
    # Browsers fetch the manifest without cookies, so it must not need a session.
    manifest = client.get("/aevra/manifest.webmanifest")
    assert manifest.status_code == 200 and manifest.json()["name"] == "Aevra"
    assert manifest.json()["icons"] == [
        dict(src="/aevra/brand/icon-192.png", sizes="192x192", type="image/png"),
        dict(src="/aevra/brand/icon.png", sizes="512x512", type="image/png"),
    ]
    for icon in manifest.json()["icons"]:
        served = client.get(icon["src"])
        assert served.status_code == 200
        width = int(icon["sizes"].split("x")[0])
        assert Image.open(io.BytesIO(served.content)).size == (width, width)
    pair(client, settings)
    response = client.get("/")
    assert response.status_code == 200 and "<title>Aevra</title>" in response.text
    assert '<link rel="icon" href="/aevra/brand/favicon.ico"' in response.text
    assert 'href="/aevra/brand/icon-180.png" sizes="180x180"' in response.text
    assert "/aevra/brand/icon.svg" not in response.text
    assert '<link rel="manifest" href="/aevra/manifest.webmanifest">' in response.text
    assert "manifest-src 'self'" in response.headers["content-security-policy"]
    upstream = client.get("/index.html")
    assert upstream.status_code == 200 and "/aevra/brand.js" in upstream.text
    assert "/aevra/brand/icon-192.png" in upstream.text
    for alias, name in (
        ("favicon.svg", "icon-192.png"),
        ("favicon-dark.svg", "icon-192.png"),
        ("apple-touch-icon-180x180.png", "icon-180.png"),
        ("pwa-192x192.png", "icon-192.png"),
        ("pwa-512x512.png", "icon.png"),
    ):
        served = client.get("/" + alias)
        assert served.content == identity.resource(name)
        assert served.headers["content-type"] == "image/png"
    assert client.get("/favicon.ico").content == identity.resource("favicon.ico")
    assert client.get("/aevra/manifest.webmanifest").json()["name"] == "Aevra"
    assert client.get("/aevra/brand.js").status_code == 200
    assert client.get("/aevra/brand.css").status_code == 200
    assert (assets / "index.html").read_bytes() == before


def test_theme_install_uses_new_immutable_transparent_icon_key(tmp_path):
    """Use the proven transparent PNG through an immutable path distinct from former SVG and cached icon resources."""
    first = identity.install_desktop_icon(tmp_path / "icons")
    path = Path(first["path"])
    assert first["name"].startswith("io.aevra.Desktop-transparent-")
    assert path.read_bytes() == identity.resource("icon.png")
    assert path.suffix == ".png" and path.parent == tmp_path / "icons/512x512/apps"
    assert Image.open(path).convert("RGBA").getpixel((0, 0))[3] == 0
    assert identity.install_desktop_icon(tmp_path / "icons") == first
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="desktop_icon_changed"):
        identity.install_desktop_icon(tmp_path / "icons")


def test_theme_install_rejects_linked_targets(tmp_path):
    """Prevent icon installation from overwriting an unrelated file through a link."""
    installed = identity.install_desktop_icon(tmp_path / "icons")
    path = Path(installed["path"])
    path.unlink()
    other = tmp_path / "unrelated"
    other.write_text("Keep this file.")
    path.symlink_to(other)
    with pytest.raises(ValueError, match="unsafe_desktop_icon_target"):
        identity.install_desktop_icon(tmp_path / "icons")
    assert other.read_text() == "Keep this file."


def test_theme_install_rejects_linked_directory_before_writing(tmp_path):
    """Avoid creating icon directories outside the requested tree through an existing linked root."""
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = tmp_path / "icons"
    linked.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe_desktop_icon_directory"):
        identity.install_desktop_icon(linked)
    assert list(outside.iterdir()) == []
