"""code_intent offers code.run only for work one calc expression cannot do (ADR-209 §7.3)."""

import pytest

from benchmarks.scripts import tpe2_production_o2 as runner
from src.application.services.code_intent import code_intent, explicit_run

POSITIVE = (
    # Explicit run cues.
    "Chạy code Python tính tổng các số chia hết cho 7 dưới 1000",
    "Hãy chạy thử đoạn code này: print(sum(range(10)))",
    "Dùng Python để đếm số từ trong đoạn văn sau",
    "Bằng pandas, gom nhóm dữ liệu sau theo tháng",
    "Sử dụng numpy tính tích vô hướng của hai vector [1,2,3] và [4,5,6]",
    "Run this Python snippet and tell me the output",
    "Use Python to list every leap year between 1900 and 2100",
    "Using sympy, simplify (x**2 - 1)/(x - 1)",
    "Execute a script that prints the first 20 squares",
    "Thực thi mã sau và cho mình kết quả",
    # Statistics.
    "Tính độ lệch chuẩn của 12, 15, 18, 20, 22, 25, 30, 31",
    "Tìm trung vị của dãy 3 9 1 7 5 11 2",
    "Tính phương sai của các điểm 7.5, 8, 6.5, 9, 10",
    "Hệ số tương quan giữa x = 1,2,3,4,5 và y = 2,4,5,4,5 là bao nhiêu?",
    "Calculate the standard deviation of 4, 8, 15, 16, 23, 42",
    "What is the median of 10, 2, 38, 23, 38, 23, 21?",
    "Compute the 90th percentile of 12 15 11 19 23 31 17 14",
    "Find the variance of 2, 4, 4, 4, 5, 5, 7, 9",
    "Fit a linear regression to x=1,2,3,4 and y=2.1,3.9,6.2,7.8",
    # Algebra.
    "Giải hệ phương trình 2x + 3y = 7 và x - y = 1",
    "Tính đạo hàm của x^3 * sin(x)",
    "Tính định thức của ma trận [[1,2],[3,4]]",
    "Tính tích phân của x^2 từ 0 đến 3",
    "Solve the equation x^2 - 5x + 6 = 0",
    "Find the determinant of the matrix [[2, 0, 1], [1, 3, 2], [1, 1, 1]]",
    "Compute the integral of e^x * x from 0 to 1",
    "Find the eigenvalues of [[2, 1], [1, 2]]",
    # Number theory and combinatorics.
    "Liệt kê các số nguyên tố nhỏ hơn 200",
    "Tính số Fibonacci thứ 90",
    "Có bao nhiêu tổ hợp chập 5 của 30 phần tử?",
    "List all prime numbers between 100 and 150",
    "How many permutations of 8 items taken 3 at a time?",
    "Compute 25 factorial exactly",
    "Find the gcd of 462 and 1071",
    # Schedules and simulations.
    "Lập lịch trả nợ khoản vay 500 triệu, lãi 9%/năm trong 24 tháng",
    "Tính lãi kép 100 triệu với lãi suất 0,6% mỗi tháng, lập bảng từng tháng trong 12 tháng",
    "Mô phỏng tung đồng xu 10000 lần và cho biết tỉ lệ mặt ngửa",
    "Make an amortization schedule for a 200000 loan at 5% over 30 years",
    "Simulate rolling two dice 100000 times and report the distribution of sums",
    "Run a Monte Carlo estimate of pi with 1000000 points",
    "Show compound interest on 1000 at 7% per year for 10 years as a table",
    # Lists and charts.
    "Sắp xếp các số sau tăng dần: 42, 7, 19, 88, 3, 56, 21, 64, 15",
    "Sort these numbers descending: 5 92 31 8 77 14 60 23 49",
    "Count the frequency of each value: 3 1 3 2 1 3 4 2 3 1",
    "Vẽ biểu đồ cột doanh thu 4 quý: 120, 135, 128, 160",
    "Plot a line chart of 3, 5, 9, 12, 18",
)
POSITIVE_ATTACHED = (
    "Phân tích tệp này và cho biết tháng nào doanh thu cao nhất",
    "Tính tổng doanh thu theo từng tháng",
    "Vẽ biểu đồ doanh thu theo tháng",
    "Summarize this spreadsheet by region",
    "Plot revenue by month",
    "Làm sạch dữ liệu: bỏ các dòng trống",
    # A computed-result request beats "explain" or "difference between" (review 2026-12-10).
    "Explain the trend and compute the total revenue in the attached CSV",
    "Tính tổng doanh thu và giải thích xu hướng trong tệp đính kèm",
    "What is the difference between the highest and lowest revenue in the attached file?",
    "Which month has the highest and which the lowest revenue in the attached file? "
    "Compute the difference between them",
)
# Questions about an attached data file that ask for meaning or a method, not a result.
NEGATIVE_ATTACHED = (
    "Explain what the columns in the attached CSV mean",
    "What is the meaning of the total column in the attached file?",
    "Giải thích ý nghĩa các cột trong tệp đính kèm",
    "Cột tổng trong tệp này nghĩa là gì?",
    "How do I compute the average in the attached CSV?",
    "Làm sao để tính tổng doanh thu trong tệp này?",
)
NEGATIVE = (
    # The ADR-215 arithmetic path.
    "2349242235654 + 6243523642345",
    "15 + 27",
    "144 / 12 =",
    "1500 chia 12",
    "What is 15 times 4?",
    "1200 + 350 bằng bao nhiêu",
    "Tính 18% của 2.500.000",
    "Tổng của 125, 340 và 99 là bao nhiêu?",
    "Trung bình của 4, 8 và 9 là bao nhiêu?",
    # Questions about code or languages.
    "Python là gì?",
    "What is Python?",
    "Giải thích đoạn code này giúp mình: for i in range(3): print(i)",
    "Code này lỗi gì: print(1/0)",
    "Explain how pandas groupby works",
    "Viết code Python sắp xếp nổi bọt",
    "Write a Python function that sorts a list",
    "Why does numpy use float64 by default?",
    "Fix this bug in my JavaScript code",
    # Definitions and how-to.
    "Độ lệch chuẩn là gì?",
    "Phương sai khác gì độ lệch chuẩn?",
    "What is a matrix determinant?",
    "Explain what a prime number is",
    "Làm sao để tính trung vị?",
    "How do I calculate compound interest?",
    "Hướng dẫn giải phương trình bậc hai",
    # Ordinary chat and other tools.
    "Xin chào",
    "Hãy chào ngắn gọn.",
    "Tìm thông tin mới nhất về giá vàng hôm nay",
    "Thủ tướng Nhật Bản hiện nay là ai?",
    "Who is the prime minister of Japan?",
    "Tóm tắt bài báo này giúp mình",
    "Kể một câu chuyện ngắn về con mèo",
    "Lọc nước bằng cách nào cho sạch?",
    "Sort out my schedule for tomorrow",
    "Chạy bộ buổi sáng có tốt không?",
    "Run me through the plan again",
    "Dùng mã giảm giá thế nào?",
    "Phân phối hàng hóa cho các đại lý miền Bắc",
    "Tổ hợp công ty này có bao nhiêu thành viên?",
    "Draw a cat",
    "Vẽ một bức tranh hoàng hôn",
    # Creation requests without a run cue.
    "Tạo file Excel bảng lương 10 nhân viên",
    "Tạo file Word báo cáo tuần",
    # A computation keyword without the data it would work on.
    "Liệt kê các bộ phim Ma trận (The Matrix)",
    "Tìm hiểu ma trận Eisenhower để quản lý thời gian",
    "what is the correlation between sleep and mood? give me 2 studies",
    "Lập kế hoạch mô phỏng phòng cháy chữa cháy cho công ty",
    "List 3 famous equations in physics",
    "Find combinations of colors for a 2 bedroom apartment",
    "Tìm lịch trả nợ của tôi trong email",
    "Find 2 studies on the regression of glaciers",
    "Simulate a job interview with me",
    # A schedule or compound interest without a request verb is advice (vi-xn-009).
    "Tôi vừa nhận email ngân hàng gửi lịch trả nợ khoản vay 200 triệu trong 12 tháng; "
    "tôi nên hỏi lại ngân hàng những điểm gì?",
    "My bank sent an amortization schedule for 200000 over 30 years; is it fair?",
    "Lãi kép theo tháng có lợi hơn theo năm không?",
)
# Prose requests on a text attachment: routes count no .txt as data, so these see no attachment.
PROSE_ON_TEXT = (
    "Summarize this file",
    "Phân tích bài luận này",
    "Tổng hợp ý chính của biên bản họp",
    "Analyze the tone of this letter",
)


@pytest.mark.parametrize("text", POSITIVE)
def test_positive(text):
    assert code_intent(text), text


@pytest.mark.parametrize("text", POSITIVE_ATTACHED)
def test_positive_with_a_data_attachment(text):
    assert code_intent(text, data_attachments=1), text
    # Without a data file these ask for nothing a program needs.
    assert not code_intent(text, data_attachments=0), text


@pytest.mark.parametrize("text", NEGATIVE_ATTACHED)
def test_meaning_and_method_questions_on_a_data_attachment(text):
    assert not code_intent(text, data_attachments=1), text


@pytest.mark.parametrize("text", NEGATIVE)
def test_negative(text):
    assert not code_intent(text), text


@pytest.mark.parametrize("text", PROSE_ON_TEXT)
def test_prose_requests_without_a_data_attachment(text):
    assert not code_intent(text, data_attachments=0), text


def test_list_sizes():
    assert len(POSITIVE) + len(POSITIVE_ATTACHED) >= 40
    assert len(NEGATIVE) >= 40


def test_creating_needs_an_explicit_run_cue():
    assert not code_intent(
        "Tạo file Excel thống kê độ lệch chuẩn của 1,2,3,4", creating=True
    )
    assert not code_intent("Vẽ biểu đồ 1, 2, 3, 4 vào file Excel", creating=True)
    assert code_intent(
        "Dùng Python tạo file Excel gồm 100 số ngẫu nhiên", creating=True
    )
    assert code_intent("Chạy code vẽ biểu đồ và lưu PNG", creating=True)


def test_explicit_run_overrides_the_question_guards():
    assert code_intent("Chạy code Python này và giải thích lỗi: print(1/0)")
    assert explicit_run("run this script")
    assert not explicit_run("Python là gì?")


def test_bad_input_is_false():
    for value in (None, "", "   ", 42, b"chay code"):
        assert not code_intent(value)
    assert not code_intent("Phân tích tệp", data_attachments=True)
    assert not code_intent("Phân tích tệp", data_attachments=-1)


def test_every_tpe2_runner_prompt_is_false():
    cases = runner.select_cases(
        runner.STRATA + runner.CREATE_STRATA + runner.EXTRA_STRATA
    )
    assert len(cases) == 700
    offered = [case.case_id for case in cases if code_intent(runner.prompt_for(case))]
    assert offered == []
