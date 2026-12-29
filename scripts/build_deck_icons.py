"""Turn icons of the Lucide set into outlines that a slide can hold as plain shapes (ADR-247).

Run once by hand with a Python that has fontTools:
    python3 scripts/build_deck_icons.py <lucide-react>/dist/esm/icons configs/deck_icons.json
Lucide is under the ISC licence; its notice is kept in the output.
"""

import json
import re
import sys
from pathlib import Path

from fontTools.pens.recordingPen import RecordingPen
from fontTools.svgLib.path import parse_path

# The icon of Lucide and what it stands for; CORE reads the second.
ICONS = {
    "droplet": "nước, giọt nước",
    "droplets": "độ ẩm, hơi nước",
    "sun": "mặt trời, nắng, nhiệt",
    "cloud": "mây, bầu trời",
    "cloud-rain": "mưa",
    "waves": "biển, sông, dòng chảy",
    "leaf": "lá, môi trường xanh",
    "trees": "rừng, cây cối",
    "sprout": "mầm, gieo trồng, phát triển",
    "flower-2": "hoa",
    "mountain": "núi, địa hình",
    "flame": "lửa, cháy",
    "wind": "gió, không khí",
    "snowflake": "lạnh, tuyết",
    "thermometer": "nhiệt độ, sốt",
    "zap": "điện, năng lượng, nhanh",
    "lightbulb": "ý tưởng, gợi ý, ghi nhớ",
    "book-open": "sách, bài học, đọc",
    "graduation-cap": "học tập, tốt nghiệp",
    "pencil": "viết, bài tập",
    "school": "trường học",
    "microscope": "nghiên cứu, vi sinh",
    "flask-conical": "thí nghiệm, hóa học",
    "atom": "vật lý, khoa học",
    "calculator": "tính toán, toán học",
    "globe": "thế giới, quốc tế",
    "map": "bản đồ, lãnh thổ",
    "map-pin": "địa điểm, vị trí",
    "compass": "định hướng, khám phá",
    "landmark": "di tích, cơ quan, ngân hàng",
    "castle": "thành trì, kinh thành",
    "scroll-text": "sử liệu, chiếu chỉ, văn bản cổ",
    "swords": "chiến đấu, trận đánh",
    "shield": "bảo vệ, phòng thủ, an toàn",
    "flag": "chiến thắng, mục tiêu, quốc gia",
    "crown": "vua, lãnh đạo",
    "hourglass": "giai đoạn, chờ đợi",
    "calendar": "ngày tháng, lịch",
    "clock": "thời gian, giờ",
    "users": "nhóm người, nhân dân, đội ngũ",
    "user": "một người, nhân vật",
    "baby": "trẻ em",
    "heart": "tình cảm, yêu thương",
    "heart-pulse": "sức khỏe, tim mạch",
    "stethoscope": "khám bệnh, bác sĩ",
    "pill": "thuốc",
    "syringe": "tiêm, vắc-xin",
    "hospital": "bệnh viện",
    "brain": "tư duy, trí tuệ",
    "eye": "quan sát, nhìn",
    "hand": "tay, vệ sinh tay",
    "handshake": "hợp tác, thỏa thuận",
    "house": "nhà ở, gia đình",
    "building-2": "công ty, đô thị",
    "factory": "sản xuất, công nghiệp",
    "store": "cửa hàng",
    "shopping-cart": "mua bán, bán hàng",
    "package": "hàng hóa, sản phẩm",
    "truck": "vận chuyển, giao hàng",
    "car": "ô tô, giao thông",
    "bike": "xe đạp",
    "plane": "máy bay, du lịch",
    "ship": "tàu thuyền",
    "wrench": "sửa chữa, bảo trì",
    "hammer": "xây dựng, thi công",
    "cog": "vận hành, cơ chế, cài đặt",
    "cpu": "chip, máy móc",
    "laptop": "máy tính",
    "smartphone": "điện thoại, ứng dụng",
    "wifi": "mạng, kết nối",
    "database": "dữ liệu",
    "bot": "trí tuệ nhân tạo, tự động",
    "rocket": "khởi động, tăng tốc",
    "satellite": "vũ trụ, vệ tinh",
    "camera": "chụp ảnh",
    "film": "phim, video",
    "music": "âm nhạc",
    "palette": "mỹ thuật, màu sắc",
    "drama": "sân khấu, lễ hội",
    "trophy": "thành tích, giải thưởng",
    "target": "mục tiêu, trọng tâm",
    "dumbbell": "thể thao, tập luyện",
    "utensils": "ăn uống, món ăn",
    "coffee": "cà phê, đồ uống",
    "apple": "trái cây, dinh dưỡng",
    "wheat": "lúa, nông nghiệp",
    "fish": "cá, thủy sản",
    "cat": "thú cưng, động vật",
    "bug": "côn trùng, muỗi, sâu bệnh",
    "recycle": "tái chế",
    "trash-2": "rác, loại bỏ",
    "lock": "bảo mật, cấm",
    "key": "chìa khóa, điểm mấu chốt",
    "bell": "nhắc nhở, thông báo",
    "message-circle": "trao đổi, ý kiến",
    "mail": "thư, email",
    "phone": "gọi điện, liên hệ",
    "megaphone": "tuyên truyền, quảng bá",
    "search": "tìm hiểu, tra cứu",
    "circle-check-big": "nên làm, đúng, hoàn thành",
    "list-checks": "danh sách việc, kiểm tra",
    "circle-x": "không nên, sai",
    "triangle-alert": "cảnh báo, nguy hiểm, rủi ro",
    "info": "thông tin, khái niệm",
    "circle-question-mark": "câu hỏi",
    "star": "nổi bật, ưu điểm",
    "gift": "quà, ưu đãi",
    "wallet": "chi tiêu, ví tiền",
    "coins": "tiền, doanh thu",
    "banknote": "tiền mặt, lương",
    "chart-column": "số liệu, báo cáo",
    "trending-up": "tăng, phát triển",
    "trending-down": "giảm, suy thoái",
    "percent": "tỷ lệ, lãi suất",
    "scale": "công bằng, cân nhắc, so sánh",
    "gavel": "luật, xử phạt",
    "file-text": "tài liệu, hồ sơ",
    "signature": "ký kết, hợp đồng",
    "clipboard-list": "kế hoạch, quy định",
    "folder": "lưu trữ",
    "puzzle": "giải pháp, mảnh ghép",
    "layers": "thành phần, tầng lớp",
    "git-branch": "phân loại, nhánh",
    "refresh-cw": "tuần hoàn, lặp lại",
    "link": "liên kết, quan hệ",
    "sparkles": "mới, đẹp, sáng tạo",
    "moon": "ban đêm, mặt trăng",
    "tent": "cắm trại, dã ngoại",
    "umbrella": "che chắn, phòng ngừa",
    "siren": "khẩn cấp, cấp cứu",
    "hard-hat": "an toàn lao động",
    "bed": "nghỉ ngơi, giấc ngủ",
    "soup": "nấu ăn, món nóng",
}
NOTICE = (
    "Lucide v0.525.0, ISC License. Copyright (c) for portions of Lucide are held by Cole Bemis "
    "2013-2022 as part of Feather (MIT). All other copyright (c) for Lucide are held by Lucide "
    "Contributors 2022. Permission to use, copy, modify, and/or distribute this software for any "
    "purpose with or without fee is hereby granted, provided that the above copyright notice and "
    'this permission notice appear in all copies. THE SOFTWARE IS PROVIDED "AS IS" AND THE '
    "AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED "
    "WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY "
    "SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM "
    "LOSS OF USE, DATA OR PROFITS, WHETHER IN AN ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS "
    "ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE."
)
NODE = re.compile(r'\[\s*"(\w+)",\s*\{(.*?)\}\s*\]', re.S)
VALUE = re.compile(r'"?(\w+)"?:\s*"([^"]*)"')


def as_path(kind, values):
    """The path data of one element of an icon."""
    n = {
        key: float(value)
        for key, value in values.items()
        if re.fullmatch(r"-?[\d.]+", value)
    }
    if kind == "path":
        return values["d"]
    if kind == "line":
        return f"M{n['x1']} {n['y1']}L{n['x2']} {n['y2']}"
    if kind in ("polyline", "polygon"):
        return f"M{values['points']}" + ("Z" if kind == "polygon" else "")
    if kind in ("circle", "ellipse"):
        rx, ry = n.get("rx", n.get("r")), n.get("ry", n.get("r"))
        x, y = n["cx"], n["cy"]
        return (
            f"M{x - rx} {y}A{rx} {ry} 0 1 0 {x + rx} {y}A{rx} {ry} 0 1 0 {x - rx} {y}Z"
        )
    if kind == "rect":
        x, y, w, h = n.get("x", 0), n.get("y", 0), n["width"], n["height"]
        r = n.get("rx", n.get("ry", 0))
        if not r:
            return f"M{x} {y}h{w}v{h}h{-w}Z"
        return (
            f"M{x + r} {y}h{w - 2 * r}a{r} {r} 0 0 1 {r} {r}v{h - 2 * r}a{r} {r} 0 0 1 {-r} {r}"
            f"h{-(w - 2 * r)}a{r} {r} 0 0 1 {-r} {-r}v{-(h - 2 * r)}a{r} {r} 0 0 1 {r} {-r}Z"
        )
    raise ValueError(kind)


def commands(data):
    """Path data as [letter, x, y, ...] in thousandths of the 24 x 24 field."""
    pen = RecordingPen()
    parse_path(data, pen)
    letters = {
        "moveTo": "M",
        "lineTo": "L",
        "curveTo": "C",
        "qCurveTo": "Q",
        "closePath": "Z",
    }
    return [
        [letters[name], *(round(value * 1000) for point in points for value in point)]
        for name, points in pen.value
        if name in letters
    ]


def main(source, target):
    icons = {}
    for name, use in ICONS.items():
        text = (Path(source) / f"{name}.js").read_text(encoding="utf-8")
        body = text.partition("__iconNode = ")[2].partition("];\n")[0]
        found = [
            as_path(kind, dict(VALUE.findall(rest)))
            for kind, rest in NODE.findall(body)
        ]
        if not found:
            raise ValueError(name)
        icons[name] = dict(
            use=use, path=[one for data in found for one in commands(data)]
        )
    lines = [
        f"{json.dumps(name)}: {json.dumps(icon, ensure_ascii=False)}"
        for name, icon in icons.items()
    ]
    Path(target).write_text(
        '{"about": '
        + json.dumps(NOTICE)
        + ',\n"icons": {\n'
        + ",\n".join(lines)
        + "\n}}\n",
        encoding="utf-8",
    )
    print(len(icons), Path(target).stat().st_size)


if __name__ == "__main__":
    main(*sys.argv[1:])
