"""The Vietnamese document template library: files, matching, value checks and pages (ADR-232)."""

import io
import json
import re
import zipfile
from datetime import date

import pytest

from src.application.services import document_templates as library_module
from src.application.services import plan_wording
from src.application.services.document_templates import (
    TemplateError,
    all_fields,
    asked,
    check_template,
    choose_template,
    clean_values,
    fields_schema,
    instructions,
    library,
    over_limits,
    supported,
    unused_figures,
    written_numbers,
)
from src.application.services.form_compose import (
    compose,
    date_text,
    date_words,
    layout_text,
)
from src.application.services.office_plan_contract import (
    OfficePlanError,
    validate_plan,
)
from src.infrastructure.form_docx import build_form

TODAY = date(2026, 12, 25)
TEMPLATES = library()


def empty_answer(template):
    """The answer of a planner that was given nothing: every field empty."""
    lists = ("text", "sections", "articles", "chapters", "grid")
    answer = {
        field["key"]: [] if field.get("kind") in lists else ""
        for field in all_fields(template)
    }
    return dict(answer, title="")


def full_answer(template):
    """A value for every field, with the text that makes the facts supported."""
    answer = {"title": "Tệp thử"}
    for field in all_fields(template):
        kind = field.get("kind", "line")
        value = f"giá trị {field['key'].replace('_', ' ')}"
        if kind == "choice":
            value = field["options"][-1]
        elif kind == "date":
            value = "5/2/2027"
        elif kind == "money":
            value = "15.000.000"
        elif kind == "text":
            value = [value, value + " hai"]
        elif kind in ("sections", "articles"):
            value = [
                dict(heading="1. Phần đầu", paragraphs=["1. Một ý", "- Ý nữa"]),
                dict(heading="", paragraphs=["Một đoạn"]),
            ]
        elif kind == "chapters":
            points = "1. Khoản một\na) Điểm một\nb) Điểm hai"
            value = [
                dict(chapter="Chương I", heading="Phạm vi", paragraphs=[points, "Hai"]),
                dict(chapter="", heading="Điều 2. Đối tượng", paragraphs=["Một đoạn"]),
                dict(chapter="Tổ chức", heading="Thi hành", paragraphs=[]),
            ]
        elif kind == "grid":
            value = [{column["key"]: "ô" for column in asked(field)}]
        answer[field["key"]] = value
    return answer


def page_text(layout):
    """All the text of a layout, in reading order."""
    found = []

    def visit(block):
        if block["type"] == "text":
            found.append("".join(run["text"] for run in block["runs"]))
        elif block["type"] == "columns":
            for row in block["rows"]:
                for cell in row:
                    for item in cell:
                        visit(item)
        elif block["type"] == "grid":
            found.extend(cell for row in block["rows"] for cell in row)

    for block in layout["blocks"]:
        visit(block)
    return "\n".join(found)


@pytest.mark.parametrize("identifier", sorted(TEMPLATES))
def test_every_template_draws_a_valid_page_empty_and_full(identifier):
    template = TEMPLATES[identifier]
    for answer in (empty_answer(template), full_answer(template)):
        # The words that let the home addresses of the business form and the use of a plot stand.
        words = " thường trú, nơi ở, mục đích"
        source = json.dumps(answer, ensure_ascii=False) + words
        values, _, dropped = clean_values(template, answer, source, TODAY)
        assert dropped == []
        layout = compose(template, values, 2026)
        validate_plan("form", layout)
        text = page_text(layout)
        assert "{" not in text and "**" not in text
        if template["frame"] in ("hanh_chinh", "qppl", "don"):
            assert "CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM" in text
        if template["frame"] == "dang":
            assert "ĐẢNG CỘNG SẢN VIỆT NAM" in text
            assert "CỘNG HÒA XÃ HỘI" not in text


@pytest.mark.parametrize("identifier", sorted(TEMPLATES))
def test_every_template_is_found_by_its_own_names(identifier):
    template = TEMPLATES[identifier]
    extra = " theo mẫu" if template.get("formal_only") else ""
    for alias in template["aliases"]:
        name = " ".join(alias.replace("~", " ").split())
        found = choose_template(f"Tạo file Word {name}{extra}")
        assert found is not None and found["id"] == identifier, alias


@pytest.mark.parametrize("identifier", sorted(TEMPLATES))
def test_schema_and_instructions_name_every_field(identifier):
    template = TEMPLATES[identifier]
    schema = fields_schema(template)
    keys = [field["key"] for field in all_fields(template)]
    assert schema["required"] == ["title", *keys]
    task = instructions(template)
    assert all(f'"{key}"' in task for key in keys)
    json.dumps(schema)


SAMPLE = dict(
    id="mau-thu",
    name="Mẫu thử",
    group="thử",
    editions=["ca_nhan"],
    aliases=["mẫu thử"],
    frame="don",
    status="thong_dung",
    basis=[],
    fields=[
        dict(key="ho_ten", label="Họ tên", required=True),
        dict(key="so_giay_to", label="Số định danh", required=True),
        dict(key="ngay_nghi", label="Ngày nghỉ", kind="date"),
        dict(key="ly_do", label="Lý do", kind="text", write=True),
    ],
    body=["title: ĐƠN THỬ", "p: Tôi là **{ho_ten}**, số {so_giay_to}", "many: ly_do"],
    sign=[dict(title="NGƯỜI LÀM ĐƠN", name="ho_ten")],
)


def sample_answer(**changes):
    return dict(empty_answer(SAMPLE), **changes)


def test_facts_the_user_never_gave_are_dropped_and_reported():
    answer = sample_answer(ho_ten="Trần Văn Bình", so_giay_to="001099012345")
    values, missing, dropped = clean_values(
        SAMPLE, answer, "Viết đơn cho tôi, tôi tên Trần Văn Bình", TODAY
    )
    assert values["ho_ten"] == "Trần Văn Bình"
    assert values["so_giay_to"] == ""
    assert missing == dropped == ["Số định danh"]
    assert "001099012345" not in page_text(compose(SAMPLE, values, 2026))


@pytest.mark.parametrize(
    "typed", ["001 099 012 345", "001099012345", "001.099.012.345"]
)
def test_a_number_the_user_typed_is_kept_in_any_grouping(typed):
    values, _, dropped = clean_values(
        SAMPLE, sample_answer(so_giay_to="001099012345"), f"CCCD {typed}", TODAY
    )
    assert values["so_giay_to"] == "001099012345" and dropped == []


@pytest.mark.parametrize(
    "value, words, kept",
    [
        ("5/1/2027", "nghỉ ngày 5/1/2027", "5/1/2027"),
        ("05/01/2027", "nghỉ ngày 5/1", "5/1/2027"),
        ("26/12/2026", "mai tôi xin nghỉ", "26/12/2026"),
        ("26/12/2026", "tôi xin nghỉ", ""),
        ("5/1/2031", "nghỉ ngày 5/1", ""),
        ("31/2/2027", "nghỉ ngày 31/2/2027", ""),
        ("đầu tháng", "nghỉ đầu tháng", ""),
    ],
)
def test_dates_need_words_of_the_user(value, words, kept):
    values, _, _ = clean_values(SAMPLE, sample_answer(ngay_nghi=value), words, TODAY)
    assert values["ngay_nghi"] == kept


@pytest.mark.parametrize(
    "value", ["....", "………", "[họ tên]", "null", "không có", " - "]
)
def test_placeholders_count_as_not_given(value):
    values, missing, _ = clean_values(
        SAMPLE, sample_answer(ho_ten=value), "không có gì [họ tên] null", TODAY
    )
    assert values["ho_ten"] == "" and "Họ tên" in missing


def test_markup_in_a_value_stays_text():
    values, _, _ = clean_values(
        SAMPLE, sample_answer(ho_ten="A **B** {ly_do}"), "A **B** {ly_do}", TODAY
    )
    assert "A **B** {ly_do}" in page_text(compose(SAMPLE, values, 2026))


@pytest.mark.parametrize(
    "answer",
    [
        [],
        dict(empty_answer(SAMPLE), la_lam="x"),
        dict(empty_answer(SAMPLE), ho_ten=3),
        dict(empty_answer(SAMPLE), ly_do="một đoạn"),
        dict(empty_answer(SAMPLE), ho_ten="x" * 7000),
    ],
)
def test_a_malformed_answer_is_refused(answer):
    with pytest.raises(TemplateError):
        clean_values(SAMPLE, answer, "x" * 7000, TODAY)


@pytest.mark.parametrize(
    "change",
    [
        dict(frame="khac"),
        dict(status="moi"),
        dict(status="bat_buoc"),
        dict(aliases=[]),
        dict(body=["p: {khong_co}"]),
        dict(body=["lạ: chữ"]),
        dict(body=["many: ho_ten"]),
        dict(extra=1),
        dict(basis=[dict(text="x", url="http://a.vn", checked="2026-12-25")]),
        dict(sign=[dict(title="A", name="khong_co")]),
    ],
)
def test_a_broken_template_is_refused(change):
    with pytest.raises(TemplateError):
        check_template(dict(SAMPLE, **change), "thử")


@pytest.mark.parametrize(
    "value, expected",
    [
        ("5/2/2027", "ngày 05 tháng 02 năm 2027"),
        ("15/11/2027", "ngày 15 tháng 11 năm 2027"),
        ("", "ngày …… tháng …… năm 2026"),
    ],
)
def test_dates_are_written_as_official_documents_write_them(value, expected):
    assert date_text(value, 2026) == expected


def test_a_layout_with_an_unknown_part_is_refused():
    layout = compose(
        SAMPLE, clean_values(SAMPLE, empty_answer(SAMPLE), "", TODAY)[0], 2026
    )
    with pytest.raises(OfficePlanError):
        validate_plan("form", dict(layout, extra=1))
    layout["blocks"][0]["runs"][0]["url"] = "x"
    with pytest.raises(OfficePlanError):
        validate_plan("form", layout)


def test_the_word_file_uses_the_official_font_and_page():
    from src.infrastructure.office_create_worker import create

    values, _, _ = clean_values(SAMPLE, empty_answer(SAMPLE), "", TODAY)
    layout = validate_plan("form", compose(SAMPLE, values, 2026))
    data, checks = create("form", layout, {})
    assert checks["tables"] == 1
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        document = package.read("word/document.xml").decode()
        styles = package.read("word/styles.xml").decode()
    assert 'w:w="11906"' in document and 'w:left="1701"' in document
    assert 'w:ascii="Times New Roman"' in styles


def test_the_module_reads_only_its_own_folder(tmp_path):
    (tmp_path / "a.json").write_text(
        json.dumps(dict(templates=[SAMPLE])), encoding="utf-8"
    )
    assert list(library_module.library(tmp_path)) == ["mau-thu"]
    (tmp_path / "b.json").write_text(
        json.dumps(dict(templates=[SAMPLE])), encoding="utf-8"
    )
    library_module.library.cache_clear()
    with pytest.raises(TemplateError):
        library_module.library(tmp_path)
    library_module.library.cache_clear()


@pytest.mark.parametrize(
    "request_text",
    [
        "Tạo file Word tổng hợp các quyết định bổ nhiệm năm 2026",
        "Tạo file Word hướng dẫn viết đơn xin việc",
        "Tạo word so sánh hợp đồng lao động và hợp đồng dịch vụ",
        "Tạo danh sách hợp đồng đã ký trong năm",
        "tao file word danh sach bien ban hop",
        "Tạo báo cáo doanh thu quý 4 dạng Word",
        "Tạo kế hoạch học tiếng Anh 3 tháng file Word",
        "Tạo file Word đơn giản có 3 đoạn",
        "Tạo file Word bảng đơn giá vật liệu",
    ],
)
def test_an_everyday_file_never_becomes_an_official_form(request_text):
    assert choose_template(request_text) is None


@pytest.mark.parametrize(
    "request_text, identifier",
    [
        ("Tạo file Word đơn xin nghỉ phép 3 ngày", "don-nghi-phep"),
        ("đơn xin nghỉ phép từ 5/1 đến 7/1", "don-nghi-phep"),
        ("hợp đồng thuê nhà 12 tháng, làm giúp tôi", "hop-dong-thue-nha"),
        ("Hợp đồng số 5 đã xong, soạn biên bản thanh lý", "thanh-ly-hop-dong"),
        ("tao file word don xin viec ke toan", "don-xin-viec"),
        ("Soạn công văn gửi Sở Nội vụ về quyết định tăng lương", "cong-van"),
        ("soạn nghị quyết họp thường kỳ của chi bộ tháng 12", "nghi-quyet-dang"),
        ("Soạn dự thảo nghị định về quản lý dữ liệu", "nghi-dinh"),
        ("Tạo đơn xin cấp lại thẻ thư viện", "don-de-nghi"),
        ("Soạn báo cáo gửi UBND phường về vệ sinh môi trường", "bao-cao"),
        ("Viết đơn khiếu nại quyết định thu hồi đất", "don-khieu-nai"),
        ("Tạo word đơn đăng ký tạm trú", "ct01"),
        ("Tạo quyết định ban hành quy chế làm việc", "quyet-dinh-ban-hanh"),
        ("soạn hợp đồng mua bán nhà tại Gò Vấp giá 3 tỷ", "hop-dong-mua-ban-nha"),
        ("viết giấy bán xe máy Honda Vision", "hop-dong-mua-ban-xe"),
        ("soan hop dong mua ban xe o to cu", "hop-dong-mua-ban-xe"),
        ("làm hợp đồng mua bán đất 120m2", "hop-dong-chuyen-nhuong-dat"),
        ("hợp đồng mua bán hàng hóa 200 bao gạo", "hop-dong-mua-ban"),
        ("hợp đồng mua bán nhà hàng Biển Xanh", "hop-dong-mua-ban"),
        ("hợp đồng đặt cọc mua bán nhà đất", "hop-dong-dat-coc"),
        ("lập hợp đồng góp vốn mở quán cà phê 3 người", "hop-dong-gop-von"),
        ("soạn hợp đồng thuê xe", "hop-dong-chung"),
        ("lam cv ung tuyen lap trinh vien", "cv-xin-viec"),
        ("viết sơ yếu lý lịch", "so-yeu-ly-lich"),
        ("làm hồ sơ năng lực công ty xây dựng", "ho-so-nang-luc"),
        ("soạn JD nhân viên kho", "mo-ta-cong-viec"),
        ("soạn nội quy công ty may", "noi-quy-lao-dong"),
        ("viết nội quy phòng trọ", "noi-quy-chung"),
        ("soạn quyết định ban hành nội quy lao động", "quyet-dinh-ban-hanh"),
    ],
)
def test_the_named_document_picks_its_own_template(request_text, identifier):
    assert choose_template(request_text)["id"] == identifier


@pytest.mark.parametrize(
    "request_text",
    [
        "viết CV tiếng Anh vị trí marketing",
        # "cv" also stands for "công văn".
        "soạn cv gửi sở giáo dục",
        "viết bài văn tả lớp học của em",
    ],
)
def test_a_cv_form_is_only_for_a_vietnamese_cv(request_text):
    assert choose_template(request_text) is None


def test_a_house_is_sold_under_the_law_on_housing():
    """Điều 163 and 164 of the Law on Housing 2023, read on 2026-12-29."""
    template = TEMPLATES["hop-dong-mua-ban-nha"]
    layout = compose(
        template, clean_values(template, empty_answer(template), "", TODAY)[0], 2026
    )
    text = page_text(layout)
    for part in (
        "Địa chỉ nhà",
        "Diện tích",
        "Thửa đất gắn với nhà",
        "Giá mua bán",
        "Phương thức, thời hạn thanh toán",
        "Thời gian giao nhà",
        "công chứng hoặc chứng thực",
    ):
        assert part in text
    assert "Phần sở hữu chung" not in text


def filled(identifier, source, **given):
    """Clean one planner answer that fills only the given fields."""
    template = TEMPLATES[identifier]
    answer = dict(empty_answer(template), **given)
    return template, *clean_values(template, answer, source, TODAY)


def test_money_is_written_in_words_by_the_host_and_never_invented():
    words = "cho vay 50 triệu, lãi 2%/tháng"
    template, values, _, dropped = filled(
        "giay-vay-tien", words, so_tien="50000000", lai_suat="2%/tháng"
    )
    text = page_text(compose(template, values, 2026))
    assert "50.000.000 đồng (bằng chữ: Năm mươi triệu đồng)" in text
    assert dropped == []
    _, values, _, dropped = filled("giay-vay-tien", words, so_tien="70000000")
    assert values["so_tien"] == "" and dropped == ["Số tiền vay"]


@pytest.mark.parametrize(
    "identifier, field, value, warned",
    [
        ("giay-vay-tien", "lai_suat", "2%/tháng", True),
        ("giay-vay-tien", "lai_suat", "1%/tháng", False),
        ("giay-vay-tien", "lai_suat", "20%/năm", False),
        ("giay-vay-tien", "lai_suat", "không tính lãi", False),
        ("hop-dong-mua-ban", "phat", "10%", True),
        ("hop-dong-mua-ban", "phat", "8%", False),
    ],
)
def test_values_above_a_legal_ceiling_are_reported(identifier, field, value, warned):
    found = over_limits(TEMPLATES[identifier], {field: value})
    assert bool(found) is warned


def test_invented_table_cells_are_emptied():
    row = dict(ten="Máy tính", dv="chiếc", sl="10", gia="", tien="99999")
    _, values, _, dropped = filled(
        "hop-dong-mua-ban", "mua bán 10 chiếc máy tính", hang_hoa=[row]
    )
    assert values["hang_hoa"] == [["Máy tính", "chiếc", "10", "", ""]]
    assert dropped == ["Hàng hóa"]


def test_an_attached_regulation_starts_its_own_numbered_pages():
    from docx import Document

    template = TEMPLATES["quyet-dinh-ban-hanh"]
    answer = full_answer(template)
    source = json.dumps(answer, ensure_ascii=False)
    values, _, _ = clean_values(template, answer, source, TODAY)
    content, _, _ = build_form(validate_plan("form", compose(template, values, 2026)))
    sections = Document(io.BytesIO(content)).sections
    assert len(sections) == 2
    assert "pgNumType" in sections[1]._sectPr.xml


def test_basis_dates_and_links_are_recorded_for_every_official_template():
    for template in TEMPLATES.values():
        assert template["status"] == "thong_dung" or template["basis"]
        for item in template["basis"]:
            assert item["url"].startswith("https://")
        if template["status"] == "bat_buoc":
            assert "nộp" in template["note"]


def test_a_deposit_said_in_months_stays_as_said():
    words = "thuê nhà 5,5 triệu một tháng, cọc 2 tháng"
    _, values, _, dropped = filled(
        "hop-dong-thue-nha", words, gia="5,5 triệu", coc="2 tháng"
    )
    assert values["gia"].startswith("5.500.000 đồng")
    assert values["coc"] == "2 tháng" and dropped == []


def test_a_deputy_signs_for_the_head_of_an_office():
    source = "Phó Giám đốc Nguyễn Văn A ký"
    _, values, _, _ = filled("cong-van", source, chuc_vu_ky="Phó Giám đốc")
    assert (values["quyen_han"], values["chuc_vu_cap_tren"]) == ("KT.", "Giám đốc")
    _, values, _, _ = filled("cong-van", "Giám đốc ký", chuc_vu_ky="Giám đốc")
    assert values["quyen_han"] == ""


def test_the_addressee_of_a_letter_is_not_listed_twice():
    source = "gửi Sở Tài chính, ban hành ngày 5/2/2027"
    template, values, _, _ = filled(
        "cong-van", source, kinh_gui=["Sở Tài chính"], noi_nhan=["Sở Tài chính"]
    )
    assert "- Sở Tài chính" not in page_text(compose(template, values, 2026))


def test_numbers_the_planner_wrote_itself_are_reported():
    source = "vay 50 triệu, trả ngày 30/6/2027"
    clause = dict(
        heading="Chậm trả",
        paragraphs=["Vay 50.000.000 đồng.", "Chậm quá 05 ngày thì tính lãi."],
    )
    template, values, _, _ = filled("giay-vay-tien", source, dieu_khoan=[clause])
    assert written_numbers(template, values, source) == ["05 ngày"]


def test_the_head_of_an_office_never_signs_for_himself():
    _, values, _, _ = filled(
        "quyet-dinh-bo-nhiem",
        "Giám đốc Nguyễn Văn A ký",
        quyen_han="KT.",
        chuc_vu_cap_tren="Giám đốc",
        chuc_vu_ky="Giám đốc",
    )
    assert (values["quyen_han"], values["chuc_vu_cap_tren"]) == ("", "")


@pytest.mark.parametrize(
    "body, said, kept",
    [
        ("Công ty Cổ phần Ánh Dương", "Giám đốc ký", False),
        ("Sở Tài chính", "Giám đốc ký", False),
        ("Công ty Cổ phần Ánh Dương", "ký thay mặt Ban Giám đốc", True),
        ("Ủy ban nhân dân xã Bình Minh", "Chủ tịch ký", True),
        ("Hội đồng quản trị Công ty Ánh Dương", "Chủ tịch ký", True),
    ],
)
def test_only_a_collective_body_is_signed_for(body, said, kept):
    _, values, _, _ = filled(
        "cong-van",
        f"{body}, {said}",
        co_quan=body,
        quyen_han="TM.",
        chuc_vu_ky="Giám đốc",
    )
    assert values["quyen_han"] == ("TM." if kept else "")


def test_the_blank_parts_of_the_head_are_named():
    from src.application.services.document_templates import blank_head

    template, values, _, _ = filled("cong-van", "tại Hà Nội", dia_danh="Hà Nội")
    names = blank_head(template, values)
    assert "ngày, tháng ghi trên văn bản" in names and "địa danh" not in names


def test_invented_dates_of_legal_grounds_are_dotted_out():
    source = "căn cứ Nghị định 30/2020/NĐ-CP ngày 05/3/2020"
    given = [
        "Căn cứ Nghị định số 30/2020/NĐ-CP ngày 05 tháng 3 năm 2020",
        "Căn cứ Luật Giao dịch điện tử ngày 25 tháng 12 năm 2026",
        "Căn cứ Nghị định số 99/2024/NĐ-CP",
    ]
    _, values, _, _ = filled("quyet-dinh", source, can_cu=given)
    assert values["can_cu"] == [
        given[0],
        "Căn cứ Luật Giao dịch điện tử ngày …… tháng …… năm ……",
        "Căn cứ Nghị định số ……",
    ]


def test_the_host_alone_writes_the_as_article_receiver():
    template, values, _, _ = filled(
        "bien-ban", "họp", noi_nhan=["Như Điều 3", "Phòng Kế toán", "Lưu: VT"]
    )
    text = page_text(compose(template, values, 2026))
    assert "Như Điều" not in text and "- Phòng Kế toán;" in text


def test_a_party_cell_signs_as_a_collective_and_keeps_its_own_archive():
    source = "Chi bộ Phòng Hành chính, Bí thư Trần Văn B"
    template, values, _, _ = filled(
        "nghi-quyet-dang",
        source,
        co_quan="Chi bộ Phòng Hành chính",
        chuc_vu_ky="Bí thư",
        nguoi_ky="Trần Văn B",
        noi_nhan=["Lưu: VT"],
    )
    text = page_text(compose(template, values, 2026))
    assert "T/M CHI BỘ" in text and "Lưu Chi bộ" in text and "Lưu: VT" not in text


def test_an_hour_written_out_is_the_hour_the_user_gave():
    source = "họp lúc 8h ngày 24/12/2026, chủ trì chị Hà"
    template, values, _, dropped = filled(
        "bien-ban", source, bat_dau="8 giờ ngày 24 tháng 12 năm 2026", chu_toa="Chị Hà"
    )
    assert values["bat_dau"] and dropped == []
    names = page_text(compose(template, values, 2026)).split("(Chữ ký, dấu nếu có)")[1]
    assert "Hà" in names and "Chị" not in names


def test_the_signature_never_stands_alone_on_a_page():
    template, values, _, _ = filled("cong-van", "gửi Sở", noi_dung=["Kính đề nghị."])
    blocks = compose(template, values, 2026)["blocks"]
    index = max(i for i, item in enumerate(blocks) if item["type"] == "columns")
    assert blocks[index - 1]["keep_next"] and blocks[index - 2]["keep_next"]


def test_usual_abbreviations_name_the_same_body():
    assert supported(
        "Chủ tịch Ủy ban nhân dân phường Bạch Mai", "gửi Chủ tịch UBND P. Bạch Mai"
    )
    assert not supported("Hội đồng nhân dân tỉnh Nghệ An", "gửi UBND phường Bạch Mai")
    _, values, _, dropped = filled(
        "don-khieu-nai",
        "gửi UBND phường X",
        kinh_gui=["Kính gửi: Ủy ban nhân dân phường X"],
    )
    assert values["kinh_gui"] == ["Ủy ban nhân dân phường X"] and dropped == []


def test_half_dotted_references_become_plain_blanks():
    given = ["Căn cứ Luật Doanh nghiệp số .../2020/QH14 ngày .../.../2020 của Quốc hội"]
    _, values, _, _ = filled("quyet-dinh", "tạo quyết định", can_cu=given)
    assert values["can_cu"] == [
        "Căn cứ Luật Doanh nghiệp số …… ngày …… tháng …… năm …… của Quốc hội"
    ]


def test_an_article_with_a_line_break_becomes_two_paragraphs():
    template, values, _, _ = filled(
        "quyet-dinh-ban-hanh",
        "quy chế",
        dieu_khoan=["Hiệu lực\nCó hiệu lực từ ngày ký."],
    )
    lines = page_text(compose(template, values, 2026)).split("\n")
    assert "Điều 2. Hiệu lực" in lines and any(
        x.startswith("Có hiệu lực") for x in lines
    )


@pytest.mark.parametrize(
    "request_text, page, missed",
    [
        ("cọc 2 tháng, thuê 12 tháng", "Thời hạn: 12 tháng. Điều 2.", ["2 tháng"]),
        ("lúc 8h ngày 24/12/2026", "8 giờ ngày 24 tháng 12 năm 2026", []),
        ("5,5 triệu, kết nạp 2 đảng viên", "5.500.000 đồng; 02 đảng viên", []),
        ("tháng 1 tập trung khách cũ, căn 45m2 số 9", "tháng 01; 45m2, số 9", []),
        ("mua 20 bộ bàn ghế", "Bàn ghế\nbộ\n20\n1.200.000", []),
        ("số nhà 14, vay 50 triệu", "số nhà 14, hạn 1/1/2027", ["50 triệu"]),
        ("vốn 9 triệu, 5 lao động", "9.000.000\n5.3. Tổng số lao động: 5", []),
        ("thuê 5 xe, 7 lao động", "5.3. Tổng số lao động: 5", ["5 xe", "7 lao"]),
    ],
)
def test_a_detail_left_out_of_the_page_is_reported(request_text, page, missed):
    assert unused_figures(request_text, page) == missed


def test_a_table_keeps_the_line_that_names_it():
    template, values, _, _ = filled("ho-kinh-doanh", "đăng ký hộ kinh doanh")
    blocks = compose(template, values, 2026)["blocks"]
    tables = [index for index, item in enumerate(blocks) if item["type"] == "grid"]
    assert tables and all(blocks[index - 1]["keep_next"] for index in tables)


def test_the_published_catalogue_matches_the_template_files():
    from pathlib import Path

    from scripts.document_template_catalog import catalog

    page = Path(__file__).resolve().parents[1] / "docs/DOCUMENT_TEMPLATES.md"
    assert page.read_text(encoding="utf-8") == catalog()


@pytest.mark.parametrize("row", [dict(sl="", gia=""), dict(sl="20", gia="1.200.000")])
def test_the_host_multiplies_and_adds_a_price_table(row):
    source = "mua 20 bộ bàn ghế giá 1,2 triệu một bộ"
    goods = dict(ten="Bàn ghế", dv="bộ", tien="999", **row)
    _, values, _, dropped = filled(
        "hop-dong-mua-ban", source, hang_hoa=[goods], tong="1,2 triệu"
    )
    assert values["hang_hoa"] == [["Bàn ghế", "bộ", "20", "1.200.000", "24.000.000"]]
    assert values["tong"].startswith("24.000.000 đồng") and dropped == []


def test_a_district_named_mai_is_not_tomorrow():
    given = dict(ngay_van_ban="25/12/2026")
    _, values, _, _ = filled("ke-hoach", "kế hoạch của UBND phường Hoàng Mai", **given)
    assert values["ngay_van_ban"] == ""
    _, values, _, _ = filled("ke-hoach", "kế hoạch ban hành ngày mai", **given)
    assert values["ngay_van_ban"]


def test_prose_never_repeats_the_fixed_lines_or_shows_stand_ins():
    prose = [
        "Kính gửi Ngân hàng,",
        "Tôi sinh ngày [ngày sinh].",
        "Tôi cam đoan thông tin trên là đúng.",
    ]
    _, values, _, _ = filled("don-xin-xac-nhan", "xác nhận", noi_dung=prose)
    assert values["noi_dung"] == ["Tôi sinh ngày ……………."]


def test_a_company_form_may_be_addressed_to_its_board():
    given = ["Kính gửi: Ban Giám đốc Công ty Minh Phát"]
    source = "nhân viên kho công ty Minh Phát"
    _, values, _, _ = filled("don-thoi-viec", source, kinh_gui=given)
    assert values["kinh_gui"] == ["Ban Giám đốc Công ty Minh Phát"]


@pytest.mark.parametrize(
    "request_text, identifier",
    [
        ("thông báo lịch nghỉ Tết của Trường THCS Lê Lợi", "thong-bao"),
        ("tạo báo cáo quý 4, Giám đốc Nguyễn Văn A ký", "bao-cao"),
        ("viết thông báo tìm chó lạc", None),
    ],
)
def test_an_organization_makes_an_everyday_name_official(request_text, identifier):
    found = choose_template(request_text)
    assert (found and found["id"]) == identifier


# --- type, size and style of every part, read back from the Word file -----------------------------
# text pattern: (sizes, bold, italic, underline). Decree 30/2020 Appendix I, Decree 187/2025 for
# normative documents, Guidance 05-HD/VPTW for party documents.
STATE_STYLE = [
    (r"CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM$", ({12, 13}, True, False, False)),
    (r"Độc lập - Tự do - Hạnh phúc$", ({13, 14}, True, False, False)),
    (r"(Luật số|Pháp lệnh\s+số|Số): ", ({13}, False, False, False)),
    (r"V/v ", ({12, 13}, False, False, False)),
    (r"[^:]{0,40}, ngày 0?5 tháng 0?2 năm 2027$", ({13, 14}, False, True, False)),
    (r"Nơi nhận:$", ({12}, True, True, False)),
    (r"Điều \d+\.", ({13, 14}, True, False, False)),
    (r"Chương [IVX]+$", ({13, 14}, True, False, False)),
    (r"(Căn cứ|\(Kèm theo)", ({13, 14}, False, True, False)),
    (r"Kính gửi:", ({13, 14}, False, False, False)),
]
PARTY_STYLE = [
    (r"ĐẢNG CỘNG SẢN VIỆT NAM$", ({15}, True, False, False)),
    (r"\*$", ({14}, False, False, False)),
    (r"Số \S+-\S+", ({14}, False, False, False)),
    (r"về việc ", ({12}, False, True, False)),
    (r"[^:]{0,40}, ngày 0?5 tháng 0?2 năm 2027$", ({14}, False, True, False)),
    (r"-----$", ({14, 15}, False, False, False)),
    (r"Nơi nhận:$", ({14}, False, False, True)),
    (r"(Kính gửi|Kính trình):", ({14}, False, True, False)),
    (r"Điều \d+\.", ({14, 15}, True, False, False)),
    (r"(T/M|K/T|T/L) ", ({14}, True, False, False)),
]
OFFICIAL = [key for key, t in TEMPLATES.items() if t["frame"] not in ("don", "tron")]


def written_paragraphs(document):
    """Every paragraph with text, and whether it stands in the last (signature) table."""
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    tables = document.element.body.findall(qn("w:tbl"))
    for node in document.element.body.iter(qn("w:p")):
        paragraph = Paragraph(node, document)
        if paragraph.text.strip():
            yield (
                paragraph,
                [index for index, t in enumerate(tables) if node in t.iter()],
            )


@pytest.mark.parametrize("identifier", OFFICIAL)
def test_every_part_has_the_type_size_and_style_the_rules_set(identifier):
    import re

    from docx import Document
    from docx.oxml.ns import qn

    template = TEMPLATES[identifier]
    answer = full_answer(template)
    source = json.dumps(answer, ensure_ascii=False)
    values, _, _ = clean_values(template, answer, source, TODAY)
    content, _, _ = build_form(validate_plan("form", compose(template, values, 2026)))
    document = Document(io.BytesIO(content))

    fonts = document.styles["Normal"].element.rPr.rFonts
    for script in ("ascii", "hAnsi", "cs", "eastAsia"):
        assert fonts.get(qn("w:" + script)) == "Times New Roman"
    # No run may bring its own typeface or colour: everything is black Times New Roman.
    assert document.element.body.find(".//" + qn("w:rFonts")) is None
    assert document.element.body.find(".//" + qn("w:color")) is None

    party = template["frame"] == "dang"
    seen = set()
    for paragraph, _ in written_paragraphs(document):
        run = next(item for item in paragraph.runs if item.text.strip())
        style = (bool(run.bold), bool(run.italic), bool(run.underline))
        for pattern, (sizes, *wanted) in PARTY_STYLE if party else STATE_STYLE:
            if re.match(pattern, paragraph.text):
                seen.add(pattern)
                assert run.font.size.pt in sizes, paragraph.text
                assert style == tuple(wanted), paragraph.text
                break
    assert len(seen) >= 3

    title = parse_title(template)
    if title:
        found = next(p for p, _ in written_paragraphs(document) if p.text == title)
        assert found.runs[0].font.size.pt in ({15, 16} if party else {13, 14})
        assert found.runs[0].bold


def parse_title(template):
    """The fixed document kind of a template, or None when a field fills it."""
    lines = [raw for raw in template["body"] if raw.startswith("title: ")]
    text = lines[0].removeprefix("title: ") if lines else ""
    return text if text and "{" not in text else None


@pytest.mark.parametrize(
    "identifier, size", [("nghi-dinh", 13), ("quyet-dinh", 14), ("nghi-quyet-dang", 14)]
)
def test_the_post_of_the_signer_has_its_own_size(identifier, size):
    template, values, _, _ = filled(identifier, "Chủ tịch ký", chuc_vu_ky="Chủ tịch")
    blocks = compose(template, values, 2026)["blocks"]
    cells = [c for b in blocks if b["type"] == "columns" for r in b["rows"] for c in r]
    lines = [item for c in cells for item in c]
    (post,) = [i for i in lines if i["runs"][0]["text"] == "CHỦ TỊCH"]
    assert post["size"] == size


def test_party_text_has_a_fixed_line_height_and_state_text_does_not():
    from docx import Document
    from docx.shared import Pt

    for identifier, fixed in (("nghi-quyet-dang", True), ("quyet-dinh", False)):
        template, values, _, _ = (
            filled(identifier, "", mo_dau=["Đoạn văn."])
            if (fixed)
            else filled(identifier, "", can_cu=["Căn cứ Điều lệ"])
        )
        layout = validate_plan("form", compose(template, values, 2026))
        document = Document(io.BytesIO(build_form(layout)[0]))
        text = "Đoạn văn." if fixed else "Căn cứ Điều lệ"
        found = next(p for p in document.paragraphs if p.text.startswith(text[:9]))
        spacing = found.paragraph_format.line_spacing
        assert (spacing == Pt(18)) if fixed else (1 <= spacing <= 1.5)


def test_side_by_side_blocks_say_they_have_no_borders():
    from docx import Document
    from docx.oxml.ns import qn

    template, values, _, _ = filled("cong-van", "")
    layout = validate_plan("form", compose(template, values, 2026))
    document = Document(io.BytesIO(build_form(layout)[0]))
    assert document.tables
    for table in document.tables:
        borders = table._tbl.tblPr.find(qn("w:tblBorders"))
        assert {side.get(qn("w:val")) for side in borders} == {"nil"}


# Wording read from the issued forms themselves on 25/12/2026, in the order they print it.
ISSUED_FORMS = {
    # Decree 155/2026, forms 01 and 02.
    "don-khieu-nai": [
        "1. Thông tin người khiếu nại:",
        "2. Thông tin người được ủy quyền khiếu nại (nếu có):",
        "3. Thông tin cơ quan, tổ chức, cá nhân bị khiếu nại:",
        "4. Khiếu nại về việc:",
        "5. Nội dung khiếu nại:",
        "(Tài liệu, chứng cứ kèm theo - nếu có).",
        "NGƯỜI KHIẾU NẠI",
    ],
    "uy-quyen-khieu-nai": [
        "GIẤY ỦY QUYỀN KHIẾU NẠI",
        "Họ và tên người khiếu nại:",
        "Họ và tên người được ủy quyền khiếu nại:",
        "có trách nhiệm thực hiện đúng nội dung ủy quyền).",
        "NGƯỜI ĐƯỢC ỦY QUYỀN",
        "NGƯỜI ỦY QUYỀN",
        "LỜI CHỨNG CÔNG CHỨNG/CHỨNG THỰC",
    ],
    # Circular 69/2026/TT-BCA, form TK05.
    "don-mat-ho-chieu": [
        "1. Họ: ",
        "2. Giới tính:",
        "3. Sinh ngày:",
        "7. Thông tin về hộ chiếu bị mất:",
        "8. Hộ chiếu trên đã bị mất vào hồi:",
        "9. Hoàn cảnh và lý do cụ thể bị mất hộ chiếu:",
        "Tôi xin cam đoan những thông tin trên là đúng sự thật.",
        "Làm tại: ",
        "Người trình báo",
    ],
    # Circular 116/2026/TT-BCA, form CT01.
    "ct01": [
        "7. Họ, chữ đệm và tên chủ hộ:",
        "11. Những thành viên trong hộ gia đình cùng thay đổi:",
        "TT",
        "Mối quan hệ với chủ hộ",
        "Ý KIẾN CỦA CHỦ HỘ",
        "Ý KIẾN CỦA CHỦ SỞ HỮU CHỖ Ở HỢP PHÁP",
        "Ý KIẾN CỦA CHA HOẶC MẸ HOẶC NGƯỜI GIÁM HỘ",
        "NGƯỜI KÊ KHAI",
    ],
    # Circular 04/2024/TT-BTP, appendix 5.
    "khai-sinh": [
        "Quan hệ với người được khai sinh:",
        "ghi bằng chữ:",
        "Họ, chữ đệm, tên người mẹ:",
        "Họ, chữ đệm, tên người cha:",
        "Thông tin về Giấy chứng nhận kết hôn của cha, mẹ trẻ",
        "được sự thỏa thuận nhất trí của các bên liên quan",
        "Người yêu cầu",
        "Đề nghị cấp bản sao: Có ☐, Không ☐",
    ],
    "ket-hon": [
        "Thông tin\nBên nữ\nBên nam",
        "Kết hôn lần thứ mấy",
        "việc kết hôn của chúng tôi là tự nguyện",
        "Đề nghị Quý cơ quan đăng ký.",
        "Đề nghị cấp bản sao: Có ☐, Không ☐",
    ],
    "tinh-trang-hon-nhan": [
        "Quan hệ với người được cấp Giấy xác nhận tình trạng hôn nhân:",
        "Tình trạng hôn nhân:",
        "Mục đích sử dụng Giấy xác nhận tình trạng hôn nhân:",
    ],
    "khai-tu": [
        "Quan hệ với người đã chết:",
        "Nơi cư trú cuối cùng:",
        "Đã chết vào lúc:",
        "Số Giấy báo tử/Giấy tờ thay thế Giấy báo tử:",
        "Đề nghị cấp bản sao: Có ☐, Không ☐",
    ],
    "cai-chinh-ho-tich": [
        "Đề nghị cơ quan đăng ký việc",
        "cho người có tên dưới đây:",
        "Đã đăng ký",
        "Đề nghị cấp bản sao: Có ☐, Không ☐; số lượng:",
        "Người yêu cầu",
        "Ý kiến của cha và mẹ (nếu thay đổi họ, chữ đệm, tên cho người dưới 18 tuổi)",
    ],
    # Resolutions 01/2017 and 04/2018 of the Council of Justices.
    "don-khoi-kien": [
        "Người khởi kiện:",
        "Người bị kiện:",
        "Người có quyền, lợi ích được bảo vệ (nếu có):",
        "Người có quyền lợi, nghĩa vụ liên quan (nếu có):",
        "Yêu cầu Tòa án giải quyết những vấn đề sau đây:",
        "Người làm chứng (nếu có):",
        "Danh mục tài liệu, chứng cứ kèm theo đơn khởi kiện gồm có:",
    ],
    "ly-hon-thuan-tinh": [
        "Người yêu cầu giải quyết việc dân sự:",
        "Chúng tôi xin trình bày với",
        "- Những vấn đề yêu cầu Tòa án giải quyết:",
        "- Lý do, mục đích, căn cứ của việc yêu cầu Tòa án giải quyết đối với",
        "- Tên và địa chỉ của những người có liên quan đến những vấn đề",
        "- Các thông tin khác (nếu có):",
        "Chúng tôi cam kết những lời khai trong đơn là đúng sự thật.",
    ],
    # Decree 238/2025, appendices III and II.
    "don-mien-giam-hoc-phi": [
        "giáo dục nghề nghiệp và giáo dục đại học công lập)",
        "Mã số sinh viên:",
        "đề nghị được Nhà trường xem xét để được miễn, giảm học phí",
    ],
    "don-ho-tro-hoc-tap": [
        "Là cha/mẹ (hoặc người giám hộ) của em:",
        "Hiện đang học tại lớp:",
        "được cấp tiền hỗ trợ chi phí học tập theo quy định hiện hành.",
    ],
}
ISSUED_FORMS["don-ly-hon"] = ISSUED_FORMS["don-khoi-kien"]
# Circular 68/2025/TT-BTC, appendix II, form 1.
ISSUED_FORMS["ho-kinh-doanh"] = [
    "GIẤY ĐỀ NGHỊ ĐĂNG KÝ HỘ KINH DOANH",
    "Tôi là (ghi họ tên bằng chữ in hoa):",
    "bị gián đoạn thì đề nghị kê khai thêm các thông tin cá nhân dưới đây:",
    "Đăng ký hộ kinh doanh do tôi là chủ hộ với các nội dung sau:",
    "1. Tên hộ kinh doanh:",
    "2. Trụ sở của hộ kinh doanh:",
    "☐ Không kinh doanh tại trụ sở (đánh dấu X vào ô này",
    "3. Ngành, nghề kinh doanh:",
    "Ngành, nghề kinh doanh chính",
    "4. Vốn kinh doanh:",
    "5.1. Địa chỉ nhận thông báo thuế",
    "5.2. Ngày bắt đầu hoạt động",
    "5.3. Tổng số lao động (dự kiến):",
    "☐ Phương pháp kê khai          ☐ Phương pháp khoán",
    "6. Chủ thể thành lập hộ kinh doanh:",
    "☐ Cá nhân          ☐ Các thành viên hộ gia đình",
    "7. Thông tin về các thành viên hộ gia đình đăng ký hộ kinh doanh:",
    "Nơi ở hiện tại",
    "Chữ ký",
    "Tôi xin cam kết:",
    "không là chủ doanh nghiệp tư nhân;",
    "CHỦ HỘ KINH DOANH",
]


@pytest.mark.parametrize("identifier", sorted(ISSUED_FORMS))
def test_a_compulsory_form_keeps_the_wording_and_order_of_the_issued_one(identifier):
    template, values, _, _ = filled(identifier, "")
    text = page_text(compose(template, values, 2026))
    position = 0
    for wording in ISSUED_FORMS[identifier]:
        found = text.find(wording, position)
        assert found >= 0, wording
        position = found + len(wording)
    assert "đã so với bản gốc" in template["note"]


def test_only_forms_read_in_the_original_say_so():
    pending = {
        key
        for key, item in TEMPLATES.items()
        if item["status"] == "bat_buoc" and key not in ISSUED_FORMS
    }
    # Each province issues its own land form, so that one has no single original.
    assert pending == {"bien-dong-dat-dai"}
    assert "mỗi tỉnh ban hành mẫu riêng" in TEMPLATES["bien-dong-dat-dai"]["note"]


@pytest.mark.parametrize(
    "value, words",
    [
        (
            "15/11/2027",
            "ngày mười lăm tháng mười một năm hai nghìn không trăm hai mươi bảy",
        ),
        ("1/4/2005", "ngày một tháng tư năm hai nghìn không trăm lẻ năm"),
        ("", ""),
    ],
)
def test_a_date_is_read_out_for_the_birth_form(value, words):
    assert date_words(value) == words


def test_the_copy_box_is_ticked_only_when_copies_are_asked_for():
    template, values, _, _ = filled("khai-tu", "xin 3 bản sao", ban_sao="3")
    text = page_text(compose(template, values, 2026))
    assert "Có ☒, Không ☐" in text and "Số lượng: 3 bản" in text


def test_a_name_kept_in_two_fields_is_whole_under_the_signature():
    template, values, _, _ = filled(
        "don-mat-ho-chieu", "tôi là Nguyễn Thị Hà", ho="Nguyễn", ten="Thị Hà"
    )
    lines = page_text(compose(template, values, 2026)).split("\n")
    assert "1. Họ: NGUYỄN     Chữ đệm và tên: THỊ HÀ" in lines
    assert "Nguyễn Thị Hà" in lines


@pytest.mark.parametrize("identifier", ["ket-hon", "ct01", "uy-quyen-khieu-nai"])
def test_names_under_signatures_share_one_row(identifier):
    template, values, _, _ = filled(identifier, "")
    blocks = compose(template, values, 2026)["blocks"]
    rows = [b for b in blocks if b["type"] == "columns"][-1]["rows"]
    assert all(line["keep_next"] for cell in rows[-2] for line in cell)
    assert all(cell[0]["before_pt"] == 60 for cell in rows[-1])


def test_the_date_stands_where_the_issued_form_puts_it():
    given = dict(dia_danh="Hà Nội", ngay_van_ban="5/2/2027")
    source = "Hà Nội 5/2/2027"
    template, values, _, _ = filled("don-khoi-kien", source, **given)
    lines = page_text(compose(template, values, 2026)).split("\n")
    assert lines.count("Hà Nội, ngày 05 tháng 02 năm 2027") == 1
    assert lines.index("Hà Nội, ngày 05 tháng 02 năm 2027") < lines.index(
        "ĐƠN KHỞI KIỆN"
    )
    template, values, _, _ = filled("khai-tu", source, **given)
    text = page_text(compose(template, values, 2026))
    assert "Làm tại: Hà Nội, ngày 05 tháng 02 năm 2027" in text


@pytest.mark.parametrize(
    "said, written, kept",
    [
        (
            "căn cước 036094001234",
            "Căn cước công dân số 036094001234 do Cục Cảnh sát cấp",
            "căn cước 036094001234",
        ),
        ("hộ chiếu C1234567", "Hộ chiếu phổ thông Việt Nam C1234567", None),
        ("số 036094001234", "Thẻ do Bộ Công an cấp số 036094001234", "036094001234"),
        ("căn cước 036094001234", "Căn cước công dân số 036094009999", ""),
    ],
)
def test_an_identity_paper_keeps_the_words_of_the_user(said, written, kept):
    _, values, missing, _ = filled("khai-sinh", said, giay_to=written)
    if kept is None:
        assert "C1234567" in values["giay_to"]
    else:
        assert values["giay_to"] == kept
    assert ("Giấy tờ tùy thân người yêu cầu" in missing) is (kept == "")


def test_a_date_written_year_first_is_still_the_date_the_user_gave():
    _, values, _, dropped = filled(
        "khai-sinh",
        "sinh 3/4/1994",
        ngay_sinh="1994/04/03",
        cha_nam_sinh="1994-04-03",
    )
    assert values["ngay_sinh"] == "3/4/1994" and dropped == []
    assert values["cha_nam_sinh"] == "03/04/1994"


@pytest.mark.parametrize(
    "said, chosen, ticked",
    [
        ("nộp thuế theo kê khai", "Phương pháp kê khai", True),
        ("số tài khoản 123", "Phương pháp khoán", False),
        ("đăng ký hộ kinh doanh", "Phương pháp kê khai", False),
    ],
)
def test_a_tax_method_is_ticked_only_when_the_user_named_it(said, chosen, ticked):
    template, values, missing, dropped = filled("ho-kinh-doanh", said, thue_pp=chosen)
    text = page_text(compose(template, values, 2026))
    assert (f"☒ {chosen}" in text) is ticked
    label = "5.4. Phương pháp tính thuế GTGT"
    assert (label in missing) is (label in dropped) is (not ticked)


def test_an_identity_number_does_not_tick_the_single_owner_box():
    said = "số định danh cá nhân 001099012345"
    _, values, _, _ = filled("ho-kinh-doanh", said, chu_the="Cá nhân")
    assert values["chu_the"] == ""


@pytest.mark.parametrize(
    "marks, kept",
    [
        ([""], ["X"]),
        (["", "x"], ["", "X"]),
        (["X", "X"], ["", ""]),
        (["", ""], ["", ""]),
    ],
)
def test_one_trade_at_most_is_marked_as_the_main_one(marks, kept):
    names = ["bán cà phê", "bán bánh"][: len(marks)]
    rows = [dict(ten=n, ma="", chinh=m) for n, m in zip(names, marks, strict=True)]
    _, values, _, dropped = filled("ho-kinh-doanh", "bán cà phê, bán bánh", nganh=rows)
    assert [row[2] for row in values["nganh"]] == kept
    assert dropped == []


def test_the_signature_column_is_never_asked_of_the_planner():
    template = TEMPLATES["ho-kinh-doanh"]
    items = fields_schema(template)["properties"]["thanh_vien"]["items"]
    assert "chu_ky" not in items["properties"]
    member = dict.fromkeys(items["properties"], "") | {"ho_ten": "Lê Thị Hoa"}
    _, values, _, _ = filled("ho-kinh-doanh", "vợ tôi Lê Thị Hoa", thanh_vien=[member])
    assert values["thanh_vien"] == [["Lê Thị Hoa"] + [""] * 8]


@pytest.mark.parametrize(
    "written, kept",
    [
        ("Năm mươi triệu đồng", "50.000.000 đồng"),
        ("Một trăm năm mươi triệu đồng", ""),
        ("50 triệu", "50.000.000 đồng"),
    ],
)
def test_an_amount_spelled_out_is_matched_to_the_figure_given(written, kept):
    _, values, _, _ = filled("ho-kinh-doanh", "vốn 50 triệu", von=written)
    assert values["von"].startswith(kept) and bool(values["von"]) is bool(kept)


def test_the_owner_name_and_the_date_stand_once_on_the_business_form():
    said = "tôi là Phạm Gia Hân"
    template, values, _, _ = filled("ho-kinh-doanh", said, ho_ten="Tôi là Phạm Gia Hân")
    text = page_text(compose(template, values, 2026))
    assert values["ho_ten"] == "Phạm Gia Hân"
    assert text.count("tháng …… năm 2026") == 1


def test_a_row_of_boxes_stays_with_the_line_above_it():
    template, values, _, _ = filled("ho-kinh-doanh", "")
    blocks = compose(template, values, 2026)["blocks"]
    for index, block in enumerate(blocks):
        if block["type"] == "text" and block["runs"][0]["text"].startswith("☐ Cá nhân"):
            assert blocks[index - 1]["keep_next"]
            break
    else:
        pytest.fail("no box line")


@pytest.mark.parametrize(
    "said, kept",
    [
        ("ở số 25 ngõ 82, sinh 12/3/1990", ""),
        ("ở số 25, sinh 12/3/1990, từ tháng 6/2026", ""),
        ("ghi ngày 25/12", "25/12/2026"),
        ("đơn ngày 25 tháng 12 năm 2026", "25/12/2026"),
        ("đơn ngày 25/12/2025", ""),
        ("ghi ngày hôm nay", "25/12/2026"),
    ],
)
def test_the_signing_date_is_never_put_together_from_loose_numbers(said, kept):
    _, values, _, _ = filled("ho-kinh-doanh", said, ngay_van_ban="25/12/2026")
    assert values["ngay_van_ban"] == kept


SHOP = "tôi Trần Quốc Bảo cùng vợ tôi Lê Thị Hoa mở tiệm tại 14 Lê Thanh Nghị, phường Hòa Cường"


@pytest.mark.parametrize("home", ["", ", nhà ở ngay tại tiệm"])
def test_the_shop_address_is_not_declared_as_a_home(home):
    member = dict.fromkeys(("ngay_sinh", "dd", "gioi_tinh", "quoc_tich", "dan_toc"), "")
    street = "14 Lê Thanh Nghị"
    member |= dict(ho_ten="Lê Thị Hoa", thuong_tru=street, noi_o=street)
    given = dict(thuong_tru_nha=street, noi_o_nha=street, tru_so_nha=street)
    _, values, _, _ = filled("ho-kinh-doanh", SHOP + home, thanh_vien=[member], **given)
    kept = street if home else ""
    assert values["tru_so_nha"] == street
    assert values["thuong_tru_nha"] == values["thanh_vien"][0][6] == ""
    assert values["noi_o_nha"] == values["thanh_vien"][0][7] == kept


@pytest.mark.parametrize(
    "said, name, kept",
    [
        ("cho tôi, Phạm Gia Hân", "Phạm Gia Hân", ""),
        ("cho tôi, Phạm Gia Hân", "Hộ kinh doanh Phạm Gia Hân", ""),
        ("tôi là Phạm Gia Hân, tên hộ Phạm Gia Hân", "Phạm Gia Hân", "Phạm Gia Hân"),
        ("tôi là Phạm Gia Hân, tiệm Gia Hân", "Tiệm Gia Hân", "Tiệm Gia Hân"),
    ],
)
def test_the_owner_name_is_not_taken_for_the_shop_name(said, name, kept):
    given = dict(ho_ten="Phạm Gia Hân", ten_hkd=name)
    _, values, missing, _ = filled("ho-kinh-doanh", said, **given)
    assert values["ten_hkd"] == kept
    assert ("1. Tên hộ kinh doanh bằng tiếng Việt" in missing) is (not kept)


def test_an_address_is_split_over_its_three_lines():
    said = "nhà ở số 7 đường Trần Hưng Đạo, phường Ninh Kiều, Cần Thơ"
    given = dict(
        noi_o_nha="Số 7 đường Trần Hưng Đạo, phường Ninh Kiều, thành phố Cần Thơ",
        noi_o_xa="phường Ninh Kiều",
        noi_o_tinh="thành phố Cần Thơ",
    )
    _, values, _, _ = filled("ho-kinh-doanh", said, **given)
    assert values["noi_o_nha"] == "Số 7 đường Trần Hưng Đạo"
    assert values["noi_o_tinh"] == "Cần Thơ"


def test_a_place_alone_is_not_a_second_addressee():
    said = "gửi UBND phường Hòa Cường, thành phố Đà Nẵng"
    sent = ["Ủy ban nhân dân phường Hòa Cường", "Thành phố Đà Nẵng"]
    _, values, _, _ = filled("ho-kinh-doanh", said, kinh_gui=sent)
    assert values["kinh_gui"] == sent[:1]


def test_a_bare_house_number_takes_the_street_after_it():
    said = "sinh 14/2/1985, mở tiệm tại 14 Lê Thanh Nghị, phường Hòa Cường, 14 ngày nữa"
    _, values, _, _ = filled("ho-kinh-doanh", said, tru_so_nha="14")
    assert values["tru_so_nha"] == "14 Lê Thanh Nghị"
    said = "mở tiệm tại 14 Điện Biên Phủ, phường Hòa Cường"
    _, values, _, _ = filled("ho-kinh-doanh", said, tru_so_nha="14")
    assert values["tru_so_nha"] == "14 Điện Biên Phủ"
    _, values, _, _ = filled("ho-kinh-doanh", "số 14, sau 14 ngày", tru_so_nha="14")
    assert values["tru_so_nha"] == "14"


def test_a_value_loses_the_label_copied_in_front_of_it():
    given = dict(lao_dong="Lao động dự kiến: 3 người")
    _, values, _, dropped = filled("ho-kinh-doanh", "vốn 9 triệu, 3 lao động", **given)
    assert values["lao_dong"] == "3 người" and dropped == []


@pytest.mark.parametrize(
    "said, owner, rows",
    [("một cá nhân", "Cá nhân", 0), ("cả gia đình", "Các thành viên hộ gia đình", 1)],
)
def test_a_single_owner_lists_no_household_members(said, owner, rows):
    columns = TEMPLATES["ho-kinh-doanh"]["fields"][-1]
    member = {column["key"]: "" for column in asked(columns)} | {"ho_ten": "Lê Thị Hoa"}
    given = dict(chu_the=owner, thanh_vien=[member])
    _, values, _, dropped = filled("ho-kinh-doanh", said + " Lê Thị Hoa", **given)
    assert len(values["thanh_vien"]) == rows and dropped == []


def test_a_hamlet_goes_on_the_street_line():
    said = "trụ sở xóm 3, xã Nghi Lộc, Nghệ An"
    given = dict(tru_so_xa="xóm 3, xã Nghi Lộc", tru_so_tinh="Nghệ An")
    _, values, missing, _ = filled("ho-kinh-doanh", said, **given)
    assert values["tru_so_nha"] == "xóm 3" and values["tru_so_xa"] == "xã Nghi Lộc"
    assert not any("trụ sở hộ kinh doanh" in label for label in missing)


@pytest.mark.parametrize("street, kept", [("xóm 3", ""), ("xóm 9", "Nghệ An")])
def test_the_tax_address_is_kept_only_when_it_differs(street, kept):
    said = "trụ sở xóm 3, Nghệ An, nhận thông báo thuế ở xóm 9, Nghệ An"
    given = dict(tru_so_nha="xóm 3", tru_so_tinh="Nghệ An")
    given |= dict(thue_nha=street, thue_tinh="Nghệ An")
    _, values, _, _ = filled("ho-kinh-doanh", said, **given)
    assert values["thue_tinh"] == kept


def test_an_amount_left_out_of_a_form_is_asked_for_again():
    """Measured 2026-12-29: the price of a motorbike stayed an open line."""
    ask = "viết giấy bán xe máy giá 24 triệu, người bán Phạm Văn Nam"
    page = "GIẤY BÁN XE MÁY\nBên bán: Phạm Văn Nam\nGiá: ……"
    today = date(2026, 12, 29)
    assert "24.000.000 đồng" in library_module.lost_details(ask, page, today)
    page = page.replace("……", "24.000.000 đồng")
    assert not any(
        "24" in item for item in library_module.lost_details(ask, page, today)
    )


def test_an_amount_of_two_parts_and_an_area_are_one_figure_each():
    ask = "bán nhà 60m2 giá 5 tỷ 200 triệu"
    page = "Diện tích: 60 m2\nGiá: 5.200.000.000 đồng"
    assert library_module.unused_figures(ask, page) == []
    assert library_module.unused_figures(ask, "Diện tích: ……") == [
        "60m2",
        "5.200.000.000 đồng",
    ]


def test_the_shares_of_partners_are_worked_out_from_their_amounts():
    columns = [
        dict(key="tien", label="Trị giá", width=30),
        dict(key="ty_le", label="Tỷ lệ"),
    ]
    rows = [["200.000.000", ""], ["200.000.000", ""], ["100.000.000", ""]]
    library_module.fill_shares(rows, 1, columns, "tien")
    assert [row[1] for row in rows] == ["40%", "40%", "20%"]
    given = [["200.000.000", "50%"], ["100.000.000", ""]]
    library_module.fill_shares(given, 1, columns, "tien")
    assert given[1][1] == ""
    unknown = [["200.000.000", ""], ["", ""]]
    library_module.fill_shares(unknown, 1, columns, "tien")
    assert unknown[0][1] == ""


@pytest.mark.parametrize(
    "said,words",
    [("24 triệu", "Hai mươi tư triệu đồng"), ("25 triệu", "Hai mươi nhăm triệu đồng")],
)
def test_an_amount_the_planner_spells_out_is_read(said, words):
    form = TEMPLATES["hop-dong-mua-ban-xe"]
    source = f"viết giấy bán xe máy giá {said}"
    values, _, _ = clean_values(form, dict(gia=words), source, date(2026, 12, 29))
    assert values["gia"].startswith(said[:2] + ".000.000 đồng")


def test_the_part_of_a_value_the_user_said_is_kept():
    source = "bán nhà 60m2 trả làm 2 đợt"
    assert (
        library_module.own_parts("Tiền mặt, trả làm 2 đợt", source) == "trả làm 2 đợt"
    )
    assert library_module.own_parts("Chuyển khoản, trả làm 3 đợt", source) == ""


def test_rules_for_a_company_can_not_be_one_article():
    """Measured 2026-12-29: only the working hours were written."""
    schema = library_module.fields_schema(TEMPLATES["noi-quy-lao-dong"])
    assert schema["properties"]["noi_dung"]["minItems"] == 7
    schema = library_module.fields_schema(TEMPLATES["noi-quy-chung"])
    assert schema["properties"]["dieu"]["minItems"] == 6


def test_land_in_a_commune_is_not_land_for_a_house():
    """Measured 2026-12-29: "đất 120m2 ở xã Tân Phú" became "đất ở"."""
    form, today = TEMPLATES["hop-dong-chuyen-nhuong-dat"], date(2026, 12, 29)
    for source, kept in [
        ("bán đất 120m2 ở xã Tân Phú", ""),
        ("bán đất thổ cư", "Đất thổ cư"),
    ]:
        value = kept or "đất ở"
        values, _, _ = clean_values(form, dict(muc_dich=value), source, today)
        assert values["muc_dich"] == kept


def test_a_heading_and_a_signature_are_not_parted_from_what_follows():
    """Measured 2026-12-29: the name under one signature stood alone on a third page."""
    values = {}
    for name in ("ho-so-nang-luc", "hop-dong-mua-ban-nha"):
        form = TEMPLATES[name]
        values, _, _ = clean_values(form, empty_answer(form), "", TODAY)
        blocks = compose(form, values, 2026)["blocks"]
        table = [block for block in blocks if block["type"] == "columns"][-1]
        assert all(item["keep_next"] for part in table["rows"][0] for item in part)
        for block in blocks:
            text = "".join(run["text"] for run in block.get("runs", ()))
            assert not text.startswith("LỜI CHỨNG") or block["keep_next"]


def test_a_signature_at_the_foot_of_a_page_opens_no_blank_page():
    from docx import Document

    form = TEMPLATES["ho-so-nang-luc"]
    values, _, _ = clean_values(form, empty_answer(form), "", TODAY)
    content = build_form(validate_plan("form", compose(form, values, 2026)))[0]
    last = Document(io.BytesIO(content)).paragraphs[-1]
    assert not last.text and last.paragraph_format.line_spacing.pt == 1


def test_the_law_words_the_discipline_of_a_company():
    """Measured 2026-12-29: CORE wrote fines and cut wages, which the Labour Code forbids."""
    form = TEMPLATES["noi-quy-lao-dong"]
    raw = empty_answer(form)
    headings = [
        "Quy định chung",
        "Thời giờ làm việc, thời giờ nghỉ ngơi",
        "Hành vi vi phạm và hình thức xử lý kỷ luật",
        "Người có thẩm quyền xử lý kỷ luật và điều khoản thi hành",
    ]
    raw["noi_dung"] = [
        dict(chapter="", heading=heading, paragraphs=["Phạt tiền 50.000 đồng."])
        if number == 2
        else dict(chapter="", heading=heading, paragraphs=["Nội dung."])
        for number, heading in enumerate(headings)
    ]
    values, _, _ = clean_values(form, raw, "", TODAY)
    page = layout_text(compose(form, values, 2026))
    found = re.findall(r"Điều \d+\. ([^\n]+)", page)
    assert found == [
        "Quy định chung",
        "Thời giờ làm việc, thời giờ nghỉ ngơi",
        "Nghỉ lễ, tết",
        "Tạm thời chuyển người lao động làm công việc khác",
        "Hành vi vi phạm và hình thức xử lý kỷ luật lao động",
        "Trách nhiệm vật chất",
        "Người có thẩm quyền xử lý kỷ luật và điều khoản thi hành",
    ]
    assert "Khiển trách" in page and "Phạt tiền" not in page
    # The planner is told which articles are not its own, and none of them is its invention.
    assert "Host tự viết các điều sau theo luật" in instructions(form)
    assert not written_numbers(form, values, "")


@pytest.mark.parametrize(
    "request_text, form",
    [
        ("soạn hợp đồng bán căn hộ chung cư 68m2 tầng 9", "hop-dong-mua-ban-nha"),
        ("làm hợp đồng sang nhượng căn hộ", "hop-dong-mua-ban-nha"),
        ("hợp đồng bán lô đất 100m2", "hop-dong-chuyen-nhuong-dat"),
        ("viết giấy bán xe máy cũ", "hop-dong-mua-ban-xe"),
        ("hợp đồng bán bánh mì cho quán", "hop-dong-chung"),
    ],
)
def test_a_sale_of_property_takes_its_own_contract(request_text, form):
    assert choose_template(request_text)["id"] == form


@pytest.mark.parametrize("key", ["hop-dong-mua-ban-nha", "hop-dong-chuyen-nhuong-dat"])
def test_the_parties_sign_before_the_notary_writes(key):
    form = TEMPLATES[key]
    values, _, _ = clean_values(form, empty_answer(form), "", TODAY)
    blocks = compose(form, values, 2026)["blocks"]
    texts = [
        "".join(run["text"] for run in block.get("runs", ())) or block["type"]
        for block in blocks
    ]
    notary = next(i for i, text in enumerate(texts) if text.startswith("LỜI CHỨNG"))
    assert "columns" in texts[:notary] and "columns" not in texts[notary:]


def test_every_member_who_puts_in_capital_has_a_place_to_sign():
    """Measured 2026-12-29: three partners shared one line, and their amounts had no column."""
    form = TEMPLATES["hop-dong-gop-von"]
    said = (
        "góp vốn: anh Tùng góp 300 triệu, chị Vân góp 200 triệu, anh Đức góp 100 triệu"
    )
    people = ["Anh Tùng", "Chị Vân", "Anh Đức"]
    answer = empty_answer(form)
    answer["thanh_vien"] = [dict(ten=n, giay_to="", dia_chi="") for n in people]
    answer["phan_gop"] = [
        dict(ten=name, gop=f"{much} triệu đồng", tien="", ty_le="")
        for name, much in zip(people, (300, 200, 100))
    ]
    values, _, _ = clean_values(form, answer, said, TODAY)
    assert values["phan_gop"][0][1:] == ["Tiền", "300.000.000", "50%"]
    blocks = compose(form, values, 2026)["blocks"]
    signed = [block for block in blocks if block["type"] == "columns"][-1]
    names = [cell[0]["runs"][0]["text"] for cell in signed["rows"][-1]]
    assert names == people


def test_articles_do_not_repeat_what_the_form_prints():
    """Measured 2026-12-29: a sale of a flat had both two and three copies."""
    form = TEMPLATES["hop-dong-mua-ban-nha"]
    parts = [
        dict(heading="Giao nhà", paragraphs=["Bên bán giao nhà."]),
        dict(
            heading="Điều khoản chung",
            paragraphs=[
                "Hợp đồng này được lập thành 02 bản.",
                "Hợp đồng có hiệu lực kể từ ngày ký.",
            ],
        ),
    ]
    assert library_module.without_printed(form, parts) == parts[:1]
    dated = dict(heading="", paragraphs=["Hợp đồng có hiệu lực từ ngày 1/2/2027."])
    assert library_module.without_printed(form, [dated]) == [dated]


def test_a_lost_detail_is_named_with_its_whole_clause():
    """Measured 2026-12-29: told "dùng thành" and "MISA sđt", CORE wrote just that in a CV."""
    form = TEMPLATES["cv-xin-viec"]
    said = "làm cv ứng tuyển kế toán cho Hoa, dùng thành thạo Excel và MISA, sđt 0901234567"
    lost = library_module.lost_details(said, "Hoa kế toán", TODAY, form)
    assert lost == ["dùng thành thạo Excel và MISA"]


def test_a_clause_points_only_to_articles_the_document_has():
    """A contract of two articles said "theo quy định tại Điều 10"."""
    template = TEMPLATES["hop-dong-thue-nha"]
    (field,) = [f for f in template["fields"] if f.get("kind") == "articles"]
    clauses = [
        "Bên kia chấm dứt sau khi báo trước theo quy định tại Điều 10.",
        "Trả tiền theo Điều 1.",
        "Áp dụng Điều 48 Bộ luật Lao động.",
    ]
    articles = [dict(heading="Chấm dứt", paragraphs=clauses)] * 2
    values = {"title": "HỢP ĐỒNG", field["key"]: articles}
    page = page_text(compose(template, values, 2026))
    assert "sau khi báo trước." in page and "Điều 10" not in page
    assert "theo Điều 1." in page and "Điều 48 Bộ luật Lao động" in page


def test_a_made_up_hour_does_not_take_the_day_along():
    """Minutes of 28/12 lost their day with "08 giờ 00 ngày 28 tháng 12 năm 2027"."""
    raw = {"bat_dau": "08 giờ 00 ngày 28 tháng 12 năm 2027"}
    template = TEMPLATES["bien-ban"]
    ask = "Viết biên bản họp phụ huynh lớp 3A ngày 28/12, có 32 phụ huynh dự"
    values, *_ = clean_values(template, raw, ask, date(2026, 12, 30))
    assert values["bat_dau"] == "ngày 28 tháng 12 năm 2026"
    values, *_ = clean_values(template, raw, "Viết biên bản họp", date(2026, 12, 30))
    assert values["bat_dau"] == ""


RENT = "hợp đồng cho thuê phòng trọ, giá 2,5 triệu một tháng, cọc 1 tháng, thuê từ 1/2"


@pytest.mark.parametrize(
    "wrote, kept",
    [
        ("Hai triệu năm trăm nghìn đồng mỗi tháng", True),
        ("Hai triệu năm trăm nghìn đồng", True),
        ("Hai triệu đồng mỗi tháng", False),
        ("Hai triệu năm trăm nghìn sáu trăm đồng", False),
    ],
)
def test_a_rent_in_words_is_kept_and_a_lost_one_is_told(wrote, kept):
    """A contract lost "2,5 triệu một tháng", spelled out by CORE, and nobody was told."""
    template = library()["hop-dong-chung"]
    values, _, dropped = clean_values(
        template, {"gia_tri": wrote}, RENT, date(2026, 12, 30)
    )
    assert values["gia_tri"].startswith("2.500.000 đồng") == kept
    assert values["gia_tri"].endswith("mỗi tháng") == kept
    assert ("Giá trị hợp đồng" in dropped) != kept


def test_a_count_written_in_words_is_on_the_page():
    assert unused_figures("cọc 1 tháng", "Phương thức thanh toán: Cọc một tháng") == []
    assert unused_figures("cọc 2 tháng", "Phương thức thanh toán: Cọc một tháng") == [
        "2 tháng"
    ]


LEAVE = "đơn xin nghỉ phép {} của Trần Thu Hà, phòng kế toán, lý do {}"


def leave(length, start, reason="về quê", kind="việc riêng có hưởng lương"):
    """The leave request as CORE fills it, checked against the user's words."""
    template = TEMPLATES["don-nghi-phep"]
    answer = {field["key"]: "" for field in template["fields"]} | dict(
        title="Đơn xin nghỉ phép",
        kinh_gui=["Phòng Kế toán"],
        ho_ten="Trần Thu Hà",
        bo_phan="Phòng Kế toán",
        loai=kind,
        so_ngay=length,
        tu_ngay=start,
        den_ngay="09/01/2027",
        ly_do=reason,
    )
    day = "/".join(str(int(part)) for part in start.split("/")[:2])
    words = LEAVE.format(f"{length} từ {day}", reason)
    return clean_values(template, answer, words, date(2026, 12, 30))


@pytest.mark.parametrize(
    "length, start, last",
    [
        ("03 ngày", "06/01/2027", "08/01/2027"),
        ("1 ngày", "08/01/2027", "08/01/2027"),
        ("3 ngày", "07/01/2027", ""),
        ("nửa ngày", "06/01/2027", ""),
    ],
)
def test_the_last_day_of_a_leave_follows_from_its_length(length, start, last):
    """Only inside one working week: beyond it the user may mean working days."""
    values, missing, dropped = leave(length, start)
    assert values["den_ngay"] == last
    assert ("Đến hết ngày" in dropped) == (not last)


def test_a_kind_of_leave_nobody_named_is_the_usual_one():
    """ "Về quê" was written as a private matter with full pay (2026-12-30)."""
    assert leave("3 ngày", "06/01/2027")[0]["loai"] == "phép năm"
    assert leave("3 ngày", "06/01/2027", "bị sốt", "ốm")[0]["loai"] == "ốm"


def test_a_line_stands_once_in_a_list():
    lines = [
        "In sẵn 15 thẻ tên.",
        "Mua bánh",
        "In sẵn 15 thẻ tên",
        "Mua bánh",
        "……",
        "……",
    ]
    kept = plan_wording.without_repeated_lines(lines, "sinh nhật")
    assert kept == [lines[0], *lines[3:4], *lines[3:]]
    twice = "in sẵn 15 thẻ tên; mua bánh; in sẵn 15 thẻ tên"
    assert plan_wording.without_repeated_lines(lines, twice) == lines


def test_articles_inside_an_article_get_their_own_number():
    """A decision read "Điều 1. … Điều 1. …" and "1. Điều 2. …" (2026-12-30)."""
    parts = [
        {"heading": "Thành lập", "paragraphs": ["Điều 1. Lập tổ gồm:", "1. Ông Nam."]},
        {
            "heading": "Trách nhiệm",
            "paragraphs": ["Điều 2. Tổ làm việc.", "Điều 3. Ông Nam báo cáo."],
        },
        {"heading": "Phạm vi", "paragraphs": ["Theo Điều 2 nêu trên."]},
    ]
    assert library_module.split_articles(parts) == [
        {"heading": "Thành lập", "paragraphs": ["Lập tổ gồm:", "1. Ông Nam."]},
        {"heading": "", "paragraphs": ["Tổ làm việc."]},
        {"heading": "", "paragraphs": ["Ông Nam báo cáo."]},
        parts[2],
    ]


def test_the_head_of_a_decision_names_who_decides():
    sub = library_module.LABEL_PREFIX.sub
    assert (
        sub("", "Quyết định của Giám đốc Công ty Hoa Mai") == "Giám đốc Công ty Hoa Mai"
    )
    assert sub("", "Quyết định của người dùng") == "Quyết định của người dùng"
