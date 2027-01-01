"""Write the typed contract of turn 12: ``python -m benchmarks.does_not_forget.files <folder>``.

The scan of turn 8, ``quet12.pdf``, has to stand in the same folder; its known text is what the
patterns of ``script.json`` expect.
"""

import sys
from pathlib import Path

from docx import Document

NAME = "hop-dong-thue-xe.docx"
LINES = (
    "Bên A: Hợp tác xã vận tải Đồng Dao. Bên B: ông Trần Hữu Phước.",
    "Điều 1. Bên A cho thuê một xe tải 2,5 tấn, biển số 92C-004.18.",
    "Điều 2. Giá thuê 1.450.000 đồng mỗi ngày, đã gồm bảo hiểm, chưa gồm xăng.",
    "Điều 3. Bên B đặt cọc 12.000.000 đồng, nhận lại khi trả xe nguyên vẹn.",
    "Điều 4. Xe nhận và trả tại bãi số 6 đường Lê Hồng Phong.",
    "Điều 5. Trả xe trễ thì bên B chịu phạt 350.000 đồng cho mỗi giờ.",
    "Điều 6. Hợp đồng có hiệu lực từ ngày 05/01/2027 đến ngày 20/01/2027.",
)


def main(folder):
    """Write the contract into ``folder``."""
    document = Document()
    document.add_heading("Hợp đồng thuê xe tải", 1)
    for line in LINES:
        document.add_paragraph(line)
    document.save(Path(folder) / NAME)


if __name__ == "__main__":
    main(sys.argv[1])
