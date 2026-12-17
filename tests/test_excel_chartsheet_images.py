"""Uploaded Excel files reach Pillow through images embedded in chartsheets (#255).

openpyxl reads every chartsheet's drawing and opens each embedded image with Pillow, even in the
read-only mode pandas uses, and then discards it. Uploaded workbooks are untrusted, so the Pillow
in every environment that ingests them must be the patched 13 line. These tests build a synthetic
workbook (a data sheet plus a chartsheet holding a chart and a small PNG), prove the ingestion path
really decodes the chartsheet image, and pin the patched Pillow line for whichever environment runs
them: the production environment and the Streamlit developer environment (CI's ``streamlit-dev``
job runs this file too).
"""

from __future__ import annotations

import zipfile
from io import BytesIO
from typing import Any

import PIL
import pytest
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.drawing import image as openpyxl_image
from PIL import Image

from src.ingestion.tabular_loader import load_tabular_file

DRAWING = "xl/drawings/drawing1.xml"
DRAWING_RELS = "xl/drawings/_rels/drawing1.xml.rels"
MEDIA = "xl/media/image1.png"
PICTURE_ANCHOR = (
    '<absoluteAnchor><pos x="0" y="0" /><ext cx="38100" cy="28575" />'
    '<pic><nvPicPr><cNvPr id="2" name="Picture 1" /><cNvPicPr /></nvPicPr>'
    '<blipFill><a:blip r:embed="rIdImage" /><a:stretch><a:fillRect /></a:stretch></blipFill>'
    '<spPr><a:prstGeom prst="rect"><a:avLst /></a:prstGeom></spPr></pic>'
    "<clientData /></absoluteAnchor>"
)
IMAGE_RELATIONSHIP = (
    '<Relationship Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image"'
    ' Target="/xl/media/image1.png" Id="rIdImage" />'
)
PNG_DEFAULT = '<Default Extension="png" ContentType="image/png" />'


def _png() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (4, 3), (200, 10, 10)).save(buffer, format="PNG")
    return buffer.getvalue()


def _workbook_with_chartsheet_image(image_bytes: bytes) -> bytes:
    """Return an .xlsx whose second sheet is a chartsheet with a chart and an embedded image."""
    workbook = Workbook()
    data = workbook.active
    assert data is not None
    data.title = "Data"
    for row in (("merchant", "amount"), ("A", 10), ("B", 20)):
        data.append(row)
    chart = BarChart()
    chart.add_data(Reference(data, min_col=2, min_row=1, max_row=3), titles_from_data=True)
    workbook.create_chartsheet("Chart").add_chart(chart)
    plain = BytesIO()
    workbook.save(plain)

    source = zipfile.ZipFile(BytesIO(plain.getvalue()))
    # The only drawing in the workbook belongs to the chartsheet.
    assert source.read("xl/chartsheets/_rels/sheet1.xml.rels").decode().count(DRAWING) == 1
    patched = BytesIO()
    with zipfile.ZipFile(patched, "w", zipfile.ZIP_DEFLATED) as target:
        for name in source.namelist():
            part = source.read(name).decode()
            if name == DRAWING:
                part = part.replace("</wsDr>", PICTURE_ANCHOR + "</wsDr>")
            elif name == DRAWING_RELS:
                part = part.replace("</Relationships>", IMAGE_RELATIONSHIP + "</Relationships>")
            elif name == "[Content_Types].xml":
                part = part.replace("<Override ", PNG_DEFAULT + "<Override ", 1)
            target.writestr(name, part)
        target.writestr(MEDIA, image_bytes)
    return patched.getvalue()


@pytest.fixture
def pillow_opens(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the format of every image openpyxl opens with Pillow."""
    formats: list[str] = []
    real_open = Image.open

    def spy(fp: Any, *args: Any, **kwargs: Any) -> Image.Image:
        try:
            opened = real_open(fp, *args, **kwargs)
        except Exception:
            formats.append("unreadable")
            raise
        formats.append(str(opened.format))
        return opened

    pillow = openpyxl_image.PILImage
    assert pillow is not False, "openpyxl drops images when Pillow is missing"
    monkeypatch.setattr(pillow, "open", spy)
    return formats


def test_ingesting_a_workbook_decodes_its_chartsheet_image_with_pillow(
    pillow_opens: list[str],
) -> None:
    loaded = load_tabular_file(BytesIO(_workbook_with_chartsheet_image(_png())), "book.xlsx")

    assert loaded.dataframe.to_dict("list") == {"merchant": ["A", "B"], "amount": [10, 20]}
    assert "PNG" in pillow_opens  # the uploaded image reached Pillow's decoder


def test_an_unreadable_chartsheet_image_does_not_block_ingestion(
    pillow_opens: list[str],
) -> None:
    with pytest.warns(UserWarning, match="cannot be read"):
        loaded = load_tabular_file(
            BytesIO(_workbook_with_chartsheet_image(b"not an image")), "book.xlsx"
        )

    assert loaded.dataframe.to_dict("list") == {"merchant": ["A", "B"], "amount": [10, 20]}
    assert pillow_opens == ["unreadable"]


def test_the_pillow_that_decodes_uploads_is_the_patched_line() -> None:
    # Pillow 12.3.0 and earlier have image-decoding advisories fixed only in 13.0.0 (#255).
    assert int(PIL.__version__.split(".")[0]) >= 13
