import copy

import pytest

from src.verification.z3_adapter import op_check_implication, op_check_satisfiable


def test_fixed_vessel_net_gain_implication_preserves_symbol_mapping():
    arguments = {
        "variables": {key: "Real" for key in (
            "Delta_cn_fishery_net(v)", "r(v)", "cs(v)", "r0(v)", "c0(v)"
        )},
        "premises": [
            "Delta_cn_fishery_net(v) == (r(v) - cs(v)) - (r0(v) - c0(v))",
            "Delta_cn_fishery_net(v) > 0",
        ],
        "conclusion": "r(v) - r0(v) > cs(v) - c0(v)",
    }
    original = copy.deepcopy(arguments)
    result = op_check_implication(arguments)
    assert result.status.value == "passed", result.detail
    assert result.scope == "target"
    assert set(result.values["fixed_point_scalarization"]) == set(arguments["variables"])
    assert result.values["fixed_point_arguments"] == ["v"]
    assert arguments == original


def test_fixed_point_counterexample_uses_original_symbols():
    result = op_check_implication({
        "variables": {"r(v)": "Real", "c(v)": "Real", "_fixed_value_0": "Real"},
        "premises": ["r(v) > c(v)"],
        "conclusion": "r(v) - c(v) > 100",
    })
    assert result.status.value == "failed"
    assert set(result.counterexample) == {"r(v)", "c(v)", "_fixed_value_0"}
    assert result.counterexample["r(v)"] > result.counterexample["c(v)"]


@pytest.mark.parametrize("variables,expression", [
    ({"r(v)": "Real"}, "r(w) > 0"),
    ({"r(v)": "Real", "r(w)": "Real"}, "r(v) == r(w)"),
    ({"r(v)": "Real", "v": "Real"}, "r(v) > v"),
    ({"r(v)": "Real", "r": "Real"}, "r(v) > r"),
    ({"r(v)": "Real"}, "r(v, mode=1) > 0"),
    ({"r(v)": "Real"}, "r(r(v)) > 0"),
    ({"r(v)": "Real"}, "__import__('os').system('echo unsafe') == 0"),
    ({"r(v)": "Real"}, "other(v) > 0"),
    ({"r(v)": "Real"}, "r(v) == _fixed_value_0"),
])
def test_only_explicit_fixed_subject_values_are_supported(variables, expression):
    result = op_check_satisfiable({"variables": variables, "constraints": [expression]})
    assert result.status.value == "unsupported", result.detail


def test_definition_encoding_is_still_only_a_step_check():
    from src.verification.definitions import check_definition

    result = check_definition({
        "lhs": "delta(v)", "rhs": "r(v) - c(v)",
        "variables": {"delta(v)": "Real", "r(v)": "Real", "c(v)": "Real"},
    })
    assert result.status.value == "passed", result.detail
    assert result.scope == "step"
    assert result.values["proves_claim"] is False
