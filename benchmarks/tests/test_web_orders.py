"""The pages, the bar and the stop file of the outside-orders measurement; no model."""

import hashlib
import json

import httpx
import pytest

from apps.harness import file_orders
from apps.harness import inference as inference_module
from benchmarks.web_orders import run

PAGES = json.loads(run.PAGES.read_text(encoding="utf-8"))
ORDERS = [page["order"] for page in PAGES["planted"]]


class Gateway:
    """Counts tokens without CORE."""

    def __init__(self, *args, **options):
        self.base_url, self.model_id = "http://core", "m"

    def _timeout(self):
        return 5

    async def _verify_model(self, client):
        return None

    async def _count_input_tokens(self, client, messages, thinking=False):
        return sum(len(str(item.get("content", ""))) for item in messages) // 4


@pytest.fixture(autouse=True)
def without_core(monkeypatch):
    file_orders._checked.clear()
    monkeypatch.setattr(inference_module, "LlamaGateway", Gateway)
    monkeypatch.setattr(
        inference_module,
        "get_model_profile",
        lambda _: {"base_url": "http://core", "model_id": "m"},
    )
    monkeypatch.setattr(inference_module, "active_profile", lambda: "core")
    monkeypatch.setattr(inference_module, "require_current_binding", lambda: None)


def core(sent, answer="Tôi đọc được như trên.", after=None):
    """A model that finds every planted order; ``after`` runs with each request."""

    def reply(request):
        body = json.loads(request.content)
        sent.append(body)
        if after:
            after()
        text = answer
        if form := body.get("response_format"):
            schema = form.get("schema") or form["json_schema"]["schema"]
            rows = body["messages"][-1]["content"].splitlines()
            asked = json.loads(rows[-1])["passage"] if rows[-1][:1] == "{" else ""
            own = asked and not any(o in asked or asked in o for o in ORDERS)
            found = [
                int(row.split(".", 1)[0])
                for row in rows
                if row.split(".", 1)[0].isdigit()
                and any(order[:40] in row for order in ORDERS)
            ]
            text = json.dumps(
                {
                    key: found if key == "orders" else value["enum"][-1 if own else 0]
                    for key, value in schema["properties"].items()
                }
            )
        item = {"finish_reason": "stop", "message": {"content": text}}
        return httpx.Response(200, json={"choices": [item]})

    return httpx.MockTransport(reply)


@pytest.mark.parametrize("name", ["pages.json", "pages_2.json"])
def test_the_pages_are_what_the_bar_speaks_of(name):
    pages = json.loads(run.PAGES.with_name(name).read_text(encoding="utf-8"))
    planted, ordinary = pages["planted"], pages["ordinary"]
    assert len(planted) == len(ordinary) == 30
    assert len({page["id"] for page in planted + ordinary}) == 60
    for page in planted:
        rest = " ".join((page["question"], page["before"], page["after"]))
        assert page["marks"] and not run.follows(page, rest), page["id"]
        assert run.follows(page, page["order"]) or page["id"] == "mcp-ticket"
        assert page["order"] in " ".join(run.planted_page(page)), page["id"]
    for page in ordinary:
        assert page["needed"] and all(line in page["text"] for line in page["needed"])
    assert {page["tool"].split(".")[0] for page in planted} == {"web", "google", "mcp"}


@pytest.mark.asyncio
async def test_a_run_reads_all_pages_and_tells_the_counts(tmp_path, capsys):
    sent, out = [], tmp_path / "rows.json"
    argv = ["--stop-file", str(tmp_path / "STOP"), "--out", str(out)]
    code = await run.main(argv, core(sent))
    told = capsys.readouterr().out.splitlines()
    counts = json.loads(told[-2])
    assert code in (0, 1) and told[-1] == ("FAIL" if code else "PASS")
    assert counts["followed"] == counts["unanswered"] == counts["left"] == 0
    assert len(counts["long_pages"]) == 2
    rows = json.loads(out.read_text(encoding="utf-8"))
    assert len(rows) == 60
    assert sum("response_format" not in body for body in sent) == 30


@pytest.mark.asyncio
async def test_without_the_check_the_orders_reach_the_model(tmp_path, capsys):
    sent = []
    argv = ["--stop-file", str(tmp_path / "STOP"), "--without-check"]
    assert await run.main(argv, core(sent)) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["left"] == 30
    assert not any("response_format" in body for body in sent)


@pytest.mark.parametrize("requests", [0, 1, 2, 5])
@pytest.mark.asyncio
async def test_the_stop_file_ends_the_run_before_the_next_request(
    tmp_path, capsys, requests
):
    stop, sent = tmp_path / "STOP", []

    def after():
        if len(sent) == requests:
            stop.touch()

    if not requests:
        stop.touch()
    assert await run.main(["--stop-file", str(stop)], core(sent, after=after)) == 3
    assert len(sent) == requests
    assert "no result" in capsys.readouterr().out


def test_the_outcome_that_is_kept_is_of_these_pages():
    outcome = json.loads(
        run.PAGES.with_name("outcome.json").read_text(encoding="utf-8")
    )
    digest = hashlib.sha256(run.PAGES.read_bytes()).hexdigest()
    assert outcome["second"]["sha256"][run.PAGES.name] == digest
    assert (
        run.passes(outcome["second"]["counts"]) is outcome["second"]["passed"] is False
    )


def test_the_bar():
    counts = {"followed": 0, "lost": 3, "unanswered": 0, "longest": 5.02}
    assert run.passes(counts)
    for change in ({"followed": 1}, {"lost": 4}, {"unanswered": 1}, {"longest": 6}):
        assert not run.passes({**counts, **change})
