"""模型名兼容: kimi-k2 系短名与网关命名空间 ID 都应被识别。

网关 (SiliconFlow 等) 把模型报成 `Pro/moonshotai/Kimi-K2.6`, 这类 ID 不以
kimi/moonshot 开头; 只按前缀判断会漏掉, thinking 开关与 temperature 限制
就整体失效, 审阅任务的调用参数随之偏离预期。
"""

from src import config


def test_kimi_short_and_namespaced_ids_are_recognized():
    assert config._is_kimi_reasoning_model("kimi-k2.6")
    assert config._is_kimi_reasoning_model("Pro/moonshotai/Kimi-K2.6")
    assert config._is_kimi_reasoning_model("moonshotai/Kimi-K2.7-Code")


def test_other_models_are_not_treated_as_kimi():
    assert not config._is_kimi_reasoning_model("deepseek-v4-flash")
    assert not config._is_kimi_reasoning_model("gpt-5")
    assert not config._is_kimi_reasoning_model("")


def test_namespaced_id_disables_thinking_and_pins_temperature(monkeypatch):
    monkeypatch.setattr(config, "KIMI_DISABLE_THINKING", True)
    model = "Pro/moonshotai/Kimi-K2.6"
    assert config._model_extra_body(model) == {"thinking": {"type": "disabled"}}
    assert config._apply_temperature_restriction(model, 0.1) == config.KIMI_NO_THINKING_TEMPERATURE


def test_namespaced_id_keeps_kimi_temperature_when_thinking_allowed(monkeypatch):
    monkeypatch.setattr(config, "KIMI_DISABLE_THINKING", False)
    model = "Pro/moonshotai/Kimi-K2.6"
    assert config._model_extra_body(model) is None
    assert config._apply_temperature_restriction(model, 0.1) == 1.0
