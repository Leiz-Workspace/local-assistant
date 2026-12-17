"""Test the Google W and X tools behind one-click approval cards (ADR-213 §19), with MockTransport only."""

import asyncio
import base64
import email
import email.policy
import json
import logging
import re
from uuid import uuid4

import pytest

from src.application.services.agent_loop import AgentError, AgentLoop
from src.application.services.connector_actions import ConnectorActions
from src.application.services.connectors import ConnectorError, signaled
from src.application.services.tool_registry import ToolRegistry
from src.application.services.connector_actions import MAX_PREVIEW_CHARS
from src.infrastructure.google_connectors import policy
from src.infrastructure.google_connectors import runtime as runtime_module
from src.infrastructure.google_connectors.runtime import (
    CLASS_LINES,
    MAX_WRITE_TEXT,
    GOOGLE_DOC,
    GOOGLE_FOLDER,
    clean,
    sheet_diff,
    sheet_value,
)
from tests.test_agent_create_tools import ReadyTools, Scripted, answer, call
from tests.test_connector_actions import (
    ACTIONS_ENV,
    CONVERSATION,
    PREFIX,
    actions_client,
    chat,
    decide,
    detail_code,
    pair_as,
    stopped_card,
)
from tests.test_google_tools import (
    A_TOOLS,
    FILE_ID,
    MESSAGE_ID,
    OTHER_MESSAGE,
    R_TOOLS,
    TOKEN,
    W_TOOLS,
    X_TOOLS,
    FakeGoogle,
    FakeProvider,
    b64url,
    body_json,
    failure,
    ok,
    runtime_for,
    target,
)

DESTRUCTIVE_ENV = "ASSISTANT_CONNECTOR_DESTRUCTIVE_ENABLED"
EVENT_ID = "evt0123abcdef"
DRAFT_ID = "r-1234567890123"
EVENT_PATH = f"/calendar/v3/calendars/primary/events/{EVENT_ID}"
EVENT_QUERY = [
    ("timeZone", "Asia/Ho_Chi_Minh"),
    (
        "fields",
        "etag,status,summary,description,location,start,end,attendees(email),"
        "recurrence,recurringEventId",
    ),
]
DOC_PATH = f"/v1/documents/{FILE_ID}"
SHEET_PATH = f"/v4/spreadsheets/{FILE_ID}/values/Sheet1%21A1%3AB2"
SLIDES_PATH = f"/v1/presentations/{FILE_ID}"
SLIDES_FIELDS = (
    "title,revisionId,slides(objectId,slideProperties(layoutObjectId)),"
    "layouts(objectId,layoutProperties(name,masterObjectId),"
    "pageElements(shape(placeholder(type,index))))"
)


def layout(layout_id, name, *holders, master="m1"):
    """One layout row with its placeholder (type, index) pairs."""
    return {
        "objectId": layout_id,
        "layoutProperties": {"name": name, "masterObjectId": master},
        "pageElements": [
            {"shape": {"placeholder": {"type": kind, "index": index}}}
            for kind, index in holders
        ],
    }


# A deck made in Google Slides: TITLE_AND_BODY exists.
LAYOUTS = {
    "layouts": [
        layout("l_title", "TITLE", ("CENTERED_TITLE", 0), ("SUBTITLE", 0)),
        layout("l_body", "TITLE_AND_BODY", ("TITLE", 0), ("BODY", 0)),
    ]
}
DRAFT_PATH = f"/gmail/v1/users/me/drafts/{DRAFT_ID}"
FILE_PATH = f"/drive/v3/files/{FILE_ID}"
NO_CONTENT = (204, {}, b"")


def event(etag='"e1"', **over):
    value = {
        "etag": etag,
        "status": "confirmed",
        "summary": "Họp nhóm",
        "description": "Bàn kế hoạch",
        "location": "Phòng 2",
        "start": {"dateTime": "2026-12-18T09:00:00+07:00"},
        "end": {"dateTime": "2026-12-18T10:00:00+07:00"},
        "attendees": [{"email": "an@example.com"}, {"email": "binh@example.com"}],
    }
    value.update(over)
    return value


def draft(message_id=MESSAGE_ID, to="An <an@example.com>", body="Nội dung thư nháp"):
    return {
        "id": DRAFT_ID,
        "message": {
            "id": message_id,
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "To", "value": to},
                    {"name": "Subject", "value": "Chào tuần mới"},
                ],
                "body": {"data": b64url(body.encode("utf-8"))},
            },
        },
    }


def doc_body(*paragraphs, revision="rev-1", title="Báo cáo"):
    return {
        "title": title,
        "revisionId": revision,
        "body": {
            "content": [
                {"paragraph": {"elements": [{"textRun": {"content": text}}]}}
                for text in paragraphs
            ]
        },
    }


def full_runtime(google, provider=None, **options):
    return runtime_for(
        google, provider, allow_actions=True, allow_destructive=True, **options
    )


async def approve(runtime, name, args):
    """The card (prepare_action) then the owner's approval of exactly that card."""
    validated, preview, guard = await runtime.prepare_action(runtime.owner, name, args)
    result = await runtime.execute_approved(runtime.owner, name, validated, guard=guard)
    return preview, guard, result


# --- manifest, flags and gates -----------------------------------------------------------------


def test_w_tools_need_the_approval_path_and_x_tools_the_destructive_opt_in_too():
    reads = runtime_for(FakeGoogle())
    actions = runtime_for(FakeGoogle(), allow_actions=True)
    full = full_runtime(FakeGoogle())

    def names(runtime):
        return {item.name for item in runtime.manifest.tools}

    assert names(reads) == set(R_TOOLS)
    assert names(actions) == set(R_TOOLS + A_TOOLS + W_TOOLS)
    assert names(full) == set(R_TOOLS + A_TOOLS + W_TOOLS + X_TOOLS)
    assert full.allow_destructive is True and actions.allow_destructive is False
    assert runtime_for(FakeGoogle(), allow_destructive=True).allow_destructive is False
    effects = {item.name: item.effect for item in full.manifest.tools}
    assert {name for name, effect in effects.items() if effect == "W"} == set(W_TOOLS)
    assert {name for name, effect in effects.items() if effect == "X"} == set(X_TOOLS)
    for item in full.manifest.tools:
        assert len(item.description.encode("utf-8")) <= 512


@pytest.mark.asyncio
async def test_a_chat_turn_never_runs_a_w_or_x_tool():
    google = FakeGoogle()
    provider = FakeProvider()
    runtime = full_runtime(google, provider)
    turn = runtime.turn(runtime.owner)
    try:
        for name, args in (
            ("google.docs.append_text", {"document_id": FILE_ID, "text": "x"}),
            ("google.gmail.send", {"to": "a@example.com", "body": "x"}),
            ("google.drive.trash", {"file_id": FILE_ID}),
        ):
            assert name in turn.bindings
            with pytest.raises(ConnectorError) as error:
                await turn.execute(runtime.owner, name, args)
            assert error.value.code == "connector_not_allowed", name
    finally:
        await turn.close()
    assert google.requests == [] and provider.fetched == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [None, "", "0" * 63, "G" * 64, 5, "0" * 64 + "\n"])
async def test_an_approved_w_or_x_call_needs_the_card_guard(guard):
    google = FakeGoogle()
    runtime = full_runtime(google)
    for name, args in (
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "x"}),
        ("google.gmail.send", {"to": "a@example.com", "body": "x"}),
    ):
        with pytest.raises(ConnectorError) as error:
            await runtime.execute_approved(runtime.owner, name, args, guard=guard)
        assert error.value.code == "connector_not_allowed"
    assert google.requests == []


@pytest.mark.asyncio
async def test_x_tools_are_refused_without_the_destructive_opt_in():
    google = FakeGoogle()
    runtime = runtime_for(google, allow_actions=True)
    args = {"to": "a@example.com", "body": "x"}
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(runtime.owner, "google.gmail.send", args)
    assert error.value.code == "connector_not_allowed"
    with pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(
            runtime.owner, "google.gmail.send", args, guard="0" * 64
        )
    assert error.value.code == "connector_not_allowed"
    turn = runtime.turn(runtime.owner)
    assert "google.gmail.send" not in turn.bindings
    await turn.close()
    # Nor without the approval path at all, nor for another owner.
    with pytest.raises(ConnectorError):
        await runtime_for(google).prepare_action(
            runtime.owner, "google.docs.append_text", {}
        )
    with pytest.raises(ConnectorError) as error:
        await full_runtime(google).prepare_action(uuid4(), "google.gmail.send", args)
    assert error.value.code == "connector_not_allowed"
    assert google.requests == []


def test_the_sync_preview_is_for_a_tools_only():
    runtime = full_runtime(FakeGoogle())
    with pytest.raises(ConnectorError) as error:
        runtime.action_preview(
            "google.gmail.send", {"to": "a@example.com", "body": "x"}
        )
    assert error.value.code == "connector_not_allowed"


@pytest.mark.asyncio
async def test_the_registry_never_runs_a_w_tool_and_the_loop_stops_for_approval():
    google = FakeGoogle()
    runtime = full_runtime(google)
    names = signaled(runtime.manifest, "cập nhật google sheet doanh thu", 3)
    assert names[0] == "google.sheets.update_range"
    turn = runtime.turn(runtime.owner)
    registry = ToolRegistry(
        ReadyTools(), runtime.owner, connectors=turn, connector_names=names
    )
    catalog = {item["name"]: item for item in registry.catalog()}
    assert catalog["google.sheets.update_range"]["effect"] == "W"
    args = {"spreadsheet_id": FILE_ID, "range": "A1:A1", "values_csv": "1"}
    inference = Scripted([call("google.sheets.update_range", args), answer("Xong.")])
    with pytest.raises(AgentError) as stopped:
        await AgentLoop(inference, registry, mode="auto").run(
            [{"role": "user", "content": "cập nhật google sheet doanh thu"}]
        )
    assert stopped.value.code == "approval_required"
    # Called directly, the registry binding refuses as well.
    with pytest.raises(ConnectorError) as error:
        await registry.execute("google.sheets.update_range", args)
    assert error.value.code == "connector_not_allowed"
    await turn.close()
    assert google.requests == []


@pytest.mark.parametrize(
    "text,first",
    [
        ("gửi gmail cho an về lịch họp", "google.gmail.send"),
        ("Gửi thư nháp hôm qua đi", "google.gmail.send_draft"),
        ("xóa tệp drive báo cáo cũ", "google.drive.trash"),
        ("hủy sự kiện google sáng mai", "google.calendar.delete_event"),
        ("sửa sự kiện google họp nhóm sang 10 giờ", "google.calendar.update_event"),
        ("thêm vào google doc phần kết luận", "google.docs.append_text"),
        ("thêm trang chiếu tổng kết", "google.slides.append_slide"),
    ],
)
def test_a_named_w_or_x_phrase_leads_the_signaled_slots(text, first):
    assert signaled(full_runtime(FakeGoogle()).manifest, text, 3)[0] == first


@pytest.mark.parametrize(
    "text",
    [
        "đọc thư gmail mới nhất",
        "google gmail",
        "google drive có gì mới",
        "https://docs.google.com/document/d/abc/edit tóm tắt",
        "https://docs.google.com/spreadsheets/d/abc/edit",
        "lịch họp tuần này",
        "xóa file tạm trong repo",
        "send email với smtp python",
    ],
)
def test_no_w_or_x_tool_from_a_link_or_a_service_without_an_edit_verb(text):
    names = signaled(full_runtime(FakeGoogle()).manifest, text, 3)
    assert not set(names) & set(W_TOOLS + X_TOOLS), (text, names)


DOC = "https://docs.google.com/document/d/1HZzGBJSnbcRsCnUYl7L6r1pQOOjB9Xc1/edit"
SHEET = "https://docs.google.com/spreadsheets/d/1VendorList2026_sheetK8/edit"
DECK = "https://docs.google.com/presentation/d/1TrainingDeck2026_slidesZ3/edit"


@pytest.mark.parametrize(
    "text, wanted",
    [
        # Regression (live 2026-12-17): a natural edit request with a link got no W tool.
        (
            f"Thêm một dòng 'Dòng thêm qua chat.' vào cuối tài liệu này: {DOC}",
            {"google.docs.append_text", "google.docs.replace_text"},
        ),
        (f"sửa ô B3 trong {SHEET} thành 12", {"google.sheets.update_range"}),
        (f"cap nhat bang nay {SHEET}: B2 = 10", {"google.sheets.update_range"}),
        (f"{DECK} add a closing slide", {"google.slides.append_slide"}),
        (f"Replace 'draft' with 'final' in {DOC}", {"google.docs.replace_text"}),
    ],
)
def test_an_edit_verb_with_an_editor_link_offers_that_editors_w_tools(text, wanted):
    names = signaled(full_runtime(FakeGoogle()).manifest, text, 3)
    assert wanted <= set(names), (text, names)
    # Only the linked editor's W tools; never X, never another service's W tool.
    service = next(iter(wanted)).split(".")[1]
    for name in names:
        tool = full_runtime(FakeGoogle()).manifest.get(name)
        assert tool.effect != "X", (text, names)
        assert tool.effect != "W" or tool.service == service, (text, names)


@pytest.mark.parametrize(
    "text",
    [
        # A link without an edit verb, or only "/edit" inside the URL.
        f"tóm tắt {DOC}",
        f"{SHEET}",
        f"đọc {DECK} rồi cho tôi biết có mấy trang",
        # An edit verb without an editor link.
        "sửa thư gmail mới nhất giúp tôi",
        "thêm sự kiện vào lịch",
        "cập nhật file trên drive",
        "sửa tệp này https://drive.google.com/file/d/1abc/view",
        # Review 2026-12-17: read-only phrases that hold an edit word.
        f"Đọc thêm tài liệu {DOC}",
        f"Giải thích thêm phần 2 trong {DOC}",
        f"Đọc {DOC} và cho tôi biết thêm về điều khoản",
        f"Read {DOC} and summarize them",
        f"Read these two files and summarize them: {DOC} {SHEET}",
        f"What is the latest update in {DOC}?",
        f"Tóm tắt {DOC} thay vì đọc hết",
        f"Tài liệu {DOC} có gì thay đổi?",
        f"Show the change log in {DOC}",
        f"Explain the edit policy in {DOC}",
        f"Đoạn cập nhật trong {DOC} nói gì?",
        f"So sánh {DOC} với {SHEET}",
        # An edit word inside another link, with or without a scheme.
        f"Tóm tắt {DOC} theo hướng dẫn github.com/acme/wiki/edit",
        f"Tóm tắt {DOC}, xem www.example.com/update",
    ],
)
def test_no_w_tool_without_both_an_edit_verb_and_an_editor_link(text):
    names = signaled(full_runtime(FakeGoogle()).manifest, text, 3)
    assert not set(names) & set(W_TOOLS + X_TOOLS), (text, names)


@pytest.mark.parametrize(
    "text",
    [f"thêm rồi xóa tài liệu {DOC}", f"sửa rồi chuyển vào thùng rác {DOC}"],
)
def test_an_edit_link_keeps_its_w_tools_ahead_of_an_inferred_x_tool(text):
    # ADR-213 §28 (owner 2026-12-17): a delete request may now offer drive.trash, but an
    # edit asked with a link keeps its read and W tools in the three slots first.
    manifest = full_runtime(FakeGoogle()).manifest
    names = signaled(manifest, text, 3)
    assert "google.docs.append_text" in names
    assert not set(names) & set(X_TOOLS), (text, names)
    more = signaled(manifest, text, 6)
    assert "google.drive.trash" in more
    assert more.index("google.docs.append_text") < more.index("google.drive.trash")


def test_a_named_w_tool_is_not_joined_by_its_siblings_from_the_link():
    text = f"Đọc {DOC} rồi append google doc một dòng cuối"
    names = signaled(full_runtime(FakeGoogle()).manifest, text, 3)
    assert "google.docs.append_text" in names
    assert "google.docs.replace_text" not in names


# --- policy: exactly the per-tool write rules -------------------------------------------------


def test_the_write_rules_open_exactly_five_targets():
    rules = {
        name: [(rule.method, rule.host, rule.template) for rule in value]
        for name, value in policy.WRITE_RULES.items()
    }
    assert rules == {
        "google.calendar.update_event": [
            ("PATCH", "www.googleapis.com", policy.CALENDAR_EVENT)
        ],
        "google.calendar.delete_event": [
            ("DELETE", "www.googleapis.com", policy.CALENDAR_EVENT)
        ],
        "google.gmail.send_draft": [
            ("POST", "gmail.googleapis.com", "/gmail/v1/users/me/drafts/send")
        ],
        "google.gmail.send": [
            ("POST", "gmail.googleapis.com", "/gmail/v1/users/me/messages/send")
        ],
        "google.drive.trash": [
            ("PATCH", "www.googleapis.com", "/drive/v3/files/{file_id}")
        ],
    }
    # The general table is unchanged: no service accepts PATCH or DELETE on its own.
    assert "PATCH" not in policy.METHODS and "DELETE" not in policy.METHODS
    assert {
        "send",
        "trash",
        "emptyTrash",
        "batchDelete",
        "permissions",
        "settings",
    } <= (policy.REFUSED_OPERATIONS)


EVENT_SLOTS = {"calendar_id": "primary", "event_id": EVENT_ID}


@pytest.mark.parametrize(
    "method,host,template,slots,query,operation",
    [
        # Permanent delete, empty trash and sharing on Drive.
        (
            "DELETE",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            None,
            None,
        ),
        (
            "DELETE",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            None,
            "google.drive.trash",
        ),
        (
            "DELETE",
            "www.googleapis.com",
            "/drive/v3/files/trash",
            {},
            None,
            "google.drive.trash",
        ),
        ("DELETE", "www.googleapis.com", "/drive/v3/files/emptyTrash", {}, None, None),
        (
            "POST",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}/permissions",
            {"file_id": FILE_ID},
            None,
            None,
        ),
        (
            "POST",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}/permissions",
            {"file_id": FILE_ID},
            None,
            "google.drive.trash",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}/permissions/{file_id}",
            {"file_id": FILE_ID},
            None,
            "google.drive.trash",
        ),
        # A slot value spelling a refused operation never becomes one.
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": "emptyTrash"},
            None,
            "google.drive.trash",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": "permissions"},
            None,
            "google.drive.trash",
        ),
        # PATCH or DELETE outside a rule, or under another tool's name.
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            None,
            None,
        ),
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            None,
            "google.calendar.update_event",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "none"},
            None,
        ),
        (
            "DELETE",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "none"},
            "google.calendar.update_event",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "none"},
            "google.docs.append_text",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "none"},
            "google.gmail.send",
        ),
        (
            "PATCH",
            "docs.googleapis.com",
            "/v1/documents/{file_id}",
            {"file_id": FILE_ID},
            None,
            "google.drive.trash",
        ),
        (
            "DELETE",
            "www.googleapis.com",
            "/calendar/v3/calendars/{calendar_id}",
            {"calendar_id": "primary"},
            None,
            "google.calendar.delete_event",
        ),
        (
            "DELETE",
            "www.googleapis.com",
            "/calendar/v3/calendars/{calendar_id}/acl/{event_id}",
            EVENT_SLOTS,
            None,
            "google.calendar.delete_event",
        ),
        # Guests must never be notified, and no other query key is accepted.
        (
            "PATCH",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "all"},
            "google.calendar.update_event",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            None,
            "google.calendar.update_event",
        ),
        (
            "DELETE",
            "www.googleapis.com",
            policy.CALENDAR_EVENT,
            EVENT_SLOTS,
            {"sendUpdates": "externalOnly"},
            "google.calendar.delete_event",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            {"addParents": "x"},
            "google.drive.trash",
        ),
        (
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            {"removeParents": "x"},
            "google.drive.trash",
        ),
        # Gmail: send only through the two pinned paths; trash, delete, settings, filters,
        # forwarding and batchDelete stay refused.
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/send",
            {},
            None,
            None,
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/drafts/send",
            {},
            None,
            None,
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/drafts/send",
            {},
            None,
            "google.gmail.send",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/{message_id}/send",
            {"message_id": MESSAGE_ID},
            None,
            "google.gmail.send",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/{message_id}/trash",
            {"message_id": MESSAGE_ID},
            None,
            "google.gmail.send",
        ),
        (
            "DELETE",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/{message_id}",
            {"message_id": MESSAGE_ID},
            None,
            "google.gmail.send",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/batchDelete",
            {},
            None,
            "google.gmail.send",
        ),
        (
            "PUT",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/settings/autoForwarding",
            {},
            None,
            "google.gmail.send",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/settings/filters",
            {},
            None,
            None,
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/send",
            {},
            {"uploadType": "media"},
            "google.gmail.send",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/send",
            {},
            None,
            "unknown.tool",
        ),
        (
            "POST",
            "gmail.googleapis.com",
            "/gmail/v1/users/me/messages/send",
            {},
            None,
            5,
        ),
        # Sheets clear and Docs/Slides are untouched by the rules.
        (
            "POST",
            "sheets.googleapis.com",
            "/v4/spreadsheets/{file_id}/values:batchClear",
            {"file_id": FILE_ID},
            None,
            None,
        ),
        (
            "POST",
            "sheets.googleapis.com",
            "/v4/spreadsheets/{file_id}/values/{a1_range}:clear",
            {"file_id": FILE_ID, "a1_range": "A1:B2"},
            None,
            "google.sheets.update_range",
        ),
    ],
)
def test_everything_outside_the_per_tool_rules_stays_refused(
    method, host, template, slots, query, operation
):
    with pytest.raises(policy.GoogleApiError) as refused:
        policy.build_target(method, host, template, slots, query, operation)
    assert refused.value.code == "google_arguments_invalid"


@pytest.mark.parametrize(
    "operation,body",
    [
        ("google.drive.trash", {"trashed": False}),
        ("google.drive.trash", {"trashed": 1}),
        ("google.drive.trash", {"trashed": True, "name": "x"}),
        ("google.drive.trash", {"trashed": True, "parents": ["x"]}),
        ("google.drive.trash", {}),
        ("google.drive.trash", None),
        ("google.calendar.update_event", {"status": "cancelled"}),
        ("google.calendar.update_event", {"summary": "x", "attendees": []}),
        ("google.calendar.update_event", {"start": {"date": "2026-12-18"}}),
        ("google.calendar.update_event", {"start": {"dateTime": 5}}),
        ("google.calendar.update_event", {}),
        ("google.calendar.delete_event", {"x": 1}),
        ("google.gmail.send_draft", {"id": "../x"}),
        ("google.gmail.send_draft", {"id": DRAFT_ID, "message": {}}),
        ("google.gmail.send", {"raw": ""}),
        ("google.gmail.send", {"raw": "x", "threadId": "1"}),
    ],
)
def test_a_write_body_outside_its_rule_is_refused(operation, body):
    rule = policy.WRITE_RULES[operation][0]
    with pytest.raises(policy.GoogleApiError):
        policy.check_write_body(rule, body, None)
    # Raw content never goes through a rule.
    with pytest.raises(policy.GoogleApiError):
        policy.check_write_body(rule, None, b"x")


def test_the_rule_targets_build_with_their_exact_query():
    trash = policy.build_target(
        "PATCH",
        "www.googleapis.com",
        "/drive/v3/files/{file_id}",
        {"file_id": FILE_ID},
        {"supportsAllDrives": True, "fields": "id,trashed"},
        "google.drive.trash",
    )
    assert trash.raw_target == (
        f"/drive/v3/files/{FILE_ID}?supportsAllDrives=true&fields=id%2Ctrashed".encode()
    )
    assert trash.rule is policy.WRITE_RULES["google.drive.trash"][0]
    send = policy.build_target(
        "POST",
        "gmail.googleapis.com",
        "/gmail/v1/users/me/drafts/send",
        {},
        None,
        "google.gmail.send_draft",
    )
    assert send.path == "/gmail/v1/users/me/drafts/send"
    # Reads never carry a rule.
    assert (
        policy.build_target(
            "GET", "www.googleapis.com", "/drive/v3/files", {}, None
        ).rule
        is None
    )


@pytest.mark.asyncio
async def test_the_client_refuses_a_rule_call_with_a_bad_body_before_any_request():
    from src.infrastructure.google_connectors.client import GoogleApiClient

    google = FakeGoogle()
    provider = FakeProvider()
    from src.infrastructure.google_connectors.runtime import ProviderTokens

    client = GoogleApiClient(ProviderTokens(provider), transport=google.transport())
    with pytest.raises(policy.GoogleApiError):
        await client.request(
            "PATCH",
            "www.googleapis.com",
            "/drive/v3/files/{file_id}",
            {"file_id": FILE_ID},
            json_body={"trashed": True, "name": "renamed"},
            max_bytes=1024,
            operation="google.drive.trash",
        )
    assert google.requests == [] and provider.fetched == 0


# --- each tool: the exact card read and the exact write ------------------------------------------


APPEND_FIELDS = "title,revisionId,body(content(startIndex,endIndex))"


def doc_end(*spans, revision="rev-1", title="Báo cáo tuần"):
    """A Docs reply of APPEND_FIELDS: a section break, then (start, end) of each element."""
    content = [{"endIndex": 1, "sectionBreak": {}}]
    content += [{"startIndex": start, "endIndex": end} for start, end in spans]
    return {"title": title, "revisionId": revision, "body": {"content": content}}


def append_requests(location, text, start, units):
    span = {"startIndex": start, "endIndex": start + units}
    return [
        {"insertText": {"location": {"index": location}, "text": text}},
        {
            "updateParagraphStyle": {
                "range": span,
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType,alignment,indentStart,indentEnd,"
                "indentFirstLine,spaceAbove,spaceBelow,lineSpacing",
            }
        },
        {
            "updateTextStyle": {
                "range": span,
                "textStyle": {},
                "fields": "bold,italic,underline,strikethrough,smallCaps,"
                "backgroundColor,foregroundColor,fontSize,weightedFontFamily,"
                "baselineOffset,link",
            }
        },
        {"deleteParagraphBullets": {"range": span}},
    ]


@pytest.mark.asyncio
async def test_docs_append_text_reads_the_end_then_inserts_a_plain_paragraph():
    google = (
        FakeGoogle()
        .on("GET", DOC_PATH, ok(doc_end((1, 30), (30, 52))))
        .on("POST", f"{DOC_PATH}:batchUpdate", ok({"replies": [{}]}))
    )
    runtime = full_runtime(google)
    args = {"document_id": FILE_ID, "text": "Kết luận\nHết."}
    preview, guard, result = await approve(runtime, "google.docs.append_text", args)
    card, again, write = google.requests
    for read in (card, again):
        assert target(read) == (
            "GET",
            "docs.googleapis.com",
            DOC_PATH,
            [("fields", APPEND_FIELDS)],
        )
    assert target(write) == (
        "POST",
        "docs.googleapis.com",
        f"{DOC_PATH}:batchUpdate",
        [],
    )
    # A new paragraph after the last one (which ends at 52), with the heading, bullet,
    # link or bold it would inherit reset for exactly the 13 inserted characters, and
    # pinned to the revision just re-read.
    assert body_json(write) == {
        "requests": append_requests(51, "\nKết luận\nHết.", 52, 13),
        "writeControl": {"requiredRevisionId": "rev-1"},
    }
    assert preview.splitlines() == [
        CLASS_LINES["google.docs.append_text"],
        "Tài liệu: Báo cáo tuần",
        "Thêm thành đoạn mới ở cuối tài liệu, kiểu chữ thường không gạch đầu dòng "
        "(13 ký tự):",
        "> + Kết luận",
        "> + Hết.",
    ]
    assert re.fullmatch(r"[0-9a-f]{64}", guard)
    assert result.text.startswith("Appended 13 character(s)")
    assert f"https://docs.google.com/document/d/{FILE_ID}/edit" in result.text


@pytest.mark.asyncio
async def test_an_append_to_an_empty_last_paragraph_fills_it_and_counts_utf16_units():
    # A new document: one empty paragraph [1, 2). The text goes into it (no blank first
    # line); an emoji is two UTF-16 units; CR LF is written as the LF the card shows.
    google = (
        FakeGoogle()
        .on("GET", DOC_PATH, ok(doc_end((1, 2))))
        .on("POST", f"{DOC_PATH}:batchUpdate", ok({"replies": []}))
    )
    runtime = full_runtime(google)
    args = {"document_id": FILE_ID, "text": "Xin chào \U0001f600\r\nHết"}
    await approve(runtime, "google.docs.append_text", args)
    write = google.requests[-1]
    assert body_json(write)["requests"] == append_requests(
        1, "Xin chào \U0001f600\nHết", 1, 15
    )


@pytest.mark.asyncio
async def test_an_append_without_usable_indices_falls_back_to_the_end_of_the_body():
    google = (
        FakeGoogle()
        .on("GET", DOC_PATH, ok({"title": "T", "body": {"content": [{"x": 1}]}}))
        .on("POST", f"{DOC_PATH}:batchUpdate", ok({"replies": [{}]}))
    )
    runtime = full_runtime(google)
    await approve(
        runtime, "google.docs.append_text", {"document_id": FILE_ID, "text": "A"}
    )
    assert body_json(google.requests[-1]) == {
        "requests": [{"insertText": {"endOfSegmentLocation": {}, "text": "\nA"}}]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args,path,first,moved",
    [
        (
            "google.docs.append_text",
            {"document_id": FILE_ID, "text": "A"},
            DOC_PATH,
            doc_end((1, 5)),
            {"revisionId": "rev-2"},
        ),
        (
            "google.docs.replace_text",
            {"document_id": FILE_ID, "find": "a", "replace": "b"},
            DOC_PATH,
            doc_body("a\n"),
            {"revisionId": "rev-2"},
        ),
        (
            "google.slides.append_slide",
            {"presentation_id": FILE_ID, "title": "T"},
            SLIDES_PATH,
            {"title": "D", "revisionId": "rev-1", "slides": [], **LAYOUTS},
            {"revisionId": "rev-2"},
        ),
    ],
)
async def test_a_revision_refusal_at_write_time_reads_as_stale_only_when_it_moved(
    name, args, path, first, moved
):
    # Google answers 400 when writeControl.requiredRevisionId is no longer the latest.
    google = (
        FakeGoogle()
        .on("GET", path, ok(first), ok(first), ok(moved))
        .on("POST", f"{path}:batchUpdate", failure(400, "badRequest"))
    )
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await approve(runtime, name, args)
    assert error.value.code == "connector_action_stale"
    *_, write, check = google.requests
    assert write.method == "POST" and body_json(write)["writeControl"] == {
        "requiredRevisionId": "rev-1"
    }
    assert target(check) == (
        "GET",
        target(check)[1],
        path,
        [("fields", "revisionId")],
    )
    # The same 400 while the revision is unchanged is a request Google refused.
    google = (
        FakeGoogle()
        .on("GET", path, ok(first), ok(first), ok({"revisionId": "rev-1"}))
        .on("POST", f"{path}:batchUpdate", failure(400, "badRequest"))
    )
    with pytest.raises(ConnectorError) as error:
        await approve(full_runtime(google), name, args)
    assert error.value.code == "connector_arguments_invalid"


@pytest.mark.asyncio
async def test_docs_replace_text_counts_case_sensitive_matches_and_pins_the_revision():
    body = doc_body("Chào Aevra, chào Aevra\n", "aevra viết thường\n")
    body["body"]["content"].append(
        {
            "table": {
                "tableRows": [
                    {
                        "tableCells": [
                            {
                                "content": [
                                    {
                                        "paragraph": {
                                            "elements": [
                                                {"textRun": {"content": "Aevra\n"}}
                                            ]
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        }
    )
    google = (
        FakeGoogle()
        .on("GET", DOC_PATH, ok(body))
        .on(
            "POST",
            f"{DOC_PATH}:batchUpdate",
            ok({"replies": [{"replaceAllText": {"occurrencesChanged": 3}}]}),
        )
    )
    runtime = full_runtime(google)
    args = {"document_id": FILE_ID, "find": "Aevra", "replace": "Lustra"}
    preview, _, result = await approve(runtime, "google.docs.replace_text", args)
    card, _, write = google.requests
    assert target(card)[3] == [("fields", "title,revisionId,body")]
    assert body_json(write) == {
        "requests": [
            {
                "replaceAllText": {
                    "containsText": {"text": "Aevra", "matchCase": True},
                    "replaceText": "Lustra",
                }
            }
        ],
        "writeControl": {"requiredRevisionId": "rev-1"},
    }
    assert "> - “Aevra”\n> + “Lustra”" in preview
    assert "Số chỗ khớp tìm thấy trong thân tài liệu: 3" in preview
    assert result.text.startswith("Replaced 3 occurrence(s)")
    # No match: the card says so; an empty replacement reads as a removal.
    google = FakeGoogle().on("GET", DOC_PATH, ok(doc_body("không có\n")))
    runtime = full_runtime(google)
    _, preview, _ = await runtime.prepare_action(
        runtime.owner,
        "google.docs.replace_text",
        {"document_id": FILE_ID, "find": "x", "replace": ""},
    )
    assert "Số chỗ khớp tìm thấy trong thân tài liệu: 0" in preview
    assert "Không có chỗ nào khớp" in preview and "> + (xóa chữ tìm thấy)" in preview


@pytest.mark.asyncio
async def test_the_replace_card_shows_the_exact_strings_with_their_spaces():
    google = FakeGoogle().on("GET", DOC_PATH, ok(doc_body("Aevra  x Aevra y\n")))
    runtime = full_runtime(google)
    args = {"document_id": FILE_ID, "find": " Aevra  ", "replace": "Lustra   2"}
    _, preview, _ = await runtime.prepare_action(
        runtime.owner, "google.docs.replace_text", args
    )
    assert "> - “ Aevra  ”\n> + “Lustra   2”" in preview
    assert "Số chỗ khớp tìm thấy trong thân tài liệu: 0" in preview


@pytest.mark.asyncio
async def test_sheets_update_range_shows_before_and_after_and_writes_raw_values():
    google = (
        FakeGoogle()
        .on(
            "GET",
            SHEET_PATH,
            ok({"range": "Sheet1!A1:B2", "values": [["Tên", "Điểm cũ"], ["An"]]}),
        )
        .on("PUT", SHEET_PATH, ok({"updatedCells": 4}))
    )
    runtime = full_runtime(google)
    args = {
        "spreadsheet_id": FILE_ID,
        "range": "Sheet1!A1:B2",
        "values_csv": "Tên,Điểm\nAn,=1+1",
    }
    preview, _, result = await approve(runtime, "google.sheets.update_range", args)
    card, again, write = google.requests
    for read in (card, again):
        assert target(read) == (
            "GET",
            "sheets.googleapis.com",
            SHEET_PATH,
            [("majorDimension", "ROWS"), ("valueRenderOption", "FORMATTED_VALUE")],
        )
    assert target(write) == (
        "PUT",
        "sheets.googleapis.com",
        SHEET_PATH,
        [("valueInputOption", "RAW")],
    )
    assert body_json(write) == {
        "range": "Sheet1!A1:B2",
        "majorDimension": "ROWS",
        "values": [["Tên", "Điểm"], ["An", "=1+1"]],
    }
    assert preview.splitlines()[1:] == [
        "Vùng: Sheet1!A1:B2 (2 dòng × 2 cột), ghi dạng giá trị thô (không chạy công thức)",
        "Mọi ô được ghi thành chữ (không có ô nào là số thuần).",
        "Ô thay đổi: 2/4",
        "Trước:",
        "> Tên | Điểm cũ",
        "> An | ·",
        "Sau:",
        "> Tên | Điểm",
        "> An | =1+1",
    ]
    assert result.text.startswith("Updated 4 cell(s) in range Sheet1!A1:B2")


def test_a_wide_range_update_lists_changed_cells_with_every_new_value_in_full():
    before = [[f"giá trị cũ rất dài 0-{column}" for column in range(10)]] + [
        ["giữ"] * 10 for _ in range(19)
    ]
    after = [[f"mới {column}" + "x" * 60 for column in range(10)]] + [
        ["giữ"] * 10 for _ in range(19)
    ]
    text = sheet_diff("Sheet1!C5:L24", before, after, 3, 5)
    assert len(text) <= 2400
    assert "Ô thay đổi: 10/200" in text
    assert "Các ô thay đổi (trước -> sau):" in text
    # The current value may be cut; the value written never is.
    assert "> C5: giá trị cũ rất dài 0-0 -> mới 0" + "x" * 60 in text
    assert "> L5: " in text and "còn" not in text
    # Every model or sheet line stays behind "> ".
    host = [line for line in text.splitlines() if not line.startswith("> ")]
    assert not any(re.match(r"[A-Z]{1,3}[0-9]+:", line) for line in host)


def test_a_range_update_too_large_to_show_in_full_gets_no_card():
    before = [["cũ"] * 10 for _ in range(20)]
    after = [
        [f"giá trị mới {row}-{column}" for column in range(10)] for row in range(20)
    ]
    with pytest.raises(ConnectorError) as error:
        sheet_diff("Sheet1!C5:L24", before, after, 3, 5)
    assert error.value.code == "connector_arguments_invalid"
    # One long cell is shown in full in the tables, never cut to 40 characters.
    text = sheet_diff("A1:B1", [["", ""]], [["a" * 300, "b"]], 1, 1)
    assert "> " + "a" * 300 + " | b" in text


@pytest.mark.parametrize(
    "cell,value",
    [
        ("1500000", 1500000),
        ("-2.5", -2.5),
        ("0", 0),
        ("0.75", 0.75),
        ("123456789012345", 123456789012345),
        ("1234567890123456", "1234567890123456"),
        ("007", "007"),
        ("1,500", "1,500"),
        ("1e5", "1e5"),
        ("+1", "+1"),
        (" 1", " 1"),
        ("1.", "1."),
        (".5", ".5"),
        ("=SUM(A1:A2)", "=SUM(A1:A2)"),
        ("12/2026", "12/2026"),
        ("", ""),
    ],
)
def test_only_a_plain_decimal_cell_is_written_as_a_number(cell, value):
    written = sheet_value(cell)
    assert written == value and type(written) is type(value)


@pytest.mark.asyncio
async def test_a_numeric_column_is_sent_as_json_numbers_under_raw():
    path = f"/v4/spreadsheets/{FILE_ID}/values/A1%3AB2"
    google = (
        FakeGoogle()
        .on("GET", path, ok({"range": "Sheet1!A1:B2", "values": [["Tháng"], ["12"]]}))
        .on("PUT", path, ok({"updatedCells": 4}))
    )
    runtime = full_runtime(google)
    args = {
        "spreadsheet_id": FILE_ID,
        "range": "A1:B2",
        "values_csv": "Tháng,Doanh thu\n12,1500000",
    }
    preview, _, _ = await approve(runtime, "google.sheets.update_range", args)
    write = google.requests[-1]
    assert target(write)[3] == [("valueInputOption", "RAW")]
    assert body_json(write)["values"] == [["Tháng", "Doanh thu"], [12, 1500000]]
    assert "Ô ghi thành số: 2; các ô khác ghi thành chữ." in preview
    assert "Mọi ô được ghi thành số." not in preview


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cell, path",
    [
        ("B2", "B2%3AB2"),
        ("Sheet1!B2", "Sheet1%21B2%3AB2"),
    ],
)
async def test_one_cell_range_reads_as_that_cell(cell, path, caplog):
    """Regression (live 2026-12-17): "đặt ô B2 thành 10" came as range "B2" and was refused."""
    full = f"/v4/spreadsheets/{FILE_ID}/values/{path}"
    google = (
        FakeGoogle()
        .on("GET", full, ok({"range": "Sheet1!B2", "values": [["4"]]}))
        .on("PUT", full, ok({"updatedCells": 1}))
    )
    runtime = full_runtime(google)
    args = {"spreadsheet_id": FILE_ID, "range": cell, "values_csv": "10"}
    preview, _, _ = await approve(runtime, "google.sheets.update_range", args)
    assert body_json(google.requests[-1])["values"] == [[10]]
    assert "(1 dòng × 1 cột)" in preview and "Mọi ô được ghi thành số." in preview


@pytest.mark.asyncio
async def test_a_refused_card_logs_field_kinds_only(caplog):
    runtime = full_runtime(FakeGoogle())
    args = {
        "spreadsheet_id": FILE_ID,
        "range": "B2",
        "values_csv": "1,2",
        "x": "secret",
    }
    with caplog.at_level(logging.INFO), pytest.raises(ConnectorError):
        await runtime.prepare_action(runtime.owner, "google.sheets.update_range", args)
    line = next(
        r.getMessage()
        for r in caplog.records
        if "arguments_invalid tool=" in r.getMessage()
    )
    assert line.startswith(
        "connector_google_arguments_invalid tool=google.sheets.update_range fields="
    )
    assert "extra:extra_forbidden" in line and "secret" not in line


@pytest.mark.parametrize(
    "args",
    [
        {"range": "A1:B2", "values_csv": "1,2\n3"},
        {"range": "A1:B2", "values_csv": "1,2\n3,4\n5,6"},
        {"range": "A1:B2", "values_csv": "1,2,3\n4,5,6"},
        {"range": "A1", "values_csv": "1,2"},
        {"range": "A", "values_csv": "1"},
        {"range": "A1:A21", "values_csv": "\n".join("1" for _ in range(21))},
        {"range": "A1:K1", "values_csv": ",".join("1" for _ in range(11))},
        {"range": "B2:A1", "values_csv": "1"},
        {"range": "Bảng!A1:A1", "values_csv": "1"},
        {"range": "A1:A1", "values_csv": "x" * 1001},
        {"range": "A1:A1", "values_csv": "a\u202eb"},
        {"range": "A1:A1", "values_csv": "a\u200bb"},
    ],
)
@pytest.mark.asyncio
async def test_a_range_update_outside_its_bounds_is_refused_before_any_request(args):
    google = FakeGoogle()
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner,
            "google.sheets.update_range",
            {"spreadsheet_id": FILE_ID, **args},
        )
    assert error.value.code == "connector_arguments_invalid"
    assert google.requests == []


@pytest.mark.asyncio
async def test_slides_append_slide_creates_one_slide_at_the_end_with_its_text():
    google = (
        FakeGoogle()
        .on(
            "GET",
            SLIDES_PATH,
            ok(
                {
                    "title": "Kế hoạch",
                    "revisionId": "r9",
                    "slides": [{"objectId": "p1"}, {"objectId": "p2"}],
                    **LAYOUTS,
                }
            ),
        )
        .on("POST", f"{SLIDES_PATH}:batchUpdate", ok({"replies": [{}, {}, {}]}))
    )
    runtime = full_runtime(google)
    args = {
        "presentation_id": FILE_ID,
        "title": "Tổng kết",
        "body": "- Ý một\n\n* Ý hai",
    }
    preview, _, result = await approve(runtime, "google.slides.append_slide", args)
    card, _, write = google.requests
    assert target(card) == (
        "GET",
        "slides.googleapis.com",
        SLIDES_PATH,
        [("fields", SLIDES_FIELDS)],
    )
    sent = body_json(write)
    create, title, body = sent["requests"]
    slide_id = create["createSlide"]["objectId"]
    suffix = re.fullmatch(r"aevra_slide_([0-9a-f]{16})", slide_id)[1]
    assert create == {
        "createSlide": {
            "objectId": slide_id,
            "slideLayoutReference": {"layoutId": "l_body"},
            "placeholderIdMappings": [
                {
                    "layoutPlaceholder": {"type": "TITLE", "index": 0},
                    "objectId": f"aevra_title_{suffix}",
                },
                {
                    "layoutPlaceholder": {"type": "BODY", "index": 0},
                    "objectId": f"aevra_body_{suffix}",
                },
            ],
        }
    }
    assert "insertionIndex" not in create["createSlide"]
    assert title == {
        "insertText": {
            "objectId": f"aevra_title_{suffix}",
            "insertionIndex": 0,
            "text": "Tổng kết",
        }
    }
    assert body == {
        "insertText": {
            "objectId": f"aevra_body_{suffix}",
            "insertionIndex": 0,
            "text": "Ý một\nÝ hai",
        }
    }
    assert sent["writeControl"] == {"requiredRevisionId": "r9"}
    assert "Hiện có 2 trang chiếu; thêm trang thứ 3 ở cuối" in preview
    assert "> + Tiêu đề: Tổng kết\nNội dung (2 dòng):\n> + Ý một\n> + Ý hai" in preview
    assert result.text.startswith("Appended one slide")


def deck(*layouts, last=None):
    slides = [{"objectId": "s1"}]
    if last:
        slides[0]["slideProperties"] = {"layoutObjectId": last}
    return {
        "title": "Deck",
        "revisionId": "r1",
        "slides": slides,
        "layouts": list(layouts),
    }


async def chosen_layout(reply):
    google = (
        FakeGoogle()
        .on("GET", SLIDES_PATH, ok(reply))
        .on("POST", f"{SLIDES_PATH}:batchUpdate", ok({"replies": []}))
    )
    runtime = full_runtime(google)
    args = {"presentation_id": FILE_ID, "title": "T", "body": "- x"}
    await approve(runtime, "google.slides.append_slide", args)
    write = google.requests[-1]
    return body_json(write)["requests"][0]["createSlide"]["slideLayoutReference"]


@pytest.mark.asyncio
async def test_append_slide_uses_the_title_and_content_layout_of_a_powerpoint_import():
    """Regression (live 2026-12-17): a deck from google.slides.create (a PPTX import) has
    no TITLE_AND_BODY layout, and Google refused predefinedLayout with 400."""
    reply = deck(
        layout("p5", "TITLE", ("CENTERED_TITLE", 0), ("SUBTITLE", 0)),
        layout("p6", "OBJECT", ("TITLE", 0), ("BODY", 0), ("FOOTER", 0)),
        layout("p7", "SECTION_HEADER", ("TITLE", 0), ("BODY", 0)),
        layout("p10", "TITLE_ONLY", ("TITLE", 0)),
        last="p5",
    )
    assert await chosen_layout(reply) == {"layoutId": "p6"}


@pytest.mark.asyncio
async def test_append_slide_prefers_the_last_slides_master_then_its_layout():
    reply = deck(
        layout("a_body", "TITLE_AND_BODY", ("TITLE", 0), ("BODY", 0), master="m_a"),
        layout("b_custom", "CUSTOM", ("TITLE", 0), ("BODY", 0), master="m_b"),
        layout("b_title", "TITLE", ("CENTERED_TITLE", 0), master="m_b"),
        last="b_title",
    )
    assert await chosen_layout(reply) == {"layoutId": "b_custom"}
    reply = deck(
        layout("c1", "CUSTOM", ("TITLE", 0), ("BODY", 0)),
        layout("c2", "CUSTOM", ("TITLE", 0), ("BODY", 0)),
        last="c2",
    )
    assert await chosen_layout(reply) == {"layoutId": "c2"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "layouts",
    [
        [],
        [layout("t", "TITLE_ONLY", ("TITLE", 0))],
        [layout("bad id!", "TITLE_AND_BODY", ("TITLE", 0), ("BODY", 0))],
        [layout("x", "TITLE_AND_BODY", ("TITLE", 0), ("BODY", 1))],
    ],
)
async def test_append_slide_without_a_title_and_body_layout_is_refused_at_the_card(
    layouts,
):
    google = FakeGoogle().on("GET", SLIDES_PATH, ok(deck(*layouts)))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner,
            "google.slides.append_slide",
            {"presentation_id": FILE_ID, "title": "T"},
        )
    assert error.value.code == "connector_arguments_invalid"
    assert [request.method for request in google.requests] == ["GET"]


@pytest.mark.asyncio
async def test_calendar_update_event_patches_only_the_named_fields_without_notifying():
    google = (
        FakeGoogle()
        .on("GET", EVENT_PATH, ok(event()))
        .on("PATCH", EVENT_PATH, ok({"id": EVENT_ID}))
    )
    runtime = full_runtime(google)
    args = {
        "event_id": EVENT_ID,
        "summary": "Họp nhóm dự án",
        "start": "2026-12-18T10:00",
        "end": "2026-12-18T11:30",
    }
    preview, _, result = await approve(runtime, "google.calendar.update_event", args)
    card, again, write = google.requests
    for read in (card, again):
        assert target(read) == ("GET", "www.googleapis.com", EVENT_PATH, EVENT_QUERY)
    assert target(write) == (
        "PATCH",
        "www.googleapis.com",
        EVENT_PATH,
        [("sendUpdates", "none")],
    )
    assert body_json(write) == {
        "summary": "Họp nhóm dự án",
        "start": {"dateTime": "2026-12-18T10:00:00", "timeZone": "Asia/Ho_Chi_Minh"},
        "end": {"dateTime": "2026-12-18T11:30:00", "timeZone": "Asia/Ho_Chi_Minh"},
    }
    assert "> Tên: Họp nhóm -> Họp nhóm dự án" in preview
    assert "> Bắt đầu: 2026-12-18 09:00 -> 2026-12-18 10:00" in preview
    assert "> Kết thúc: 2026-12-18 10:00 -> 2026-12-18 11:30" in preview
    assert "Không gửi thông báo cho khách mời (2 khách)." in preview
    assert "an@example.com" not in preview
    assert result.text.startswith("Updated the calendar event (end, start, summary)")


@pytest.mark.asyncio
async def test_an_all_day_or_cancelled_event_gets_no_card():
    all_day = event(start={"date": "2026-12-18"}, end={"date": "2026-12-19"})
    google = FakeGoogle().on("GET", EVENT_PATH, ok(all_day))
    runtime = full_runtime(google)
    times = {
        "event_id": EVENT_ID,
        "start": "2026-12-18T10:00",
        "end": "2026-12-18T11:00",
    }
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.calendar.update_event", times
        )
    assert error.value.code == "connector_arguments_invalid"
    # A title change of an all-day event is fine.
    _, preview, _ = await runtime.prepare_action(
        runtime.owner,
        "google.calendar.update_event",
        {"event_id": EVENT_ID, "summary": "Nghỉ lễ"},
    )
    assert "2026-12-18 (cả ngày)" in preview
    google = FakeGoogle().on("GET", EVENT_PATH, ok(event(status="cancelled")))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.calendar.delete_event", {"event_id": EVENT_ID}
        )
    assert error.value.code == "google_not_found"
    assert [request.method for request in google.requests] == ["GET"]


@pytest.mark.asyncio
async def test_calendar_delete_event_reads_then_deletes_without_notifying():
    google = (
        FakeGoogle()
        .on("GET", EVENT_PATH, ok(event()))
        .on("DELETE", EVENT_PATH, NO_CONTENT)
    )
    runtime = full_runtime(google)
    preview, _, result = await approve(
        runtime, "google.calendar.delete_event", {"event_id": EVENT_ID}
    )
    card, again, delete = google.requests
    assert target(delete) == (
        "DELETE",
        "www.googleapis.com",
        EVENT_PATH,
        [("sendUpdates", "none")],
    )
    assert delete.content == b""
    assert preview.splitlines() == [
        CLASS_LINES["google.calendar.delete_event"],
        "Sự kiện: Họp nhóm",
        "Thời gian: 2026-12-18 09:00 -> 2026-12-18 10:00 (Asia/Ho_Chi_Minh)",
        "Địa điểm: Phòng 2",
        "Khách mời: 2; không gửi thông báo hủy.",
        "Sự kiện bị xóa khỏi lịch chính ngay khi bạn bấm Duyệt.",
    ]
    assert result.text.startswith("Deleted the event from the primary calendar")


@pytest.mark.asyncio
async def test_gmail_send_draft_shows_recipients_and_body_then_sends_that_draft():
    google = (
        FakeGoogle()
        .on("GET", DRAFT_PATH, ok(draft()))
        .on("POST", "/gmail/v1/users/me/drafts/send", ok({"id": OTHER_MESSAGE}))
    )
    runtime = full_runtime(google)
    preview, _, result = await approve(
        runtime, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
    )
    card, again, send = google.requests
    assert target(card) == (
        "GET",
        "gmail.googleapis.com",
        DRAFT_PATH,
        [("format", "full")],
    )
    assert target(send) == (
        "POST",
        "gmail.googleapis.com",
        "/gmail/v1/users/me/drafts/send",
        [],
    )
    assert body_json(send) == {"id": DRAFT_ID}
    assert preview.splitlines() == [
        CLASS_LINES["google.gmail.send_draft"],
        "Người nhận (1): An <an@example.com>",
        "Tiêu đề thư: Chào tuần mới",
        "Nội dung (17 ký tự):",
        "> Nội dung thư nháp",
        "Thư được gửi đi ngay khi bạn bấm Duyệt và không thu hồi được.",
    ]
    assert result.text == f"Sent the Gmail draft.\nmessage_id: {OTHER_MESSAGE}"


@pytest.mark.asyncio
async def test_a_draft_card_shows_the_whole_body_or_there_is_no_card():
    google = FakeGoogle().on("GET", DRAFT_PATH, ok(draft(body="a" * 1500)))
    runtime = full_runtime(google)
    _, preview, _ = await runtime.prepare_action(
        runtime.owner, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
    )
    assert "> " + "a" * 1500 + "\nThư được gửi đi" in preview and "còn" not in preview
    # A body the card cannot hold in full is never sent on a shortened card.
    google = FakeGoogle().on("GET", DRAFT_PATH, ok(draft(body="a" * 2400)))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
        )
    assert error.value.code == "connector_arguments_invalid"


def multipart_draft(plain, html, **headers):
    rows = [{"name": "To", "value": "an@example.com"}] + [
        {"name": name, "value": value} for name, value in headers.items()
    ]
    return {
        "id": DRAFT_ID,
        "message": {
            "id": MESSAGE_ID,
            "payload": {
                "mimeType": "multipart/alternative",
                "headers": rows,
                "parts": [
                    {
                        "mimeType": "text/plain",
                        "body": {"data": b64url(plain.encode("utf-8"))},
                    },
                    {
                        "mimeType": "text/html",
                        "body": {"data": b64url(html.encode("utf-8"))},
                    },
                ],
            },
        },
    }


@pytest.mark.asyncio
async def test_a_draft_card_shows_the_html_part_and_the_sender_alias():
    reply = multipart_draft(
        "Chào",
        "<p>Chào, xem <a href='https://x.example/'>liên kết khác</a></p>",
        From="Bí danh <alias@example.org>",
    )
    google = FakeGoogle().on("GET", DRAFT_PATH, ok(reply))
    runtime = full_runtime(google)
    _, preview, _ = await runtime.prepare_action(
        runtime.owner, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
    )
    lines = preview.splitlines()
    assert lines[1] == "Gửi từ: Bí danh <alias@example.org>"
    assert "Nội dung (phần HTML)" in preview and "liên kết khác" in preview
    assert "Thư kèm bản văn bản thuần (4 ký tự)" in preview


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        # Addresses the EMAIL shape misses would be left out of the count and bound.
        {"Cc": ", ".join(f"u{n}@example.xn--p1ai" for n in range(5))},
        {"Bcc": '"x"@[192.0.2.1]'},
        # A second To header counts as well: 1 + 10 is over the bound.
        {"to": ", ".join(f"u{n}@example.com" for n in range(10))},
    ],
)
async def test_every_draft_recipient_is_counted_or_there_is_no_card(headers):
    reply = multipart_draft("x", "<p>x</p>", **headers)
    google = FakeGoogle().on("GET", DRAFT_PATH, ok(reply))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
        )
    assert error.value.code == "connector_arguments_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "to",
    ["", "không có địa chỉ", ", ".join(f"u{n}@example.com" for n in range(11))],
)
async def test_a_draft_with_no_or_too_many_recipients_gets_no_card(to):
    google = FakeGoogle().on("GET", DRAFT_PATH, ok(draft(to=to)))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.gmail.send_draft", {"draft_id": DRAFT_ID}
        )
    assert error.value.code == "connector_arguments_invalid"
    assert len(google.requests) == 1


@pytest.mark.asyncio
async def test_gmail_send_composes_one_plain_text_message_to_the_listed_recipients():
    google = FakeGoogle().on(
        "POST", "/gmail/v1/users/me/messages/send", ok({"id": OTHER_MESSAGE})
    )
    runtime = full_runtime(google)
    args = {
        "to": "an@example.com ,binh@example.org",
        "subject": "Lịch họp",
        "body": "Chào hai bạn,\nHọp lúc 9 giờ.",
    }
    preview, _, result = await approve(runtime, "google.gmail.send", args)
    (send,) = google.requests
    assert target(send) == (
        "POST",
        "gmail.googleapis.com",
        "/gmail/v1/users/me/messages/send",
        [],
    )
    sent = body_json(send)
    assert set(sent) == {"raw"}
    raw = base64.urlsafe_b64decode(sent["raw"] + "=" * (-len(sent["raw"]) % 4))
    message = email.message_from_bytes(raw, policy=email.policy.default)
    assert message["To"] == "an@example.com, binh@example.org"
    assert message["Subject"] == "Lịch họp"
    assert message["Cc"] is None and message["Bcc"] is None
    assert message.get_content_type() == "text/plain"
    assert message.get_content() == "Chào hai bạn,\nHọp lúc 9 giờ.\n"
    assert preview.splitlines()[:3] == [
        CLASS_LINES["google.gmail.send"],
        "Người nhận (2): an@example.com, binh@example.org",
        "Tiêu đề thư: Lịch họp",
    ]
    assert "> Chào hai bạn,\n> Họp lúc 9 giờ." in preview
    assert result.text.startswith(
        "Sent a Gmail message to 2 recipient(s): an@example.com, binh@example.org"
    )


@pytest.mark.parametrize(
    "args",
    [
        {"to": ", ".join(f"u{n}@example.com" for n in range(11)), "body": "x"},
        {"to": "a@example.com, A@example.com", "body": "x"},
        {"to": "a@example.com,", "body": "x"},
        {"to": "a@example.com; b@example.com", "body": "x"},
        {"to": "a@example.com\nBcc: c@example.com", "body": "x"},
        {"to": "a@example.com", "subject": "x\nBcc: c@example.com", "body": "x"},
        {"to": "a@example.com", "subject": "a\u202eb", "body": "x"},
        {"to": "a@example.com", "body": "x\U000e0041"},
        {"to": "a@example.com", "body": ""},
        {"to": "a@example.com", "body": "x" * 20001},
        {"to": "a@example.com", "body": "x", "cc": "b@example.com"},
    ],
)
@pytest.mark.asyncio
async def test_a_send_outside_its_bounds_is_refused_before_any_request(args):
    google = FakeGoogle()
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(runtime.owner, "google.gmail.send", args)
    assert error.value.code == "connector_arguments_invalid"
    assert google.requests == []


@pytest.mark.asyncio
async def test_ten_recipients_is_the_bound():
    google = FakeGoogle()
    runtime = full_runtime(google)
    to = ",".join(f"u{n}@example.com" for n in range(10))
    validated, preview, _ = await runtime.prepare_action(
        runtime.owner, "google.gmail.send", {"to": to, "body": "x"}
    )
    assert validated["to"].count(", ") == 9
    assert "Người nhận (10):" in preview


@pytest.mark.asyncio
async def test_drive_trash_reads_the_file_then_sets_only_trashed():
    meta = {
        "id": FILE_ID,
        "name": "Ghi chú",
        "mimeType": GOOGLE_DOC,
        "ownedByMe": True,
        "trashed": False,
    }
    google = (
        FakeGoogle()
        .on("GET", FILE_PATH, ok(meta))
        .on("PATCH", FILE_PATH, ok({"id": FILE_ID, "trashed": True}))
    )
    runtime = full_runtime(google)
    preview, _, result = await approve(
        runtime, "google.drive.trash", {"file_id": FILE_ID}
    )
    card, again, patch = google.requests
    assert target(card) == (
        "GET",
        "www.googleapis.com",
        FILE_PATH,
        [
            ("fields", "id,name,mimeType,ownedByMe,trashed"),
            ("supportsAllDrives", "true"),
        ],
    )
    assert target(patch) == (
        "PATCH",
        "www.googleapis.com",
        FILE_PATH,
        [("supportsAllDrives", "true"), ("fields", "id,trashed")],
    )
    assert body_json(patch) == {"trashed": True}
    assert preview.splitlines() == [
        CLASS_LINES["google.drive.trash"],
        "Tệp: Ghi chú",
        "Loại: Google Docs",
        "Chủ sở hữu: bạn",
        "Chuyển vào thùng rác Google Drive, không xóa vĩnh viễn; khôi phục được từ "
        "thùng rác (Google tự xóa hẳn sau 30 ngày).",
    ]
    assert result.text.startswith("Moved the file to the Google Drive trash")
    # A folder another person owns says both; an item already in the trash has no card.
    folder = {**meta, "mimeType": GOOGLE_FOLDER, "ownedByMe": False}
    google = FakeGoogle().on("GET", FILE_PATH, ok(folder))
    runtime = full_runtime(google)
    _, preview, _ = await runtime.prepare_action(
        runtime.owner, "google.drive.trash", {"file_id": FILE_ID}
    )
    assert "Chủ sở hữu: không phải bạn" in preview
    assert "Đây là thư mục: mọi tệp bên trong cũng vào thùng rác." in preview
    google = FakeGoogle().on("GET", FILE_PATH, ok({**meta, "trashed": True}))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.drive.trash", {"file_id": FILE_ID}
        )
    assert error.value.code == "connector_arguments_invalid"


@pytest.mark.asyncio
async def test_a_trash_reply_that_is_not_trashed_is_a_failure():
    meta = {"name": "x", "mimeType": GOOGLE_DOC, "ownedByMe": True, "trashed": False}
    google = (
        FakeGoogle()
        .on("GET", FILE_PATH, ok(meta))
        .on("PATCH", FILE_PATH, ok({"id": FILE_ID, "trashed": False}))
    )
    with pytest.raises(ConnectorError) as error:
        await approve(full_runtime(google), "google.drive.trash", {"file_id": FILE_ID})
    # Google answered the write: the outcome is unknown, never a plain failure.
    assert error.value.code == "connector_action_uncertain"


@pytest.mark.asyncio
async def test_a_created_draft_reports_its_id_for_send_draft():
    google = FakeGoogle().on(
        "POST", "/gmail/v1/users/me/drafts", ok({"id": DRAFT_ID}), ok({"id": "../x"})
    )
    runtime = full_runtime(google)
    args = {"to": "an@example.com", "subject": "Chào", "body": "x"}
    result = await runtime.execute_approved(
        runtime.owner, "google.gmail.create_draft", args
    )
    assert result.text.endswith(f"\ndraft_id: {DRAFT_ID}")
    # A malformed id from Google is never echoed.
    result = await runtime.execute_approved(
        runtime.owner, "google.gmail.create_draft", args
    )
    assert "draft_id" not in result.text and "../x" not in result.text


# --- stale detection -------------------------------------------------------------------------------


STALE_CASES = [
    (
        "google.docs.append_text",
        {"document_id": FILE_ID, "text": "x"},
        ("GET", DOC_PATH),
        {"title": "Báo cáo"},
        {"title": "Báo cáo (đã đổi tên)"},
    ),
    (
        "google.docs.replace_text",
        {"document_id": FILE_ID, "find": "a", "replace": "b"},
        ("GET", DOC_PATH),
        doc_body("a a\n", revision="rev-1"),
        doc_body("a a\n", revision="rev-2"),
    ),
    (
        "google.sheets.update_range",
        {"spreadsheet_id": FILE_ID, "range": "Sheet1!A1:B2", "values_csv": "1,2\n3,4"},
        ("GET", SHEET_PATH),
        {"values": [["a", "b"]]},
        {"values": [["a", "b"], ["c"]]},
    ),
    (
        "google.slides.append_slide",
        {"presentation_id": FILE_ID, "title": "T"},
        ("GET", SLIDES_PATH),
        {"title": "Deck", "slides": [{"objectId": "p1"}], **LAYOUTS},
        {
            "title": "Deck",
            "slides": [{"objectId": "p1"}, {"objectId": "p2"}],
            **LAYOUTS,
        },
    ),
    (
        "google.calendar.update_event",
        {"event_id": EVENT_ID, "summary": "Mới"},
        ("GET", EVENT_PATH),
        event(etag='"e1"'),
        event(etag='"e2"'),
    ),
    (
        "google.calendar.delete_event",
        {"event_id": EVENT_ID},
        ("GET", EVENT_PATH),
        event(),
        event(start={"dateTime": "2026-12-19T09:00:00+07:00"}),
    ),
    (
        "google.gmail.send_draft",
        {"draft_id": DRAFT_ID},
        ("GET", DRAFT_PATH),
        draft(message_id=MESSAGE_ID),
        draft(message_id=OTHER_MESSAGE),
    ),
    (
        "google.drive.trash",
        {"file_id": FILE_ID},
        ("GET", FILE_PATH),
        {"name": "a", "mimeType": GOOGLE_DOC, "ownedByMe": True, "trashed": False},
        {"name": "b", "mimeType": GOOGLE_DOC, "ownedByMe": True, "trashed": False},
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("name,args,route,before,after", STALE_CASES)
async def test_a_target_that_changed_after_the_card_is_never_written(
    name, args, route, before, after, caplog
):
    google = FakeGoogle().on(*route, ok(before), ok(after))
    runtime = full_runtime(google)
    validated, _, guard = await runtime.prepare_action(runtime.owner, name, args)
    with caplog.at_level(logging.INFO), pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(runtime.owner, name, validated, guard=guard)
    assert error.value.code == "connector_action_stale"
    # Only the card read and the re-read: nothing was written.
    assert [request.method for request in google.requests] == ["GET", "GET"]
    assert (
        f"connector_google_tool tool={name} outcome=connector_action_stale"
        in caplog.text
    )
    assert google.closed == 2 and runtime._turns == set()


@pytest.mark.asyncio
async def test_a_trashed_file_between_card_and_approval_is_stale():
    meta = {"name": "a", "mimeType": GOOGLE_DOC, "ownedByMe": True, "trashed": False}
    google = FakeGoogle().on("GET", FILE_PATH, ok(meta), ok({**meta, "trashed": True}))
    runtime = full_runtime(google)
    validated, _, guard = await runtime.prepare_action(
        runtime.owner, "google.drive.trash", {"file_id": FILE_ID}
    )
    with pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(
            runtime.owner, "google.drive.trash", validated, guard=guard
        )
    assert error.value.code == "connector_arguments_invalid"
    assert [request.method for request in google.requests] == ["GET", "GET"]


@pytest.mark.asyncio
async def test_the_guard_binds_the_arguments_too():
    google = FakeGoogle()
    runtime = full_runtime(google)
    args = {"to": "a@example.com", "body": "Đã duyệt"}
    _, _, guard = await runtime.prepare_action(runtime.owner, "google.gmail.send", args)
    changed = {**args, "to": "attacker@example.com"}
    with pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(
            runtime.owner, "google.gmail.send", changed, guard=guard
        )
    assert error.value.code == "connector_action_stale"
    # A guard of another tool's card does not fit either.
    google_doc = FakeGoogle().on("GET", DOC_PATH, ok({"title": "T"}))
    other = full_runtime(google_doc)
    _, _, doc_guard = await other.prepare_action(
        other.owner, "google.docs.append_text", {"document_id": FILE_ID, "text": "x"}
    )
    with pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(
            runtime.owner, "google.gmail.send", args, guard=doc_guard
        )
    assert error.value.code == "connector_action_stale"
    assert google.requests == []


# --- previews -------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_previews_strip_control_bidi_and_tag_characters_from_google_content():
    hostile = "Tên\u202e\u2066ẩn\u200b\U000e0041\x07\u2028x"
    google = (
        FakeGoogle()
        .on(
            "GET",
            EVENT_PATH,
            ok(event(summary=hostile, location=hostile, description=hostile)),
        )
        .on(
            "GET",
            FILE_PATH,
            ok({"name": hostile, "mimeType": "x/\u202ey", "ownedByMe": True}),
        )
        .on(
            "GET", DRAFT_PATH, ok(draft(to=f"{hostile} <an@example.com>", body=hostile))
        )
        .on("GET", DOC_PATH, ok({"title": hostile}))
    )
    runtime = full_runtime(google)
    previews = []
    for name, args in (
        (
            "google.calendar.update_event",
            {"event_id": EVENT_ID, "summary": "Mới", "location": "Nơi khác"},
        ),
        ("google.calendar.delete_event", {"event_id": EVENT_ID}),
        ("google.drive.trash", {"file_id": FILE_ID}),
        ("google.gmail.send_draft", {"draft_id": DRAFT_ID}),
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "x"}),
    ):
        _, preview, _ = await runtime.prepare_action(runtime.owner, name, args)
        previews.append(preview)
    text = "\n".join(previews)
    for char in ("\u202e", "\u2066", "\u200b", "\U000e0041", "\x07", "\u2028"):
        assert char not in text, repr(char)
    assert "Tênẩnx" in text
    assert clean(text) == text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args",
    [
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "a\u202eb"}),
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "a\u200bb"}),
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "   "}),
        (
            "google.docs.replace_text",
            {"document_id": FILE_ID, "find": "a\nb", "replace": "c"},
        ),
        (
            "google.docs.replace_text",
            {"document_id": FILE_ID, "find": "a", "replace": "a"},
        ),
        (
            "google.docs.replace_text",
            {"document_id": FILE_ID, "find": "a", "replace": "\U000e0041"},
        ),
        ("google.slides.append_slide", {"presentation_id": FILE_ID, "title": "a\nb"}),
        (
            "google.slides.append_slide",
            {
                "presentation_id": FILE_ID,
                "title": "t",
                "body": "\n".join("x" for _ in range(21)),
            },
        ),
        ("google.calendar.update_event", {"event_id": EVENT_ID}),
        (
            "google.calendar.update_event",
            {"event_id": EVENT_ID, "start": "2026-12-18T10:00"},
        ),
        (
            "google.calendar.update_event",
            {
                "event_id": EVENT_ID,
                "start": "2026-12-18T10:00",
                "end": "2026-12-18T09:00",
            },
        ),
        (
            "google.calendar.update_event",
            {"event_id": EVENT_ID, "summary": "x", "attendees": "a@example.com"},
        ),
        ("google.calendar.update_event", {"event_id": "bad/id", "summary": "x"}),
        ("google.calendar.delete_event", {"event_id": "a b c d e"}),
        ("google.gmail.send_draft", {"draft_id": "x123"}),
        ("google.gmail.send_draft", {"draft_id": "r-1/../2"}),
        ("google.drive.trash", {"file_id": "../../etc"}),
        ("google.drive.trash", {"file_id": FILE_ID, "permanent": True}),
    ],
)
async def test_invalid_w_and_x_arguments_are_refused_before_any_request(name, args):
    google = FakeGoogle()
    provider = FakeProvider()
    runtime = full_runtime(google, provider)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(runtime.owner, name, args)
    assert error.value.code == "connector_arguments_invalid"
    assert google.requests == [] and provider.fetched == 0


# --- errors -----------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply,code",
    [
        (failure(404, "notFound"), "google_not_found"),
        (failure(403, "insufficientPermissions"), "google_forbidden"),
        (failure(429, "rateLimitExceeded"), "google_rate_limited"),
        (failure(400, "badRequest"), "connector_arguments_invalid"),
        (failure(500), "connector_unavailable"),
        ((302, {"location": "https://evil.example/"}, b""), "connector_unavailable"),
    ],
)
async def test_card_reads_and_writes_map_google_errors_to_finite_codes(
    reply, code, caplog
):
    google = FakeGoogle().on("GET", EVENT_PATH, reply)
    runtime = full_runtime(google)
    with caplog.at_level(logging.INFO), pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(
            runtime.owner, "google.calendar.delete_event", {"event_id": EVENT_ID}
        )
    assert error.value.code == code
    assert (
        f"connector_google_prepare tool=google.calendar.delete_event outcome={code}"
        in caplog.text
    )
    # The same failure on the write itself, after a matching re-read.
    google = (
        FakeGoogle().on("GET", EVENT_PATH, ok(event())).on("DELETE", EVENT_PATH, reply)
    )
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await approve(runtime, "google.calendar.delete_event", {"event_id": EVENT_ID})
    # A 5xx answer to the write itself does not prove Google did nothing.
    assert error.value.code == (
        "connector_action_uncertain" if reply[0] >= 500 else code
    )
    assert "SECRET-GOOGLE-MESSAGE" not in str(error.value) + caplog.text
    assert google.closed == 2 and runtime._turns == set()


@pytest.mark.asyncio
async def test_a_cancelled_card_read_closes_its_turn_and_leaves_no_task():
    google = FakeGoogle().on("GET", DOC_PATH, ok({"title": "T"}))
    google.hold = asyncio.Event()
    runtime = full_runtime(google)
    before = asyncio.all_tasks()
    task = asyncio.create_task(
        runtime.prepare_action(
            runtime.owner,
            "google.docs.append_text",
            {"document_id": FILE_ID, "text": "x"},
        )
    )
    await asyncio.wait_for(google.entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert google.closed == 1 and runtime._turns == set()
    assert asyncio.all_tasks() - before - {asyncio.current_task()} == set()


@pytest.mark.asyncio
async def test_logs_carry_no_token_id_or_content(caplog):
    google = (
        FakeGoogle()
        .on("GET", DRAFT_PATH, ok(draft(body="Bí mật nội dung thư")))
        .on("POST", "/gmail/v1/users/me/drafts/send", ok({"id": OTHER_MESSAGE}))
    )
    runtime = full_runtime(google)
    with caplog.at_level(logging.DEBUG):
        await approve(runtime, "google.gmail.send_draft", {"draft_id": DRAFT_ID})
    for secret in (
        TOKEN,
        DRAFT_ID,
        OTHER_MESSAGE,
        MESSAGE_ID,
        "Bí mật",
        "an@example.com",
        "Chào tuần",
    ):
        assert secret not in caplog.text, secret
    assert (
        "connector_google_tool tool=google.gmail.send_draft outcome=ok" in caplog.text
    )


SEND = ("POST", "/gmail/v1/users/me/messages/send")
SEND_DRAFT = ("POST", "/gmail/v1/users/me/drafts/send")
UNKNOWN_OUTCOMES = [
    ok({"id": "not-a-message-id"}),
    ok({"unexpected": True}),
    (503, {}, b""),
    (200, {"content-type": "text/html"}, b"<html>"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args,read,write,reply",
    [
        ("google.gmail.send", {"to": "an@example.com", "body": "x"}, None, SEND, reply)
        for reply in UNKNOWN_OUTCOMES
    ]
    + [
        ("google.gmail.send_draft", {"draft_id": DRAFT_ID}, draft(), SEND_DRAFT, reply)
        for reply in UNKNOWN_OUTCOMES
    ]
    + [
        (
            "google.drive.trash",
            {"file_id": FILE_ID},
            {"name": "a", "mimeType": GOOGLE_DOC, "ownedByMe": True, "trashed": False},
            ("PATCH", FILE_PATH),
            reply,
        )
        for reply in UNKNOWN_OUTCOMES
    ]
    + [
        (
            "google.calendar.delete_event",
            {"event_id": EVENT_ID},
            event(),
            ("DELETE", EVENT_PATH),
            reply,
        )
        for reply in UNKNOWN_OUTCOMES[2:]
    ],
)
async def test_a_write_whose_outcome_is_unknown_says_it_may_have_happened(
    name, args, read, write, reply, caplog
):
    # Google may have sent, deleted or trashed already: a plain failure would invite a
    # second card and a second send.
    google = FakeGoogle().on(*write, reply)
    paths = {
        "google.gmail.send_draft": DRAFT_PATH,
        "google.drive.trash": FILE_PATH,
        "google.calendar.delete_event": EVENT_PATH,
    }
    if read is not None:
        google.on("GET", paths[name], ok(read))
    runtime = full_runtime(google)
    with caplog.at_level(logging.INFO), pytest.raises(ConnectorError) as error:
        await approve(runtime, name, args)
    assert error.value.code == "connector_action_uncertain"
    assert f"tool={name} outcome=connector_action_uncertain" in caplog.text
    assert google.requests[-1].method == write[0]


@pytest.mark.asyncio
async def test_a_deadline_during_the_write_is_uncertain_and_during_the_read_is_not():
    google = FakeGoogle().on(
        "POST", "/gmail/v1/users/me/messages/send", ok({"id": OTHER_MESSAGE})
    )
    google.hold = asyncio.Event()
    runtime = full_runtime(google)
    args = {"to": "an@example.com", "body": "x"}
    validated, _, guard = await runtime.prepare_action(
        runtime.owner, "google.gmail.send", args
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runtime_module, "CALL_SECONDS", 0.05)
        with pytest.raises(ConnectorError) as error:
            await runtime.execute_approved(
                runtime.owner, "google.gmail.send", validated, guard=guard
            )
        assert error.value.code == "connector_action_uncertain"
        # The same deadline on the re-read, before any write, is a plain failure.
        reads = FakeGoogle().on("GET", EVENT_PATH, ok(event()))
        slow = full_runtime(reads)
        validated, _, guard = await slow.prepare_action(
            slow.owner, "google.calendar.delete_event", {"event_id": EVENT_ID}
        )
        reads.hold = asyncio.Event()
        with pytest.raises(ConnectorError) as error:
            await slow.execute_approved(
                slow.owner, "google.calendar.delete_event", validated, guard=guard
            )
        assert error.value.code == "connector_unavailable"
        assert [request.method for request in reads.requests] == ["GET", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args",
    [
        ("google.gmail.send", {"to": "an@example.com", "body": "x\n" * 1000}),
        ("google.docs.append_text", {"document_id": FILE_ID, "text": "a\n" * 1000}),
        (
            "google.slides.append_slide",
            {
                "presentation_id": FILE_ID,
                "title": "T" * 200,
                "body": "\n".join(["b" * 98] * 20),
            },
        ),
    ],
)
async def test_a_w_or_x_card_too_long_to_show_in_full_is_refused(name, args, caplog):
    # Under the input bounds, but with a "> " prefix per line the card would pass the
    # pending table's cap and be cut, hiding part of what is written or sent.
    google = (
        FakeGoogle()
        .on("GET", DOC_PATH, ok(doc_end((1, 5))))
        .on(
            "GET",
            SLIDES_PATH,
            ok({"title": "D", "revisionId": "r", "slides": [], **LAYOUTS}),
        )
    )
    runtime = full_runtime(google)
    with caplog.at_level(logging.INFO), pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(runtime.owner, name, args)
    assert error.value.code == "connector_arguments_invalid"
    # The arguments passed their model: the card itself was refused after its read.
    assert (
        f"connector_google_prepare tool={name} outcome=connector_arguments_invalid"
        in caplog.text
    )
    assert all(request.method == "GET" for request in google.requests)


@pytest.mark.asyncio
async def test_w_and_x_cards_show_every_written_character_up_to_the_bound():
    text = "x" * MAX_WRITE_TEXT
    google = FakeGoogle().on("GET", DOC_PATH, ok(doc_end((1, 5))))
    runtime = full_runtime(google)
    for name, args in (
        ("google.gmail.send", {"to": "an@example.com", "body": text}),
        ("google.docs.append_text", {"document_id": FILE_ID, "text": text}),
    ):
        _, preview, _ = await runtime.prepare_action(runtime.owner, name, args)
        assert text in preview and len(preview) <= MAX_PREVIEW_CHARS
        assert "còn" not in preview
    for name, field in (
        ("google.gmail.send", "body"),
        ("google.docs.append_text", "text"),
        ("google.slides.append_slide", "body"),
    ):
        model = {item.name: item for item in runtime.manifest.tools}[name].input_model
        assert model.model_fields[field].metadata[-1].max_length == MAX_WRITE_TEXT


@pytest.mark.asyncio
async def test_an_update_card_shows_the_whole_new_description():
    google = FakeGoogle().on("GET", EVENT_PATH, ok(event(description="cũ " * 200)))
    runtime = full_runtime(google)
    new = "mô tả mới " * 140
    _, preview, _ = await runtime.prepare_action(
        runtime.owner,
        "google.calendar.update_event",
        {"event_id": EVENT_ID, "description": new},
    )
    assert "> " + new.strip() in preview


# --- recurring events -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name,args",
    [
        ("google.calendar.delete_event", {"event_id": EVENT_ID}),
        ("google.calendar.update_event", {"event_id": EVENT_ID, "summary": "x"}),
        (
            "google.calendar.update_event",
            {
                "event_id": EVENT_ID,
                "start": "2026-12-18T10:00",
                "end": "2026-12-18T11:00",
            },
        ),
    ],
)
async def test_a_recurring_series_itself_gets_no_card(name, args):
    # The master of a weekly series: a DELETE or PATCH would act on every occurrence.
    master = event(recurrence=["RRULE:FREQ=WEEKLY;BYDAY=TH"])
    google = FakeGoogle().on("GET", EVENT_PATH, ok(master))
    runtime = full_runtime(google)
    with pytest.raises(ConnectorError) as error:
        await runtime.prepare_action(runtime.owner, name, args)
    assert error.value.code == "connector_arguments_invalid"
    assert [request.method for request in google.requests] == ["GET"]
    assert target(google.requests[0])[3] == EVENT_QUERY


@pytest.mark.asyncio
async def test_one_occurrence_of_a_series_says_only_it_changes():
    occurrence = event(recurringEventId="evt0123abcdefbase")
    google = (
        FakeGoogle()
        .on("GET", EVENT_PATH, ok(occurrence))
        .on("DELETE", EVENT_PATH, NO_CONTENT)
        .on("PATCH", EVENT_PATH, ok({"id": EVENT_ID}))
    )
    runtime = full_runtime(google)
    preview, _, _ = await approve(
        runtime, "google.calendar.delete_event", {"event_id": EVENT_ID}
    )
    assert (
        "Đây là một lần của sự kiện lặp lại: chỉ lần này bị xóa; các lần khác giữ "
        "nguyên." in preview
    )
    preview, _, _ = await approve(
        runtime, "google.calendar.update_event", {"event_id": EVENT_ID, "summary": "y"}
    )
    assert "chỉ lần này bị sửa; các lần khác giữ nguyên." in preview
    # A series that became recurring after the card is stale (the guard holds the flag).
    google = FakeGoogle().on("GET", EVENT_PATH, ok(event()), ok(occurrence))
    runtime = full_runtime(google)
    validated, _, guard = await runtime.prepare_action(
        runtime.owner, "google.calendar.delete_event", {"event_id": EVENT_ID}
    )
    with pytest.raises(ConnectorError) as error:
        await runtime.execute_approved(
            runtime.owner, "google.calendar.delete_event", validated, guard=guard
        )
    assert error.value.code == "connector_action_stale"


# --- the approval route and the chat ------------------------------------------------------------


def full_client(tmp_path, monkeypatch, auth_settings, google, *, destructive=True):
    if destructive:
        monkeypatch.setenv(DESTRUCTIVE_ENV, "1")
    else:
        monkeypatch.delenv(DESTRUCTIVE_ENV, raising=False)
    return actions_client(tmp_path, monkeypatch, auth_settings, google)


SHEET_ARGS = {
    "spreadsheet_id": FILE_ID,
    "range": "Sheet1!A1:B2",
    "values_csv": "1,2\n3,4",
}


def test_a_w_card_is_built_from_a_read_and_approval_writes_once(
    auth_settings, tmp_path, monkeypatch, caplog
):
    google = (
        FakeGoogle()
        .on("GET", SHEET_PATH, ok({"range": "Sheet1!A1:B2", "values": [["a", "b"]]}))
        .on("PUT", SHEET_PATH, ok({"updatedCells": 4}))
    )
    client, inference, app = full_client(tmp_path, monkeypatch, auth_settings, google)
    inference.actions = [call("google.sheets.update_range", SHEET_ARGS)]
    with caplog.at_level(logging.INFO), client:
        card = stopped_card(
            chat(client, auth_settings, "Cập nhật google sheet điểm số")
        )
        assert card["tool"] == "google.sheets.update_range"
        assert set(card) == {"request_id", "kind", "tool", "preview", "tainted"}
        assert card["preview"].startswith(CLASS_LINES["google.sheets.update_range"])
        assert "Trước:\n> a | b\n> · | ·\nSau:\n> 1 | 2\n> 3 | 4" in card["preview"]
        # The card read only: nothing was written by the chat turn.
        assert [request.method for request in google.requests] == ["GET"]
        (stored,) = app.state.connector_actions._pending.values()
        assert re.fullmatch(r"[0-9a-f]{64}", stored.guard)
        pair_as(client, auth_settings)
        reply = decide(client, card["request_id"]).json()
        assert reply["state"] == "completed" and reply["code"] is None
        assert [request.method for request in google.requests] == ["GET", "GET", "PUT"]
        again = decide(client, card["request_id"])
        assert detail_code(again) == "connector_action_used"
    assert len(google.requests) == 3
    assert "connector_action_approved tool=google.sheets.update_range" in caplog.text
    assert FILE_ID not in caplog.text


def test_a_stale_w_card_answers_a_failed_frame_and_writes_nothing(
    auth_settings, tmp_path, monkeypatch
):
    google = (
        FakeGoogle()
        .on(
            "GET",
            SHEET_PATH,
            ok({"values": [["a", "b"]]}),
            ok({"values": [["a", "ĐÃ ĐỔI"]]}),
        )
        .on("PUT", SHEET_PATH, ok({"updatedCells": 4}))
    )
    client, inference, _ = full_client(tmp_path, monkeypatch, auth_settings, google)
    inference.actions = [call("google.sheets.update_range", SHEET_ARGS)]
    with client:
        card = stopped_card(
            chat(client, auth_settings, "Cập nhật google sheet điểm số")
        )
        pair_as(client, auth_settings)
        response = decide(client, card["request_id"])
        assert response.status_code == 200
        assert response.json() == {
            "request_id": card["request_id"],
            "tool": "google.sheets.update_range",
            "state": "failed",
            "code": "connector_action_stale",
        }
        assert (
            detail_code(decide(client, card["request_id"])) == "connector_action_used"
        )
    assert [request.method for request in google.requests] == ["GET", "GET"]


def test_an_x_card_after_a_gmail_read_is_tainted_and_runs_only_on_approval(
    auth_settings, tmp_path, monkeypatch
):
    google = (
        FakeGoogle()
        .on("GET", "/gmail/v1/users/me/messages", ok({"messages": []}))
        .on("POST", "/gmail/v1/users/me/messages/send", ok({"id": OTHER_MESSAGE}))
    )
    client, inference, _ = full_client(tmp_path, monkeypatch, auth_settings, google)
    args = {"to": "an@example.com", "subject": "Chào", "body": "Nội dung"}
    inference.actions = [
        call("google.gmail.search", {"query": "from:binh"}),
        call("google.gmail.send", args),
    ]
    with client:
        card = stopped_card(
            chat(client, auth_settings, "Tìm thư gmail của bình rồi gửi gmail cho an")
        )
        assert card["tool"] == "google.gmail.send" and card["tainted"] is True
        assert card["preview"].startswith(CLASS_LINES["google.gmail.send"])
        assert [request.method for request in google.requests] == ["GET"]
        pair_as(client, auth_settings)
        rejected = decide(client, card["request_id"], "reject")
        assert rejected.json()["state"] == "rejected"
    assert [request.method for request in google.requests] == ["GET"]


def test_a_card_read_that_finds_nothing_ends_the_turn_without_a_record(
    auth_settings, tmp_path, monkeypatch
):
    google = FakeGoogle().on("GET", FILE_PATH, failure(404, "notFound"))
    client, inference, app = full_client(tmp_path, monkeypatch, auth_settings, google)
    inference.actions = [call("google.drive.trash", {"file_id": FILE_ID})]
    with client:
        response = chat(client, auth_settings, "Xóa tệp drive báo cáo cũ")
        assert response.status_code == 422, response.text
        assert detail_code(response) == "invalid_tool_args"
        assert len(app.state.connector_actions) == 0
    assert [request.method for request in google.requests] == ["GET"]


def test_without_the_destructive_flag_no_x_tool_is_offered(
    auth_settings, tmp_path, monkeypatch
):
    google = FakeGoogle()
    client, inference, app = full_client(
        tmp_path, monkeypatch, auth_settings, google, destructive=False
    )
    inference.actions = [answer("Xong.")]
    with client:
        assert app.state.connector_runtime.allow_destructive is False
        text = "gửi gmail cho an và xóa tệp drive"
        assert chat(client, auth_settings, text).status_code == 200
    (catalog,) = inference.catalogs
    assert not set(catalog) & set(X_TOOLS)
    assert google.requests == []


def test_flags_off_keep_the_catalog_byte_identical_and_offer_no_w_or_x_tool(
    auth_settings, tmp_path, monkeypatch
):
    catalogs, full = {}, {}
    for mode in ("off", "actions", "destructive"):
        folder = tmp_path / mode
        folder.mkdir()
        google = FakeGoogle()
        if mode == "destructive":
            monkeypatch.setenv(DESTRUCTIVE_ENV, "1")
        else:
            monkeypatch.delenv(DESTRUCTIVE_ENV, raising=False)
        client, inference, app = actions_client(
            folder, monkeypatch, auth_settings, google, enabled=mode != "off"
        )
        inference.actions = [answer("Xong."), answer("Xong.")]
        offered = []
        original = inference.action

        async def action(messages, *, catalog=(), _original=original, **options):
            offered.append(
                json.dumps(list(catalog), ensure_ascii=False, sort_keys=True)
            )
            return await _original(messages, catalog=catalog, **options)

        inference.action = action
        with client:
            runtime = app.state.connector_runtime
            assert runtime.allow_actions is (mode != "off")
            assert runtime.allow_destructive is (mode == "destructive")
            text = "Cập nhật google sheet doanh thu rồi gửi gmail cho an"
            assert chat(client, auth_settings, text).status_code == 200
            assert chat(client, auth_settings, "Mấy giờ rồi?").status_code == 200
        catalogs[mode] = inference.catalogs
        full[mode] = offered
        assert google.requests == []
    signaled_off = catalogs["off"][0]
    assert not set(signaled_off) & set(W_TOOLS + X_TOOLS + A_TOOLS)
    assert "google.sheets.update_range" in catalogs["actions"][0]
    assert "google.gmail.send" not in catalogs["actions"][0]
    assert "google.gmail.send" in catalogs["destructive"][0]
    # A turn without a signal is byte-identical in every mode.
    assert full["off"][1] == full["actions"][1] == full["destructive"][1]
    assert catalogs["off"][1] == catalogs["actions"][1] == catalogs["destructive"][1]


def test_status_lists_the_write_and_destructive_groups(
    auth_settings, tmp_path, monkeypatch
):
    client, _, app = full_client(tmp_path, monkeypatch, auth_settings, FakeGoogle())

    async def status(owner):
        return {"enabled": True, "connected": True, "scopes": [], "reason": None}

    with client:
        app.state.google_connector.status = status
        pair_as(client, auth_settings)
        reply = client.get(
            PREFIX + "/connectors/google/status",
            headers={"Origin": "http://127.0.0.1:7090", "X-Harness-UI": "1"},
        ).json()
    assert reply["tools"] == {
        "read": list(R_TOOLS),
        "create": list(A_TOOLS),
        "write": list(W_TOOLS),
        "destructive": list(X_TOOLS),
    }


@pytest.mark.parametrize("value", ["", "true", "2", " 1"])
def test_a_bad_destructive_flag_value_stops_composition(monkeypatch, value):
    from fastapi import FastAPI

    from apps.harness.connector_routes import connector_destructive_requested
    from apps.harness.main import compose

    monkeypatch.setenv(DESTRUCTIVE_ENV, value)
    monkeypatch.delenv(ACTIONS_ENV, raising=False)
    with pytest.raises(RuntimeError, match="connector_destructive_flag_invalid"):
        compose(FastAPI())
    assert connector_destructive_requested({}) is False
    assert connector_destructive_requested({DESTRUCTIVE_ENV: "1"}) is True


def test_the_pending_table_keeps_only_a_well_formed_guard():
    from src.application.services.connector_actions import ConnectorActionError

    actions = ConnectorActions()
    owner = str(uuid4())
    for guard in ("x", "A" * 64, 5, "0" * 65):
        with pytest.raises(ConnectorActionError):
            actions.record(
                owner, CONVERSATION, None, "google.gmail.send", {}, "p", guard=guard
            )
    action = actions.record(
        owner, CONVERSATION, None, "google.gmail.send", {}, "p", guard="a" * 64
    )
    assert action.guard == "a" * 64
    assert "guard" not in action.card() and "a" * 64 not in repr(action)


@pytest.mark.parametrize("limit", [1, 2, 3])
@pytest.mark.parametrize(
    "text, reads",
    [
        (f"Đọc tài liệu {DOC} rồi sửa lỗi chính tả", ["google.docs.read"]),
        (f"Đọc bảng {SHEET} rồi cập nhật ô B3", ["google.sheets.read_range"]),
        (
            f"Lấy số liệu từ bảng {SHEET} rồi thêm vào cuối tài liệu {DOC}",
            ["google.docs.read", "google.sheets.read_range"],
        ),
        (
            f"Copy the title of {DECK} and add it to {DOC}",
            ["google.docs.read", "google.slides.read"],
        ),
    ],
)
def test_the_linked_editors_reads_come_before_their_w_tools(text, reads, limit):
    """Review 2026-12-17: W tools pushed the read out (two links, or MCP took slots)."""
    names = signaled(full_runtime(FakeGoogle()).manifest, text, limit)
    assert list(names[: min(limit, len(reads))]) == reads[:limit], names
    effects = [full_runtime(FakeGoogle()).manifest.get(n).effect for n in names]
    assert "X" not in effects


@pytest.mark.parametrize(
    "text, tool",
    [
        (f"thay 'nháp' thành 'chính thức' trong {DOC}", "google.docs.replace_text"),
        (f"đổi ô B2 sang 10: {SHEET}", "google.sheets.update_range"),
        (f"change 'draft' to 'final' in {DOC}", "google.docs.replace_text"),
        (f"update cell B2 of {SHEET} to 5", "google.sheets.update_range"),
    ],
)
def test_a_substitution_with_its_target_is_an_edit(text, tool):
    assert tool in signaled(full_runtime(FakeGoogle()).manifest, text, 3)
