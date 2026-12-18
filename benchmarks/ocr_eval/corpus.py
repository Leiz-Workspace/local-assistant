"""Deterministic synthetic Vietnamese OCR corpus of ADR-225 §3 (round r1).

Part L reproduces the nine pages of the 2026-12-08 bench (same text, fonts, sizes,
degradation order and seed 7). Part X adds the registered hard cases: tables with
merged cells, multi-column pages, phone-photo-like pages (perspective, uneven light,
shadow, blur), strong skew, faded copies, diacritics-heavy text and blank pages.
No owner document is used. Every page stays within the product raster bounds
(<= 2048 px per side, <= 4 MP), so every arm reads the same bytes.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROUND = "r1"
SEED = 22501
LEGACY_SEED = 7
FONT_DIR = Path("/usr/share/fonts/truetype")
FONTS = {
    "dejavu": FONT_DIR / "dejavu/DejaVuSans.ttf",
    "dejavu_bold": FONT_DIR / "dejavu/DejaVuSans-Bold.ttf",
    "dejavu_serif": FONT_DIR / "dejavu/DejaVuSerif.ttf",
    "noto": FONT_DIR / "noto/NotoSans-Regular.ttf",
    "noto_bold": FONT_DIR / "noto/NotoSans-Bold.ttf",
    "noto_serif": FONT_DIR / "noto/NotoSerif-Regular.ttf",
}
FIXTURE = Path(__file__).resolve().parents[2] / "tests/fixtures/ocr/table-vie.png"
MAX_SIDE = 2048
MAX_PIXELS = 4_000_000

# ---------------------------------------------------------------- texts (2026-12-08, unchanged)

P1 = [
    "Hà Nội, ngày 8 tháng 12 năm 2026. Thông báo về việc điều chỉnh lịch làm việc của phòng Kế toán trong quý I: các nhân viên được nghỉ bù vào thứ Bảy, đồng thời phải hoàn thành báo cáo quyết toán trước ngày mười lăm.",
    "Ông Nguyễn Văn Trường, trưởng phòng, đề nghị mọi người kiểm tra kỹ hồ sơ, chứng từ gốc và bảng lương. Những trường hợp sai sót cần được ghi chú rõ ràng, tránh ảnh hưởng đến tiến độ chung của công ty.",
]
P2 = [
    "Mùa thu năm ấy, gió heo may thổi qua những con đường nhỏ ngoằn ngoèo. Bà cụ ngồi bên hiên nhà, kể chuyện thuở xưa cho lũ trẻ nghe: chuyện ông Gióng nhổ tre đánh giặc, chuyện Sơn Tinh và Thủy Tinh tranh giành người đẹp.",
    "Khuỷu tay bà đã run, giọng nói cũng khàn đi nhiều, nhưng đôi mắt vẫn sáng long lanh mỗi khi nhắc đến quê hương. Lũ trẻ chăm chú lắng nghe, thỉnh thoảng lại hỏi dồn dập những câu hỏi ngây thơ.",
]
P3 = [
    "Điều 1. Phạm vi điều chỉnh: Quy định này áp dụng đối với toàn bộ cán bộ, công chức, viên chức và người lao động đang làm việc tại cơ quan.",
    "Điều 2. Trách nhiệm thi hành: Thủ trưởng các đơn vị trực thuộc chịu trách nhiệm tổ chức triển khai, kiểm tra, giám sát việc thực hiện và báo cáo kết quả định kỳ hằng tháng.",
    "Điều 3. Hiệu lực: Quyết định có hiệu lực kể từ ngày ký. Các quy định trước đây trái với quyết định này đều bị bãi bỏ.",
]
SMALL = [
    "Ghi chú: Sản phẩm được bảo hành mười hai tháng kể từ ngày mua. Khách hàng vui lòng giữ lại hóa đơn và phiếu bảo hành để được hỗ trợ. Không áp dụng bảo hành đối với các trường hợp hư hỏng do thiên tai, hỏa hoạn, sử dụng sai hướng dẫn hoặc tự ý tháo lắp, sửa chữa.",
    "Mọi thắc mắc xin liên hệ tổng đài chăm sóc khách hàng 1900 6868 từ tám giờ sáng đến chín giờ tối, kể cả thứ Bảy và Chủ nhật. Xin chân thành cảm ơn quý khách đã tin dùng sản phẩm của chúng tôi.",
]
INVOICE = [
    "Đơn vị bán hàng: Công ty TNHH Thương mại Ánh Dương",
    "Mã số thuế: 0312345678",
    "Địa chỉ: 25 Lê Duẩn, phường Bến Nghé, Quận 1, TP. Hồ Chí Minh",
    "Người mua hàng: Trần Thị Ngọc Hưởng",
    "1. Giấy in A4 Double A, số lượng 10 ram, đơn giá 85.000 đ, thành tiền 850.000 đ",
    "2. Bút bi Thiên Long TL-027, số lượng 50 cây, đơn giá 4.500 đ, thành tiền 225.000 đ",
    "3. Sổ tay bìa da khổ B5, số lượng 12 quyển, đơn giá 62.000 đ, thành tiền 744.000 đ",
    "4. Kẹp giấy inox loại lớn, số lượng 20 hộp, đơn giá 15.000 đ, thành tiền 300.000 đ",
    "Cộng tiền hàng: 2.119.000 đ",
    "Thuế suất GTGT 8%: 169.520 đ",
    "Tổng cộng thanh toán: 2.288.520 đ",
    "Số tiền viết bằng chữ: Hai triệu hai trăm tám mươi tám nghìn năm trăm hai mươi đồng.",
]
T_HEAD = ["STT", "Họ và tên", "Chức vụ", "Lương (đ)"]
T_ROWS = [
    ["1", "Nguyễn Thị Hằng", "Kế toán trưởng", "18.500.000"],
    ["2", "Lê Quốc Việt", "Nhân viên", "11.200.000"],
    ["3", "Phạm Đức Thắng", "Trưởng phòng", "21.000.000"],
    ["4", "Đỗ Thùy Dương", "Thực tập sinh", "5.500.000"],
    ["5", "Vũ Minh Khuê", "Phó giám đốc", "27.750.000"],
]
T2_HEAD = ["Mặt hàng", "Đơn vị", "Số lượng", "Ghi chú"]
T2_ROWS = [
    ["Gạo tẻ", "kg", "120", "Hàng mới về"],
    ["Nước mắm", "chai", "48", "Phú Quốc"],
    ["Đường kính", "kg", "35", "Thiếu hóa đơn"],
    ["Dầu ăn", "thùng", "6", "Đã kiểm định"],
]
FIXTURE_CELLS = [["Tên hàng", "Số lượng"], ["Bút", "3"], ["Vở", "5"]]

# ---------------------------------------------------------------- texts (round r1, new)

DIACRITICS = [
    "Người già kể rằng ở huyện Quỳnh Lưu có một ngôi miếu cổ, mái ngói phủ rêu xanh, cột gỗ lim đã sẫm màu theo năm tháng.",
    "Những đứa trẻ nghịch ngợm thường rủ nhau trèo lên ụ đất phía sau, nhặt từng chiếc lá khô, rồi khúc khích cười khi nghe tiếng chuông ngân.",
    "Chị Huỳnh Thị Thủy nhẩm tính: muối ớt, mỡ hành, nước dừa, mướp đắng, củ kiệu, bưởi Diễn, quýt đường, ổi Lỗ, xoài cát Hòa Lộc.",
    "Ngữ điệu của tiếng Việt có sáu thanh: ngang, huyền, sắc, hỏi, ngã, nặng; chỉ cần đặt sai một dấu là nghĩa của cả câu đã đổi khác.",
]
DIACRITICS_UPPER = [
    "ĐIỀU KHOẢN THỎA THUẬN SỬ DỤNG DỊCH VỤ",
    "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM",
    "Độc lập - Tự do - Hạnh phúc",
    "Bên A cam kết bảo mật thông tin, không chuyển giao dữ liệu cho bên thứ ba khi chưa được Bên B đồng ý bằng văn bản.",
    "Mọi tranh chấp phát sinh sẽ được giải quyết thông qua thương lượng; nếu không thành, một trong hai bên có quyền khởi kiện tại tòa án có thẩm quyền.",
]
COLUMN_LEFT = [
    "Sáng nay, Ủy ban nhân dân phường Phú Nhuận tổ chức lễ ra quân chiến dịch làm sạch kênh rạch, thu hút gần năm trăm người tham gia.",
    "Lực lượng thanh niên tình nguyện chia thành nhiều tổ, vớt rác, nạo vét bùn và trồng thêm cây xanh dọc hai bờ kênh.",
]
COLUMN_RIGHT = [
    "Theo ban tổ chức, sau ba tuần triển khai đã thu gom được hơn mười tám tấn rác thải các loại, chủ yếu là túi ni lông và chai nhựa.",
    "Người dân trong khu vực bày tỏ phấn khởi, mong muốn hoạt động này được duy trì đều đặn mỗi quý thay vì chỉ làm theo phong trào.",
]
COLUMN_TITLE = "BẢN TIN KHU PHỐ SỐ 12"
FADED = [
    "Biên bản họp tổ dân phố ngày 14 tháng 11: thống nhất mức đóng góp quỹ khuyến học là năm mươi nghìn đồng mỗi hộ.",
    "Tổ trưởng Lương Thị Mỹ Duyên phụ trách thu quỹ, công khai danh sách hằng tháng trên bảng tin và nhóm trò chuyện của tổ.",
]
SKEW = [
    "Giấy mời: Trân trọng kính mời ông bà đến dự buổi tổng kết năm học tại hội trường trường Tiểu học Nguyễn Bỉnh Khiêm.",
    "Thời gian: tám giờ ba mươi phút sáng Chủ nhật. Đề nghị phụ huynh đến đúng giờ và mang theo sổ liên lạc của học sinh.",
]
MERGED_A = [
    [["Tổ", 2, 1], ["Họ và tên", 2, 1], ["Điểm học kỳ", 1, 3]],
    [["Toán", 1, 1], ["Văn", 1, 1], ["Anh", 1, 1]],
    [
        ["Tổ 1", 2, 1],
        ["Ngô Bảo Châu", 1, 1],
        ["9,5", 1, 1],
        ["8,0", 1, 1],
        ["8,5", 1, 1],
    ],
    [["Trịnh Thùy Linh", 1, 1], ["7,5", 1, 1], ["9,0", 1, 1], ["8,0", 1, 1]],
    [
        ["Tổ 2", 2, 1],
        ["Hoàng Đức Mạnh", 1, 1],
        ["6,5", 1, 1],
        ["7,0", 1, 1],
        ["9,5", 1, 1],
    ],
    [["Lý Ngọc Hân", 1, 1], ["8,0", 1, 1], ["8,5", 1, 1], ["7,5", 1, 1]],
    [["Trung bình", 1, 2], ["7,9", 1, 1], ["8,1", 1, 1], ["8,4", 1, 1]],
]
MERGED_B = [
    [["Khoản mục", 1, 1], ["Quý 3", 1, 2], ["Quý 4", 1, 2]],
    [
        ["", 1, 1],
        ["Kế hoạch", 1, 1],
        ["Thực hiện", 1, 1],
        ["Kế hoạch", 1, 1],
        ["Thực hiện", 1, 1],
    ],
    [
        ["Doanh thu", 1, 1],
        ["1.200", 1, 1],
        ["1.315", 1, 1],
        ["1.400", 1, 1],
        ["1.388", 1, 1],
    ],
    [
        ["Chi phí nhân sự", 1, 1],
        ["450", 1, 1],
        ["462", 1, 1],
        ["470", 1, 1],
        ["481", 1, 1],
    ],
    [
        ["Lợi nhuận gộp", 1, 1],
        ["750", 1, 1],
        ["853", 1, 1],
        ["930", 1, 1],
        ["907", 1, 1],
    ],
    [["Ghi chú: đơn vị triệu đồng", 1, 5]],
]
PHONE_TABLE = [
    [["Ngày", 1, 1], ["Nội dung chi", 1, 1], ["Số tiền", 1, 1]],
    [["02/12", 1, 1], ["Mua văn phòng phẩm", 1, 1], ["320.000", 1, 1]],
    [["05/12", 1, 1], ["Sửa máy điều hòa", 1, 1], ["1.150.000", 1, 1]],
    [["09/12", 1, 1], ["Tiếp khách đối tác", 1, 1], ["2.480.000", 1, 1]],
    [["Tổng", 1, 2], ["3.950.000", 1, 1]],
]

# ---------------------------------------------------------------- drawing


def font(name: str, size: int):
    """Load one registered font; a missing font is a corpus error, never a silent fallback."""
    return ImageFont.truetype(str(FONTS[name]), size)


def wrap(draw, text, face, width):
    """Greedy word wrap at a pixel width (2026-12-08 rule)."""
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=face) <= width:
            cur = trial
        else:
            lines.append(cur)
            cur = word
    if cur:
        lines.append(cur)
    return lines


def text_page(
    paragraphs,
    face_name,
    size,
    width=1240,
    margin=70,
    title=None,
    ink="black",
    paper="white",
):
    """Render paragraphs (and an optional title) and return (image, ground truth)."""
    face = font(face_name, size)
    tface = font(face_name, int(size * 1.4))
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    lines = []
    if title:
        lines.append((title, tface))
    for para in paragraphs:
        for line in wrap(probe, para, face, width - 2 * margin):
            lines.append((line, face))
        lines.append(("", face))
    height = margin * 2 + sum(int(f.size * 1.5) for _, f in lines)
    img = Image.new("RGB", (width, height), paper)
    draw = ImageDraw.Draw(img)
    y = margin
    for line, f in lines:
        draw.text((margin, y), line, font=f, fill=ink)
        y += int(f.size * 1.5)
    return img, "\n".join(line for line, _ in lines if line)


def legacy_table_page(header, rows, face_name, size, title=None, width=1240):
    """Render the 2026-12-08 ruled grid table; return (image, ground truth, cells)."""
    face = font(face_name, size)
    tface = font(face_name, int(size * 1.3))
    ncol = len(header)
    margin = 60
    col_w = (width - 2 * margin) // ncol
    row_h = int(size * 2.2)
    top = margin + (int(size * 2.5) if title else 0)
    height = top + row_h * (len(rows) + 1) + margin
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    if title:
        draw.text((margin, margin), title, font=tface, fill="black")
    for r, row in enumerate([header] + rows):
        y = top + r * row_h
        for c, cell in enumerate(row):
            x = margin + c * col_w
            draw.rectangle([x, y, x + col_w, y + row_h], outline="black", width=2)
            draw.text(
                (x + 12, y + (row_h - size) // 2 - 2), cell, font=face, fill="black"
            )
    gt_lines = ([title] if title else []) + [" ".join(r) for r in [header] + rows]
    return img, "\n".join(gt_lines), [header] + rows


def span_positions(table):
    """Place [text, rowspan, colspan] cells on a grid; return ([(r, c, cell)], rows, cols)."""
    taken: set[tuple[int, int]] = set()
    placed, cols = [], 0
    for r, row in enumerate(table):
        c = 0
        for cell in row:
            while (r, c) in taken:
                c += 1
            _, rowspan, colspan = cell
            for dr in range(rowspan):
                for dc in range(colspan):
                    taken.add((r + dr, c + dc))
            placed.append((r, c, cell))
            c += colspan
            cols = max(cols, c)
    rows = max(r for r, _ in taken) + 1
    return placed, rows, cols


def span_table_page(table, face_name, size, title=None, width=1240, col_weights=None):
    """Render a ruled table with merged cells; return (image, ground truth text)."""
    face = font(face_name, size)
    tface = font(face_name, int(size * 1.3))
    placed, nrows, ncols = span_positions(table)
    margin = 60
    weights = col_weights or [1] * ncols
    unit = (width - 2 * margin) / sum(weights)
    xs = [margin + round(unit * sum(weights[:i])) for i in range(ncols + 1)]
    row_h = int(size * 2.2)
    top = margin + (int(size * 2.5) if title else 0)
    height = top + row_h * nrows + margin
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    if title:
        draw.text((margin, margin), title, font=tface, fill="black")
    for r, c, (text, rowspan, colspan) in placed:
        x0, x1 = xs[c], xs[c + colspan]
        y0, y1 = top + r * row_h, top + (r + rowspan) * row_h
        draw.rectangle([x0, y0, x1, y1], outline="black", width=2)
        if text:
            tw = draw.textlength(text, font=face)
            draw.text(
                (x0 + (x1 - x0 - tw) / 2, y0 + (y1 - y0 - size) / 2 - 2),
                text,
                font=face,
                fill="black",
            )
    lines = [title] if title else []
    for r in range(nrows):
        cells = [text for rr, _, (text, _, _) in placed if rr == r and text]
        if cells:
            lines.append(" ".join(cells))
    return img, "\n".join(lines)


def two_column_page(
    title, left, right, face_name, size, width=1240, margin=70, gutter=60
):
    """Render a full-width title over two text columns; ground truth reads left column first."""
    face = font(face_name, size)
    tface = font(face_name, int(size * 1.4))
    probe = ImageDraw.Draw(Image.new("RGB", (10, 10)))
    col_w = (width - 2 * margin - gutter) // 2

    def column(paragraphs):
        out = []
        for para in paragraphs:
            out.extend(wrap(probe, para, face, col_w))
            out.append("")
        return out

    lcol, rcol = column(left), column(right)
    step = int(size * 1.5)
    top = margin + int(tface.size * 2.0)
    height = top + step * max(len(lcol), len(rcol)) + margin
    img = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(img)
    tw = draw.textlength(title, font=tface)
    draw.text(((width - tw) / 2, margin), title, font=tface, fill="black")
    for k, line in enumerate(lcol):
        draw.text((margin, top + k * step), line, font=face, fill="black")
    for k, line in enumerate(rcol):
        draw.text(
            (margin + col_w + gutter, top + k * step), line, font=face, fill="black"
        )
    draw.line([(width // 2, top), (width // 2, height - margin)], fill="black", width=1)
    gt = "\n".join([title] + [line for line in lcol + rcol if line])
    return img, gt


# ---------------------------------------------------------------- degradation


def degrade(img, angle, noise, blur, quality, path, rng):
    """2026-12-08 scan simulation: rotate, Gaussian noise, blur, JPEG."""
    img = img.convert("L").rotate(
        angle, resample=Image.BICUBIC, expand=True, fillcolor=255
    )
    arr = np.asarray(img).astype(np.float32)
    arr += rng.normal(0, noise, arr.shape)
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).filter(
        ImageFilter.GaussianBlur(blur)
    )
    img.convert("RGB").save(path, "JPEG", quality=quality)


def perspective_coefficients(src, dst):
    """Solve the 8 PIL PERSPECTIVE coefficients mapping output points dst to input points src."""
    matrix, vector = [], []
    for (x, y), (u, v) in zip(dst, src):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        vector.extend([u, v])
    return np.linalg.solve(
        np.array(matrix, dtype=np.float64), np.array(vector, dtype=np.float64)
    ).tolist()


def phone_photo(img, rng, path, quality=72, desk=(92, 84, 74)):
    """Phone-photo-like capture: page on a desk, perspective, uneven light, shadow, blur, noise, JPEG."""
    page = img.convert("RGB")
    w, h = page.size
    pad = int(0.08 * max(w, h))
    canvas_w, canvas_h = w + 2 * pad, h + 2 * pad
    scale = min(
        1.0,
        MAX_SIDE / max(canvas_w, canvas_h),
        (MAX_PIXELS / (canvas_w * canvas_h)) ** 0.5,
    )
    canvas = Image.new("RGB", (canvas_w, canvas_h), desk)
    canvas.paste(page, (pad, pad))
    jitter = lambda: float(rng.uniform(-0.035, 0.035)) * max(w, h)  # noqa: E731
    corners = [(pad, pad), (pad + w, pad), (pad + w, pad + h), (pad, pad + h)]
    moved = [(x + jitter(), y + jitter()) for x, y in corners]
    coeffs = perspective_coefficients(corners, moved)
    warped = canvas.transform(
        (canvas_w, canvas_h), Image.PERSPECTIVE, coeffs, Image.BICUBIC, fillcolor=desk
    )
    arr = np.asarray(warped).astype(np.float32)
    yy, xx = np.mgrid[0:canvas_h, 0:canvas_w].astype(np.float32)
    gx, gy = float(rng.uniform(-0.25, 0.25)), float(rng.uniform(-0.25, 0.25))
    light = 1.0 + gx * (xx / canvas_w - 0.5) + gy * (yy / canvas_h - 0.5)
    cx, cy = (
        float(rng.uniform(0.6, 0.9)) * canvas_w,
        float(rng.uniform(0.6, 0.9)) * canvas_h,
    )
    shadow = 1.0 - 0.28 * np.exp(
        -(((xx - cx) / (0.35 * canvas_w)) ** 2 + ((yy - cy) / (0.3 * canvas_h)) ** 2)
    )
    arr = (
        arr
        * (light * shadow)[..., None]
        * np.array([1.0, 0.98, 0.93], dtype=np.float32)
    )
    arr += rng.normal(0, 6.0, arr.shape)
    out = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).filter(
        ImageFilter.GaussianBlur(1.1)
    )
    if scale < 1.0:
        out = out.resize((int(canvas_w * scale), int(canvas_h * scale)), Image.LANCZOS)
    out.save(path, "JPEG", quality=quality)


def faded_copy(img, rng, path):
    """Low-contrast photocopy: grey ink, off-white paper, light speckle, JPEG."""
    arr = np.asarray(img.convert("L")).astype(np.float32)
    arr = 150.0 + (arr / 255.0) * 88.0
    arr += rng.normal(0, 5.0, arr.shape)
    speckle = rng.random(arr.shape) < 0.002
    arr[speckle] = 120.0
    Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).convert("RGB").save(
        path, "JPEG", quality=80
    )


def blank_scan(rng, path, size=(1240, 1754)):
    """A scanned empty sheet: grey noise, a faint fold line and a punched-hole shadow, no text."""
    w, h = size
    arr = np.full((h, w), 244.0, dtype=np.float32)
    arr += rng.normal(0, 7.0, arr.shape)
    arr[h // 2 - 1 : h // 2 + 1, :] -= 18.0
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    arr -= 60.0 * (((xx - 60) ** 2 + (yy - h / 3) ** 2) < 16.0**2)
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8)).filter(
        ImageFilter.GaussianBlur(0.6)
    )
    img.convert("RGB").save(path, "JPEG", quality=70)


# ---------------------------------------------------------------- corpus


def table_rows(cells):
    """Convert legacy string rows into registered [text, rowspan, colspan] rows."""
    return [[[cell, 1, 1] for cell in row] for row in cells]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def font_digests():
    """Record the font files that shape every rendered page."""
    return {name: sha256_file(path) for name, path in sorted(FONTS.items())}


def build(out: Path) -> dict:
    """Render the corpus into an empty directory and return its manifest (also written to cases.json)."""
    out = Path(out)
    if out.exists() and any(out.iterdir()):
        raise FileExistsError(f"corpus directory is not empty: {out}")
    out.mkdir(parents=True, exist_ok=True)
    missing = [str(p) for p in FONTS.values() if not p.is_file()]
    if missing or not FIXTURE.is_file():
        raise FileNotFoundError(f"corpus inputs missing: {missing or [str(FIXTURE)]}")
    legacy_rng = np.random.RandomState(LEGACY_SEED)
    cases = []

    def add(name, image, text, category, part, table=None):
        path = out / name
        if image is not None:
            image.save(path)
        with Image.open(path) as probe:
            width, height = probe.size
        if max(width, height) > MAX_SIDE or width * height > MAX_PIXELS:
            raise ValueError(
                f"page {name} exceeds the product raster bounds: {width}x{height}"
            )
        cases.append(
            {
                "id": path.stem,
                "file": name,
                "part": part,
                "category": category,
                "text": text,
                "table": table,
                "width": width,
                "height": height,
                "sha256": sha256_file(path),
            }
        )

    # Part L: the 2026-12-08 pages, same order and seed.
    img, gt = text_page(P1, "dejavu", 28, title="THÔNG BÁO NỘI BỘ")
    add("01_para_dejavu.png", img, gt, "paragraph", "L")
    img, gt = text_page(P2, "noto_serif", 27)
    add("02_para_noto_serif.png", img, gt, "paragraph", "L")
    img, gt = text_page(P3, "dejavu_serif", 26, title="QUYẾT ĐỊNH")
    add("03_numbered_articles.png", img, gt, "numbered", "L")
    img, gt = text_page(INVOICE, "noto", 25, title="HÓA ĐƠN GIÁ TRỊ GIA TĂNG")
    add("04_invoice.png", img, gt, "invoice", "L")
    img, gt, cells = legacy_table_page(
        T_HEAD, T_ROWS, "dejavu", 26, title="BẢNG LƯƠNG THÁNG 11"
    )
    add("05_table_salary.png", img, gt, "table", "L", table_rows(cells))
    img, gt = text_page(SMALL, "dejavu", 13, width=900, margin=40)
    add("06_small_font.png", img, gt, "small", "L")
    img, gt = text_page(P1[1:] + P2[:1], "noto", 26)
    degrade(img, 1.8, 18, 0.9, 55, out / "07_scan_noisy.jpg", legacy_rng)
    add("07_scan_noisy.jpg", None, gt, "scan", "L")
    img, gt, cells = legacy_table_page(
        T2_HEAD, T2_ROWS, "noto", 26, title="PHIẾU NHẬP KHO"
    )
    degrade(img, -1.2, 14, 0.7, 60, out / "08_scan_table.jpg", legacy_rng)
    add("08_scan_table.jpg", None, gt, "table_scan", "L", table_rows(cells))
    shutil.copy(FIXTURE, out / "09_fixture_table_vie.png")
    add(
        "09_fixture_table_vie.png",
        None,
        "\n".join(" ".join(r) for r in FIXTURE_CELLS),
        "table",
        "L",
        table_rows(FIXTURE_CELLS),
    )

    # Part X: round r1 hard cases, one generator per page so each page is independent.
    def rng(index):
        return np.random.default_rng(SEED + index)

    img, gt = span_table_page(
        MERGED_A, "dejavu", 24, title="BẢNG ĐIỂM LỚP 10A2", col_weights=[1, 3, 1, 1, 1]
    )
    add("10_merged_table.png", img, gt, "table_merged", "X", MERGED_A)
    img, gt = span_table_page(
        MERGED_B,
        "noto",
        24,
        title="BÁO CÁO KẾT QUẢ KINH DOANH",
        col_weights=[3, 2, 2, 2, 2],
    )
    degrade(img, 0.9, 12, 0.6, 62, out / "11_merged_table_scan.jpg", rng(11))
    add("11_merged_table_scan.jpg", None, gt, "table_merged_scan", "X", MERGED_B)
    img, gt = two_column_page(COLUMN_TITLE, COLUMN_LEFT, COLUMN_RIGHT, "noto_serif", 24)
    add("12_two_column.png", img, gt, "multi_column", "X")
    img, gt = two_column_page(
        "GHI CHÉP CUỐI TUẦN", P2[:1], DIACRITICS[:1], "dejavu", 22
    )
    degrade(img, -0.7, 10, 0.5, 65, out / "13_two_column_scan.jpg", rng(13))
    add("13_two_column_scan.jpg", None, gt, "multi_column_scan", "X")
    img, gt = text_page(P3[:2], "dejavu_serif", 28, title="QUYẾT ĐỊNH")
    phone_photo(img, rng(14), out / "14_phone_photo_text.jpg")
    add("14_phone_photo_text.jpg", None, gt, "phone_photo", "X")
    img, gt = span_table_page(
        PHONE_TABLE, "noto", 28, title="SỔ CHI TIÊU THÁNG 12", col_weights=[1, 3, 2]
    )
    phone_photo(img, rng(15), out / "15_phone_photo_table.jpg")
    add("15_phone_photo_table.jpg", None, gt, "phone_photo_table", "X", PHONE_TABLE)
    img, gt = text_page(DIACRITICS, "noto_serif", 26)
    add("16_diacritics_heavy.png", img, gt, "diacritics", "X")
    img, gt = text_page(DIACRITICS_UPPER, "dejavu_bold", 24)
    add("17_diacritics_upper.png", img, gt, "diacritics", "X")
    img, gt = text_page(SMALL[:1] + DIACRITICS[2:3], "noto", 14, width=1000, margin=40)
    degrade(img, 0.4, 9, 0.4, 70, out / "18_diacritics_small_scan.jpg", rng(18))
    add("18_diacritics_small_scan.jpg", None, gt, "diacritics_scan", "X")
    img, gt = text_page(SKEW, "noto", 27)
    degrade(img, 4.5, 10, 0.6, 65, out / "19_skew_strong.jpg", rng(19))
    add("19_skew_strong.jpg", None, gt, "skew", "X")
    img, gt = text_page(FADED, "dejavu", 26)
    faded_copy(img, rng(20), out / "20_faded_copy.jpg")
    add("20_faded_copy.jpg", None, gt, "faded", "X")
    add("21_blank_white.png", Image.new("RGB", (1240, 1754), "white"), "", "blank", "X")
    blank_scan(rng(22), out / "22_blank_scan.jpg")
    add("22_blank_scan.jpg", None, "", "blank", "X")
    phone_photo(
        Image.new("RGB", (1240, 1754), (250, 250, 246)),
        rng(23),
        out / "23_blank_phone.jpg",
    )
    add("23_blank_phone.jpg", None, "", "blank", "X")

    manifest = {
        "round": ROUND,
        "seed": SEED,
        "legacy_seed": LEGACY_SEED,
        "numpy": np.__version__,
        "pillow": Image.__version__,
        "fonts": font_digests(),
        "truth_sha256": truth_digest(cases),
        "cases": cases,
    }
    (out / "cases.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return manifest


def truth_digest(cases) -> str:
    """Digest of ids, categories, ground-truth text and tables only (independent of image bytes)."""
    body = [[c["id"], c["part"], c["category"], c["text"], c["table"]] for c in cases]
    return hashlib.sha256(
        json.dumps(body, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()


def load(corpus_dir: Path) -> dict:
    """Read a built corpus and verify every page's sha256 against its manifest."""
    corpus_dir = Path(corpus_dir)
    manifest = json.loads((corpus_dir / "cases.json").read_text(encoding="utf-8"))
    for case in manifest["cases"]:
        if sha256_file(corpus_dir / case["file"]) != case["sha256"]:
            raise ValueError(f"corpus page changed after build: {case['file']}")
    if truth_digest(manifest["cases"]) != manifest["truth_sha256"]:
        raise ValueError("corpus ground truth changed after build")
    return manifest
