from pathlib import Path
from benchmarks.context_har006_v4_gates import check_spec_ready


def test_spec_gate_accepts_blind_templates():
    spec=check_spec_ready(Path('benchmarks/har006_v4_corpus/spec.json'))
    assert len(spec['literals']) == 33
