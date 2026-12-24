"""The Vietnamese document template library: files, matching, value checks and pages (ADR-232)."""

import io
import json
import zipfile
from datetime import date

import pytest

from src.application.services import document_templates as library_module
from src.application.services.document_templates import (
    TemplateError,
    all_fields,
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
from src.application.services.form_compose import compose, date_text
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
            value = [{column["key"]: "ô" for column in field["columns"]}]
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
        source = json.dumps(answer, ensure_ascii=False)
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
    ],
)
def test_the_named_document_picks_its_own_template(request_text, identifier):
    assert choose_template(request_text)["id"] == identifier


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
