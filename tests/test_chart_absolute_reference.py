"""Absolute markers in chart references are dropped (live 2026-12-05).

CORE wrote a scatter chart as "Dữ Liệu!$B$2:$B$6" with the anchor "Dữ Liệu!$D$1"; the
whole workbook was refused at plain_cell. A chart range is absolute anyway, so "$" means
nothing there. Any other malformed reference is still refused.
"""

import copy

import pytest

from src.application.services.office_plan_contract import (
    OfficePlanError,
    relative_reference,
    validate_plan,
)

LIVE = {
    "title": "Bảng Chiều Cao Cân Nặng",
    "sheets": [
        {
            "name": "Dữ Liệu",
            "rows": [
                ["STT", "Chiều Cao (cm)", "Cân Nặng (kg)"],
                [1, 160, 55],
                [2, 175, 70],
                [3, 150, 48],
                [4, 182, 80],
                [5, 168, 62],
            ],
            "charts": [
                {
                    "type": "scatter",
                    "data": "Dữ Liệu!$B$2:$B$6",
                    "categories": "Dữ Liệu!$A$2:$A$6",
                    "anchor": "Dữ Liệu!$D$1",
                    "titles_from_data": True,
                }
            ],
        }
    ],
}


def test_the_live_scatter_plan_is_accepted():
    raw = copy.deepcopy(LIVE)
    chart = validate_plan("xlsx", raw)["sheets"][0]["charts"][0]
    assert chart["anchor"] == "D1"
    assert chart["data_sheet"] == chart["categories_sheet"] == "Dữ Liệu"
    assert "$" not in chart["data"] and "$" not in chart["categories"]
    assert raw == LIVE
    again = validate_plan("xlsx", raw, allow_images=True)["sheets"][0]["charts"][0]
    assert again == chart


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        ("$B$2:$B$6", "B2:B6"),
        ("B$2", "B2"),
        ("$D1", "D1"),
        ("B2:C6", "B2:C6"),
        ("$$B2", "$$B2"),
        ("$b$2", "$b$2"),
        ("A1:B2:C3", "A1:B2:C3"),
        (None, None),
    ],
)
def test_only_well_formed_markers_are_dropped(reference, expected):
    assert relative_reference(reference) == expected


@pytest.mark.parametrize("data", ["$$B2:B6", "Dữ Liệu!B2:$", "Khác!$B$2:$B$6"])
def test_malformed_or_unknown_references_are_still_refused(data):
    raw = copy.deepcopy(LIVE)
    raw["sheets"][0]["charts"][0]["data"] = data
    with pytest.raises(OfficePlanError):
        validate_plan("xlsx", raw)
