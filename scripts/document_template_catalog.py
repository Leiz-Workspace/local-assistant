"""Print the catalogue of the Vietnamese document templates as Markdown (ADR-232).

Run from ``ai/``: ``uv run --no-sync python -m scripts.document_template_catalog > docs/DOCUMENT_TEMPLATES.md``
"""

from src.application.services.document_templates import library

STATUS = {
    "the_thuc": "thể thức theo quy định",
    "bat_buoc": "biểu mẫu bắt buộc, cần đối chiếu bản gốc",
    "thong_dung": "mẫu thông dụng",
}


def catalog():
    """The Markdown text: one table per group, with each basis and the day it was checked."""
    groups = {}
    for template in library().values():
        groups.setdefault(template["group"], []).append(template)
    total = sum(len(items) for items in groups.values())
    lines = [
        "# Danh mục mẫu văn bản",
        "",
        "> Tệp này được sinh từ `configs/document_templates/` bằng "
        "`scripts/document_template_catalog.py`. Sửa mẫu ở tệp JSON rồi sinh lại.",
        "",
        f"Có {total} mẫu. Cách hoạt động và giới hạn: ADR-232.",
    ]
    for group, items in groups.items():
        lines += [
            "",
            f"## {group} ({len(items)})",
            "",
            "| Mẫu | Mã | Loại | Căn cứ (ngày kiểm tra) |",
            "|---|---|---|---|",
        ]
        for item in items:
            basis = "<br>".join(
                f"[{entry['text']}]({entry['url']}) ({entry['checked']})"
                for entry in item["basis"]
            )
            if item.get("valid_until"):
                basis += f"<br>Chắc chắn đến {item['valid_until']}"
            status = STATUS[item["status"]]
            if "đã so với bản gốc" in item.get("note", ""):
                status = "biểu mẫu bắt buộc, đã so với bản gốc"
            lines.append(
                f"| {item['name']} | `{item['id']}` | {status} | "
                f"{basis or 'không có quy định riêng'} |"
            )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    print(catalog(), end="")
