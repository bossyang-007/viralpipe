# -*- coding: utf-8 -*-
"""LLM 写稿接口模块（P0-C）：OpenAI 兼容协议 + 教程类提示词模板 + 结构化 JSON 输出。

流水线定位（对齐 ROADMAP）：
    writer 是「内容源头」——把一句话主题变成结构化稿件，供下游模块直接消费：
      title_candidates → 公众号标题框（人工挑一条）
      sections         → article（HTML 正文） / draw（步骤图数据）
      code_blocks      → render_code_block.py（可复制深色代码块）
      narration        → voice.synth_batch（旁白语音） / video（字幕时间轴）

配置（密钥一律走环境变量，严禁入库硬编码）：
    WRITER_BASE_URL  OpenAI 兼容服务根地址，缺省 https://api.openai.com/v1
    WRITER_API_KEY   API 密钥（必填，缺失直接报错并提示配置方法）
    WRITER_MODEL     模型名，缺省 gpt-4o-mini（可换任意兼容模型）

踩坑经验（来自爆文工厂实战 + 去 AI 化红线）：
- 提示词内嵌「去 AI 化规则」——破折号≤3、无万能连接词、排比≤1、黑话换人话、段落错落、亲测细节≥2；
- 用 response_format=json_object 强制模型回 JSON，但模型常套 ```json 代码围栏，解析时须剥离；
- 结构校验放在脚本侧（「让模型做判断，让脚本做测量」），缺键/类型不对直接抛错，不静默兜底；
- 传输层单独成函数，测试 monkeypatch 即可全流程 mock，无需真实密钥和网络。
"""
import json  # 请求体/响应体编解码，解析模型返回的 JSON 文本
import logging  # 多日志输出，便于无人值守排查
import os  # 仅用于读取环境变量（规范禁的是 os 的文件操作；读环境变量属允许用途，见 video.py 同例）
from urllib import error as _url_error  # 延迟导入标准库异常类，区分 HTTP 4xx/5xx
from urllib import request as _url_request  # 标准库 HTTP 客户端，零第三方依赖

# 日志双份输出（控制台 + logger），无人值守运行时好排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.writer")

# 环境变量名（配置全部走环境变量或显式传参，不硬编码）
ENV_BASE_URL = "WRITER_BASE_URL"  # OpenAI 兼容服务根地址
ENV_API_KEY = "WRITER_API_KEY"    # API 密钥（必填）
ENV_MODEL = "WRITER_MODEL"        # 模型名（可选）

# 缺省值：根地址与模型名非机密可入库；API_KEY 无缺省，缺失必报错
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"

# 教程类干货固定六段结构（痛点开场→准备工作→分步拆解→实战案例→避坑→投票）
SECTION_TITLES = (
    "痛点开场",      # 前 3 行钩子：点破读者正在踩的坑
    "准备工作",      # 列清门槛/工具/环境，降低行动阻力
    "分步拆解",      # 编号步骤，每步一句话说清「做什么+为什么」
    "实战案例",      # 一个可复现的小案例，带真实参数/结果
    "避坑指南",      # 2-3 个高频翻车点 + 修法
    "互动投票",      # 结尾绑定具体价值的互动引导（收藏/投票/评论）
)

# 去 AI 化规则（内嵌进 system prompt，模型出稿即带真人声音）
DEAI_RULES = """【去 AI 化红线，违反即不合格】
1. 破折号全篇不超过 3 处；禁止「首先/其次/最后」「总之/综上所述」等万能连接词；排比句全篇不超过 1 处。
2. 禁止空洞升华（如「愿每个人都能……」），禁止黑话（赋能/抓手/闭环/颗粒度），术语一律换成人话。
3. 段落长短错落：短句一段、长句一段，不要每段都是「总分总」的工整结构。
4. 至少 2 处亲测细节：写出具体数字、具体报错信息、具体踩坑场景，而非泛泛而谈。
5. 允许口语停顿与自嘲，注入鲜明个人立场；每 300 字至少有一个记忆点（金句/数据/反差/设问）。
6. 不要写成说明书，要像真人坐在你对面讲：先说你踩过的坑，再说怎么绕过去。"""

# 系统提示词：人设 + 结构 + 去 AI 化 + JSON 输出契约
SYSTEM_PROMPT = f"""你是深耕 AI 赛道的公众号教程类干货作者，写过的步骤文经常被读者收藏转发。
按用户给的主题写一篇 1200-1800 字的教程类干货，严格按下面六段结构组织：
{chr(10).join(f'{i + 1}. {t}' for i, t in enumerate(SECTION_TITLES))}

{DEAI_RULES}

【输出格式】只输出一个 JSON 对象，不要输出解释文字，不要在 JSON 外写任何内容。JSON 结构必须严格如下：
{{
  "title_candidates": ["候选标题1", "候选标题2", "候选标题3"],
  "sections": [
    {{"heading": "痛点开场", "paragraphs": ["段落1", "段落2"]}},
    {{"heading": "准备工作", "paragraphs": ["段落1"]}}
  ],
  "code_blocks": [{{"lang": "bash", "code": "命令或提示词原文"}}],
  "narration": "整篇旁白稿，供语音合成，口语化、无 markdown 符号"
}}
要求：sections 的 heading 必须逐字取自上述六段标题且顺序一致；code_blocks 没有代码时给空数组 []；narration 不要超过 800 字。"""

# 结构化输出的必需键（脚本侧校验，缺一即报错）
REQUIRED_KEYS = ("title_candidates", "sections", "code_blocks", "narration")


class WriterError(RuntimeError):
    """配置缺失、HTTP 失败、返回体非 JSON 或结构不符时统一抛出，便于上层降级。"""


def load_config(base_url=None, api_key=None, model=None):
    """解析配置：显式传参 > 环境变量 > 缺省值；api_key 无缺省，缺失即报错。

    :param base_url: 显式传入的服务根地址（可选）
    :param api_key: 显式传入的 API 密钥（可选；不传则读环境变量）
    :param model: 显式传入的模型名（可选）
    :return: (base_url, api_key, model) 三元组
    """
    # 根地址：传参 > 环境变量 > 缺省
    url = base_url or os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL
    # 模型名：传参 > 环境变量 > 缺省
    mdl = model or os.environ.get(ENV_MODEL) or DEFAULT_MODEL
    # 密钥：传参 > 环境变量；无缺省，缺失明确报错并提示配置方法
    key = api_key or os.environ.get(ENV_API_KEY)
    if not key:
        raise WriterError(
            f"缺少 API 密钥：请设置环境变量 {ENV_API_KEY} 或显式传 api_key"
            "（密钥严禁硬编码入库，符合代码规范）")
    log.info("writer 配置就绪: base_url=%s model=%s key=***（不落日志）", url, mdl)
    return url, key, mdl


def build_payload(topic, audience="AI 工具爱好者", extra=""):
    """构造 OpenAI 兼容 chat/completions 请求体（json_object 模式强制回 JSON）。

    :param topic: 写作主题（一句话，如「用 Kimi 一句话给娃做 3D 网页」）
    :param audience: 目标读者画像（可选）
    :param extra: 附加要求（可选，如「突出零成本」）
    :return: 请求体字典
    """
    # 用户消息：把主题/读者/附加要求拼成明确指令，避免模型自由发挥跑题
    user_msg = f"主题：{topic}\n目标读者：{audience}"
    if extra:
        user_msg += f"\n附加要求：{extra}"
    log.info("构造写稿请求: topic=%s audience=%s", topic[:30], audience)
    # response_format 是 OpenAI 兼容的 JSON 模式；部分服务商忽略该字段，解析侧仍做兜底
    return {
        "model": None,  # 由 call_llm 填入实际模型名（build_payload 只管结构，便于单测）
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        "response_format": {"type": "json_object"},
        "temperature": 0.7,  # 教程文要有一点人味，但不能太高导致结构散架
    }


def _post_json(url, payload, api_key, timeout=120):
    """传输层：POST JSON 到 OpenAI 兼容端点并解析响应（测试 monkeypatch 此函数即可 mock）。

    :param url: 完整端点 URL（base_url + /chat/completions）
    :param payload: 请求体字典
    :param api_key: API 密钥（只进请求头，绝不进日志）
    :param timeout: 超时秒数（写稿较慢，默认放宽到 120s）
    :return: 响应 JSON 字典
    """
    # 日志不打印密钥，也不打印完整 prompt（防主题敏感信息落盘）
    log.info("POST %s（key=***，超时 %ds）", url, timeout)
    # 中文正文按 UTF-8 编码，Content-Type 必须显式带 charset
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = _url_request.Request(
        url, data=data, method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {api_key}",  # 密钥只出现在请求头
        })
    try:
        with _url_request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except _url_error.HTTPError as e:
        # HTTP 错误码带进异常串，便于定位是 401（密钥）还是 429（限流）
        body = e.read().decode("utf-8", errors="replace")[:500]
        log.error("LLM HTTP 错误 %s: %s", e.code, body)
        raise WriterError(f"LLM HTTP {e.code}: {body}") from e
    except _url_error.URLError as e:
        log.error("LLM 网络错误: %s", e.reason)
        raise WriterError(f"LLM 网络错误: {e.reason}") from e


def parse_response(resp):
    """从 chat/completions 响应中取出 content 并解析为 JSON 字典。

    兼容三种常见返回：标准 choices[0].message.content、模型套 ```json 围栏、content 直接是 dict。

    :param resp: 接口响应字典
    :return: 解析后的稿件字典
    """
    # 标准结构：choices[0].message.content；兼容部分兼容服务的 content 直接是对象
    try:
        content = resp["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        log.error("响应结构异常: %s", str(resp)[:300])
        raise WriterError(f"响应缺 choices[0].message.content: {resp}") from e
    # 有的服务 content 已是 dict（少见的兼容实现），直接返回
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        raise WriterError(f"content 类型异常: {type(content).__name__}")
    # 剥 ```json ... ``` 围栏：模型常在 JSON 外包一层代码标记
    text = content.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1]  # 去掉首行 ```json 或 ```
        text = text.rsplit("```", 1)[0]  # 去掉尾部 ```
        text = text.strip()
    log.info("解析模型返回: content_len=%d", len(text))
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        log.error("模型返回非 JSON: %s", text[:300])
        raise WriterError(f"模型返回非 JSON: {text[:200]}") from e


def validate_result(data):
    """脚本侧校验结构（让模型做判断，让脚本做测量）：缺键/类型不对直接抛错。

    :param data: 解析后的稿件字典
    :return: 校验通过的稿件字典（原样返回）
    """
    if not isinstance(data, dict):
        raise WriterError(f"稿件应为 dict，实际 {type(data).__name__}")
    # 逐个必需键检查，缺键报错并列出缺失项
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise WriterError(f"稿件结构缺键: {missing}")
    # 标题候选：非空字符串列表
    titles = data["title_candidates"]
    if not isinstance(titles, list) or not titles or not all(isinstance(t, str) and t.strip() for t in titles):
        raise WriterError("title_candidates 必须是非空字符串数组")
    # 段落：每项含 heading 与 paragraphs（字符串数组）
    sections = data["sections"]
    if not isinstance(sections, list) or not sections:
        raise WriterError("sections 必须是非空数组")
    for s in sections:
        if not isinstance(s, dict) or not isinstance(s.get("heading"), str):
            raise WriterError(f"sections 元素缺 heading: {s}")
        if not isinstance(s.get("paragraphs"), list) or not all(isinstance(p, str) for p in s["paragraphs"]):
            raise WriterError(f"sections 元素 paragraphs 类型错误: {s.get('heading')}")
    # 代码块：数组，每项含 lang 与 code 字符串
    blocks = data["code_blocks"]
    if not isinstance(blocks, list) or not all(
            isinstance(b, dict) and isinstance(b.get("lang"), str) and isinstance(b.get("code"), str)
            for b in blocks):
        raise WriterError("code_blocks 必须是 [{lang, code}] 数组")
    # 旁白稿：非空字符串
    if not isinstance(data["narration"], str) or not data["narration"].strip():
        raise WriterError("narration 必须是非空字符串")
    log.info("结构校验通过: 标题 %d 条 / 段落 %d 节 / 代码块 %d 个 / 旁白 %d 字",
             len(titles), len(sections), len(blocks), len(data["narration"]))
    return data


def write(topic, audience="AI 工具爱好者", extra="", base_url=None,
          api_key=None, model=None, timeout=120):
    """一键写稿：配置 → 请求 → 解析 → 校验，返回可直接给下游消费的结构化 JSON。

    :param topic: 写作主题
    :param audience: 目标读者画像
    :param extra: 附加要求
    :param base_url: 显式服务根地址（可选）
    :param api_key: 显式 API 密钥（可选）
    :param model: 显式模型名（可选）
    :param timeout: 请求超时秒数
    :return: 结构化稿件字典（title_candidates/sections/code_blocks/narration）
    """
    # 1) 配置解析（密钥缺失直接报错，不发起网络请求）
    url, key, mdl = load_config(base_url, api_key, model)
    # 2) 请求体构造并填入实际模型名（build_payload 里留 None 便于单测）
    payload = build_payload(topic, audience=audience, extra=extra)
    payload["model"] = mdl
    # 3) 调用兼容端点（标准 OpenAI 路径 /chat/completions）
    endpoint = url.rstrip("/") + "/chat/completions"
    resp = _post_json(endpoint, payload, key, timeout=timeout)
    # 4) 解析 + 结构校验（脚本侧测量，不合格即抛错）
    return validate_result(parse_response(resp))
