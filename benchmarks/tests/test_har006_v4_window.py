from benchmarks.context_har006_v4_window import JsonSink


def test_json_sink(tmp_path):
    sink = JsonSink(tmp_path / "x.jsonl")
    sink.write({"status": "COMPLETE"})
    sink.close()
    assert "COMPLETE" in (tmp_path / "x.jsonl").read_text()
