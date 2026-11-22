from benchmarks.har006_v4_packet import build


def test_packet_fails_closed_without_real_oc(tmp_path):
    root = tmp_path / "data" / "benchmarks" / "har006_v4"
    root.mkdir(parents=True)
    packet = build(repo=".", root=root, a="HEAD", b2="HEAD")
    assert packet["status"] == "BLOCKED"
    assert "oc_check_failed" in packet["blockers"]
