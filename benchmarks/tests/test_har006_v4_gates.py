from pathlib import Path
import pytest
from benchmarks.context_har006_v4_gates import check_spec_ready
from benchmarks import context_har006_v4_common as common


def test_spec_gate_fails_without_blind_templates():
    with pytest.raises(common.Refusal) as error:
        check_spec_ready(Path("benchmarks/har006_v4_corpus/spec.json"))
    assert error.value.code == "plan_mismatch"
