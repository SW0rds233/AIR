import pytest

from src.research.acceptance import delivery_gate
from src.research.schemas import ResearchSnapshot


@pytest.mark.parametrize(("sentence", "reports_result"), [
    ("航次内连续在线是条件性假设，尚无中国星网在渔场的实测数据支持。", False),
    ("未获得渔场的实测数据支持该假设。", False),
    ("未取得全国样本，但实测数据支持该港的变化。", True),
])
def test_proposed_experiment_distinguishes_missing_data_from_reported_results(sentence, reports_result):
    snapshot = ResearchSnapshot(project_id="r10", experiment_specs=[
        {"id": "exp", "execution_status": "proposed"}])
    gate = delivery_gate(sentence + "研究边界。" * 50, snapshot)
    assert any("正文不得出现实验结果" in reason for reason in gate.reasons) == reports_result
