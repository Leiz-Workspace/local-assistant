import asyncio
from benchmarks.context_har006_v4_product import drive, schedule


class FakeInference:
    async def complete(self, messages, **options):
        return {"choices": [{"message": {"content": "ok"}}]}, {
            "preset_selected": options["preset"]
        }


def test_product_drive_uses_complete():
    entry = {
        "id": "x",
        "messages": [{"role": "user", "content": "hi"}],
        "contract": "text",
    }
    report, error, result = asyncio.run(drive(FakeInference(), entry))
    assert error is None and result["choices"]


def test_schedule_seed_is_stable():
    rows = schedule([{"id": "x", "case_key": "F/x", "variant": "F", "draws": 1}])
    assert rows == schedule(
        [{"id": "x", "case_key": "F/x", "variant": "F", "draws": 1}]
    )
