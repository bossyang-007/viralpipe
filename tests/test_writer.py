# -*- coding: utf-8 -*-
"""writer 模块 mock 测试：无真实 API 密钥也能全流程验证。

测试策略：monkeypatch 传输层 _post_json，验证配置解析、请求体结构、
响应解析（含 ```json 围栏兜底）、结构校验与一键写稿编排。
"""
import json

import pytest

import viralpipe.writer as w


# ----------  fixtures：一份合法的模型返回 ----------

def _fake_result():
    """构造一份符合结构契约的稿件字典（供多用例复用）。"""
    return {
        "title_candidates": ["标题A", "标题B", "标题C"],
        "sections": [
            {"heading": "痛点开场", "paragraphs": ["你有没有踩过这个坑？"]},
            {"heading": "准备工作", "paragraphs": ["先装好工具。"]},
        ],
        "code_blocks": [{"lang": "bash", "code": "pip install viralpipe"}],
        "narration": "这是一段旁白稿。",
    }


def _fake_resp(content):
    """把稿件字典包成 OpenAI chat/completions 响应结构。"""
    return {"choices": [{"message": {"content": content}}]}


# ---------- 配置解析 ----------

def test_load_config_from_env(monkeypatch):
    """三个配置项都应能从环境变量读取，api_key 原样返回。"""
    monkeypatch.setenv(w.ENV_BASE_URL, "https://api.example.com/v1")
    monkeypatch.setenv(w.ENV_API_KEY, "SK-SECRET")
    monkeypatch.setenv(w.ENV_MODEL, "my-model")
    url, key, mdl = w.load_config()
    assert url == "https://api.example.com/v1"
    assert key == "SK-SECRET"
    assert mdl == "my-model"


def test_load_config_defaults(monkeypatch):
    """未设置环境变量时，根地址/模型用缺省值，但密钥仍必填。"""
    monkeypatch.delenv(w.ENV_BASE_URL, raising=False)
    monkeypatch.delenv(w.ENV_MODEL, raising=False)
    monkeypatch.setenv(w.ENV_API_KEY, "SK-DEFAULT")
    url, key, mdl = w.load_config()
    assert url == w.DEFAULT_BASE_URL
    assert mdl == w.DEFAULT_MODEL
    assert key == "SK-DEFAULT"


def test_load_config_param_overrides_env(monkeypatch):
    """显式传参优先级高于环境变量。"""
    monkeypatch.setenv(w.ENV_BASE_URL, "https://env.example.com/v1")
    monkeypatch.setenv(w.ENV_API_KEY, "ENV-KEY")
    monkeypatch.setenv(w.ENV_MODEL, "env-model")
    url, key, mdl = w.load_config(base_url="https://arg.example.com/v1",
                                  api_key="ARG-KEY", model="arg-model")
    assert (url, key, mdl) == ("https://arg.example.com/v1", "ARG-KEY", "arg-model")


def test_load_config_missing_key_raises(monkeypatch):
    """缺 API 密钥必须报错，且提示配置方法（绝不硬编码兜底）。"""
    monkeypatch.delenv(w.ENV_API_KEY, raising=False)
    with pytest.raises(w.WriterError) as ei:
        w.load_config()
    assert w.ENV_API_KEY in str(ei.value)


# ---------- 请求体构造 ----------

def test_build_payload_structure():
    """请求体应含 system/user 两条消息、json_object 模式与主题/读者信息。"""
    payload = w.build_payload("用 Kimi 做 3D 网页", audience="家长", extra="突出零成本")
    assert payload["response_format"] == {"type": "json_object"}
    assert len(payload["messages"]) == 2
    assert payload["messages"][0]["role"] == "system"
    assert payload["messages"][1]["role"] == "user"
    user = payload["messages"][1]["content"]
    assert "用 Kimi 做 3D 网页" in user
    assert "家长" in user
    assert "突出零成本" in user


def test_system_prompt_contains_deai_and_sections():
    """系统提示词必须内嵌去 AI 化红线与六段结构（P0-C 核心契约）。"""
    sysmsg = w.SYSTEM_PROMPT
    assert "破折号" in sysmsg  # 去 AI 化规则
    assert "亲测细节" in sysmsg
    for title in w.SECTION_TITLES:  # 六段结构逐字出现
        assert title in sysmsg


# ---------- 响应解析 ----------

def test_parse_response_plain_json():
    """标准 content 是 JSON 字符串时应正常解析。"""
    data = w.parse_response(_fake_resp(json.dumps(_fake_result(), ensure_ascii=False)))
    assert data["title_candidates"][0] == "标题A"


def test_parse_response_with_code_fence():
    """模型套 ```json 围栏时应剥离后解析（常见兼容服务行为）。"""
    content = "```json\n" + json.dumps(_fake_result(), ensure_ascii=False) + "\n```"
    data = w.parse_response(_fake_resp(content))
    assert len(data["sections"]) == 2


def test_parse_response_dict_content():
    """少数兼容服务 content 直接是 dict，应原样返回。"""
    data = w.parse_response(_fake_resp(_fake_result()))
    assert data["narration"] == "这是一段旁白稿。"


def test_parse_response_bad_structure_raises():
    """响应缺 choices 时应抛 WriterError。"""
    with pytest.raises(w.WriterError):
        w.parse_response({"weird": 1})


def test_parse_response_non_json_raises():
    """content 不是 JSON 时应抛 WriterError。"""
    with pytest.raises(w.WriterError):
        w.parse_response(_fake_resp("这是一段人话，不是 JSON"))


# ---------- 结构校验 ----------

def test_validate_result_ok():
    """合法稿件应原样通过。"""
    data = _fake_result()
    assert w.validate_result(data) is data


@pytest.mark.parametrize("drop_key", w.REQUIRED_KEYS)
def test_validate_result_missing_key_raises(drop_key):
    """四个必需键任一缺失都应报错。"""
    data = _fake_result()
    del data[drop_key]
    with pytest.raises(w.WriterError) as ei:
        w.validate_result(data)
    assert drop_key in str(ei.value)


def test_validate_result_bad_titles_raises():
    """标题候选不是字符串数组时必须报错。"""
    data = _fake_result()
    data["title_candidates"] = "不是一个标题"
    with pytest.raises(w.WriterError):
        w.validate_result(data)


def test_validate_result_bad_sections_raises():
    """段落项缺 paragraphs 必须报错。"""
    data = _fake_result()
    data["sections"] = [{"heading": "痛点开场"}]
    with pytest.raises(w.WriterError):
        w.validate_result(data)


def test_validate_result_bad_code_blocks_raises():
    """代码块缺 lang/code 必须报错。"""
    data = _fake_result()
    data["code_blocks"] = [{"lang": "bash"}]
    with pytest.raises(w.WriterError):
        w.validate_result(data)


# ---------- 一键编排 ----------

def test_write_end_to_end(monkeypatch):
    """monkeypatch 传输层后，write 应返回校验通过的结构化稿件。"""
    captured = {}

    def fake_post(url, payload, api_key, timeout=120):
        captured.update(url=url, payload=payload, api_key=api_key, timeout=timeout)
        return _fake_resp(json.dumps(_fake_result(), ensure_ascii=False))

    monkeypatch.setattr(w, "_post_json", fake_post)
    data = w.write("用 Kimi 做 3D 网页", api_key="SK-TEST")
    assert data["title_candidates"][0] == "标题A"
    assert captured["url"].endswith("/chat/completions")  # 端点拼装正确
    assert captured["api_key"] == "SK-TEST"  # 密钥透传到传输层
    assert captured["payload"]["model"] == w.DEFAULT_MODEL  # 模型名回填
    assert captured["payload"]["messages"][0]["role"] == "system"


def test_write_custom_endpoint(monkeypatch):
    """自定义 base_url 时端点应正确拼接（rstrip 防双斜杠）。"""
    captured = {}

    def fake_post(url, payload, api_key, timeout=120):
        captured["url"] = url
        return _fake_resp(json.dumps(_fake_result(), ensure_ascii=False))

    monkeypatch.setattr(w, "_post_json", fake_post)
    w.write("主题", base_url="https://api.example.com/v1/", api_key="K")
    assert captured["url"] == "https://api.example.com/v1/chat/completions"


def test_write_propagates_transport_error(monkeypatch):
    """传输层抛 WriterError 时应向上传播，不吞错。"""
    def fake_post(url, payload, api_key, timeout=120):
        raise w.WriterError("LLM HTTP 401: invalid key")

    monkeypatch.setattr(w, "_post_json", fake_post)
    with pytest.raises(w.WriterError) as ei:
        w.write("主题", api_key="BAD")
    assert "401" in str(ei.value)
