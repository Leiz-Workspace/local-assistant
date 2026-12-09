"""Refuse active, external, oversized or disguised slide decks in verify_pptx_output (ADR-209 §8.2)."""

import io
import zipfile

import pytest

from src.infrastructure import office_output_checks
from src.infrastructure.office_output_checks import OutputRejected, verify_pptx_output
from tests.office_builders import MAIN_TYPE, pptx_bytes

PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
PML = "http://schemas.openxmlformats.org/presentationml/2006/main"
DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
ODR = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def rewrite(data, changes):
    """Return a copy of a package with some members replaced or added (None removes one)."""
    with zipfile.ZipFile(io.BytesIO(data)) as source:
        parts = {name: source.read(name) for name in source.namelist()}
    for name, value in changes.items():
        if value is None:
            parts.pop(name, None)
        else:
            parts[name] = value.encode() if isinstance(value, str) else value
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as package:
        for name, value in parts.items():
            package.writestr(name, value)
    return output.getvalue()


def content_types(data):
    """Return the [Content_Types].xml text of a package."""
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return package.read("[Content_Types].xml").decode()


def refused(data, code="output_rejected", **options):
    """Assert the deck is refused with the given code."""
    with pytest.raises(OutputRejected) as error:
        verify_pptx_output(data, **options)
    assert error.value.code == code


def test_a_plain_deck_passes_and_reports_its_slides():
    """A plain presentation with internal relationships passes and counts its slides."""
    checks = verify_pptx_output(pptx_bytes([["Một"], ["Hai"], ["Ba"]]))
    assert checks["slides"] == 3 and checks["parts"] >= 6


@pytest.mark.parametrize(
    "main_type",
    [
        "application/vnd.ms-powerpoint.presentation.macroEnabled.main+xml",
        "application/vnd.openxmlformats-officedocument.presentationml.slideshow.main+xml",
        "application/vnd.openxmlformats-officedocument.presentationml.template.main+xml",
    ],
    ids=["macro-enabled", "slideshow", "template"],
)
def test_macro_enabled_slideshow_and_template_types_are_refused(main_type):
    """Only the plain presentation main content type is accepted."""
    data = pptx_bytes([["x"]])
    types = content_types(data).replace(MAIN_TYPE, main_type)
    refused(rewrite(data, {"[Content_Types].xml": types}))


def test_vba_project_member_is_refused():
    """A vbaProject.bin part is refused even when nothing references it."""
    refused(pptx_bytes([["x"]], extra={"ppt/vbaProject.bin": "\x00macro"}))


def test_ole_embedding_is_refused():
    """An embedded OLE object part and an oleObj element are both refused."""
    refused(pptx_bytes([["x"]], extra={"ppt/embeddings/oleObject1.bin": "\x00ole"}))
    slide = (
        f'<?xml version="1.0" encoding="UTF-8"?><p:sld xmlns:p="{PML}" xmlns:a="{DML}">'
        "<p:cSld><p:spTree><p:graphicFrame><a:graphic><a:graphicData>"
        '<p:oleObj progId="Package"/></a:graphicData></a:graphic></p:graphicFrame>'
        "</p:spTree></p:cSld></p:sld>"
    )
    refused(pptx_bytes([["x"]], extra={"ppt/slides/slide1.xml": slide}))


def test_external_hyperlink_and_click_actions_are_refused():
    """An external relationship and a click action (which can launch a program) are refused."""
    refused(pptx_bytes([["x"]], external_link=True))
    slide = (
        f'<?xml version="1.0" encoding="UTF-8"?><p:sld xmlns:p="{PML}" xmlns:a="{DML}" '
        f'xmlns:r="{ODR}"><p:cSld><p:spTree><p:sp><p:nvSpPr><p:cNvPr id="2" name="a">'
        '<a:hlinkClick r:id="" action="ppaction://program"/></p:cNvPr></p:nvSpPr>'
        "</p:sp></p:spTree></p:cSld></p:sld>"
    )
    refused(pptx_bytes([["x"]], extra={"ppt/slides/slide1.xml": slide}))


def test_linked_media_and_sound_are_refused():
    """Slide sounds and linked media files are refused."""
    for element in ("<p:snd/>", "<a:videoFile/>", "<a:wavAudioFile/>"):
        slide = (
            f'<?xml version="1.0" encoding="UTF-8"?><p:sld xmlns:p="{PML}" '
            f'xmlns:a="{DML}"><p:cSld><p:spTree>{element}</p:spTree></p:cSld></p:sld>'
        )
        refused(pptx_bytes([["x"]], extra={"ppt/slides/slide1.xml": slide}))


def test_a_zip_bomb_is_refused_by_its_expanded_size(monkeypatch):
    """A member whose expanded size passes the package cap is refused before it is read."""
    monkeypatch.setattr(office_output_checks, "MAX_EXPANDED", 1024 * 1024)
    bomb = pptx_bytes([["x"]], extra={"ppt/media/filler.bin": b"\x00" * (2 * 1024**2)})
    assert len(bomb) < 64 * 1024
    refused(bomb, "output_limits_exceeded")


def test_the_slide_cap_is_enforced():
    """More than MAX_PPTX_SLIDES slides is over the limits; exactly the cap passes."""
    cap = office_output_checks.MAX_PPTX_SLIDES
    assert verify_pptx_output(pptx_bytes([["x"]] * cap))["slides"] == cap
    refused(pptx_bytes([["x"]] * (cap + 1)), "output_limits_exceeded")


def test_broken_and_disguised_packages_are_refused():
    """Not a ZIP, a docx main part, a missing main part or an unsafe member name are refused."""
    refused(b"%PDF-1.7 not a deck")
    refused(b"PK\x03\x04broken")
    data = pptx_bytes([["x"]])
    refused(rewrite(data, {"ppt/presentation.xml": None}))
    refused(rewrite(data, {"../evil.xml": "<x/>"}))
    word = content_types(data).replace(
        MAIN_TYPE,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    )
    refused(rewrite(data, {"[Content_Types].xml": word}))


def test_rooted_targets_pass_only_in_verify_mode_and_must_exist():
    """Targets written from the package root are accepted for verify mode when they exist."""
    data = pptx_bytes([["x"]])
    rooted = (
        f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="{PKG}">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/'
        '2006/relationships/slide" Target="/ppt/slides/slide1.xml"/></Relationships>'
    )
    absolute = rewrite(data, {"ppt/_rels/presentation.xml.rels": rooted})
    refused(absolute)
    assert verify_pptx_output(absolute, absolute=True)["slides"] == 1
    missing = rooted.replace("slide1.xml", "slide9.xml")
    refused(rewrite(data, {"ppt/_rels/presentation.xml.rels": missing}), absolute=True)
    network = rooted.replace("/ppt/slides/slide1.xml", "//host/share/slide1.xml")
    refused(rewrite(data, {"ppt/_rels/presentation.xml.rels": network}), absolute=True)
