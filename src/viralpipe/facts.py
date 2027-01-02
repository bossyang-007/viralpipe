# -*- coding: utf-8 -*-
"""事实清单与版本化出处溯源门禁：让每个数字、日期、引文都能回源，查不到就不许进稿。

背景（2027-01-02 竞品雷达二十四查，借鉴 charles-video-maker 事实核查 /
one-person-lab fact-check 三条底线 / claude-handbook VERIFICATION 证据等级 /
agi-super-skills Truth Discipline / fact-reel 事实表先行）：
教程类干货和知识短视频里，错一个数字比画面难看严重得多——观众会截图，
作者要出来道歉。viralpipe 已有 ledger（逐块对账防漏字）与 gates（统一根因门），
但「这句话有没有出处、是已核还是二手、画面上的数字是不是凭空冒出来的」
一直靠人自觉，没有脚本硬门槛。本模块把「先查证、后写稿」固化成确定性门禁：

1. extract_claims：从稿件抽出所有可证伪的候选事实句（数字/价格/日期/版本/
   排名/「最新/官方/上线/免费」/引号原话），宁可多列，观点句也能标「观点」放行；
2. normalize_facts：把 facts.md（Markdown 表格）或 facts.json 归一成稳定事实表，
   支持稳定事实 ID 与版本化出处（URL + 来源日期 + 证据等级 + 备注 + 算式）；
3. check_facts：按「三条底线（没链接/没日期/没逐字对过原文不算已核）」逐条过闸，
   未核实必拦、已核/二手缺 URL 或日期必拦、计算缺算式必拦、稿中候选句无条目必拦；
4. check_rendered_numbers：图内文字/字幕里出现的每个数字都要能在事实表或原稿找到出处，
   拦住「画面上凭空多出一个统计数字」；
5. format_report / dump_report：可读文本 + JSON 回执，错误码全登记 gates.CODE_CATALOG。

设计约束：逐行注释、多日志输出、禁用 os 库做文件操作（仅 pathlib/subprocess）、
零新增依赖（纯标准库，日期校验用 datetime，指纹用 hashlib）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime
from pathlib import Path

# 日志双份输出，方便无人值守任务排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.facts")

# 回执协议版本（可证伪审计）
FACTS_SCHEMA = "viralpipe.facts/1.0"

# 事实状态全集：前五种允许进入发布稿，后两种必须删掉或改成不带数字的说法
STATUSES = ("verified", "secondary", "computed", "illustrative", "opinion", "unverified", "not_found")
STATUS_LABELS = {
    "verified": "已核（打开原页逐字对过，URL+日期齐全）",
    "secondary": "二手（转述/媒体报道，须写明来源性质）",
    "computed": "计算（派生数字，须附算式）",
    "illustrative": "示意（必须标「比如/示意」，不得冒充实测）",
    "opinion": "观点/个人经历（不查，但须在表里登记）",
    "unverified": "未核实（禁止进入发布稿）",
    "not_found": "未找到出处（禁止进入发布稿）",
}
# 中文状态别名 → 规范状态（facts.md 面向真人填写，中文可直接写）
STATUS_ALIASES = {
    "已核": "verified", "已核实": "verified", "二手": "secondary", "转述": "secondary",
    "计算": "computed", "派生": "computed", "示意": "illustrative",
    "观点": "opinion", "个人经历": "opinion",
    "未核实": "unverified", "待核": "unverified", "未找到": "not_found", "未找到出处": "not_found",
    "已核（打开原页逐字对过，URL+日期齐全）": "verified",
}
# 证据等级（借鉴 claude-handbook VERIFICATION 的四级证据）
EVIDENCE_LEVELS = ("measured", "official", "conditional", "secondary", "unverified")
EVIDENCE_ALIASES = {
    "已实测": "measured", "官方核对": "official", "官方": "official",
    "条件性": "conditional", "二手": "secondary", "待验证": "unverified",
}
EVIDENCE_LABELS = {
    "measured": "已实测（本机只读命令/实际返回值）",
    "official": "官方核对（官方文档/公告/发布说明）",
    "conditional": "条件性（仅特定订阅/版本/平台下成立）",
    "secondary": "二手（媒体/用户帖子）",
    "unverified": "待验证（尚无足够证据）",
}
# 判定阈值（可由 limits 覆盖）
FACT_LIMITS = {
    "max_age_days": 365,      # 来源日期超过该天数给过期警告（限时信息另行标注）
    "min_overlap": 0.60,      # 事实表条目与稿中候选句的 token 覆盖下限
    "max_url_schemes": ("http://", "https://"),  # 允许的出处协议
}

# 候选事实句命中规则：(类别, 正则)
# 「宁可多列」：观点句也能被抽出来，表里标「观点」即可放行
CLAIM_PATTERNS = (
    ("数字/比例/金额", re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|万|亿|千|百|倍|元|块|美元|人|家|个|次|条|篇|页|行|秒|分钟|小时|天|年|月|日|fps|KB|MB|GB|GB/s|LUFS|dB|dBTP|星|Star|stars)")),
    ("版本号", re.compile(r"\b[vV]?\d+\.\d+(?:\.\d+)?\b")),
    ("日期/时间", re.compile(r"(?:20\d{2}[-/年]\d{1,2}(?:[-/月]\d{1,2}日?)?|\d{1,2}月\d{1,2}日)")),
    ("时效词", re.compile(r"(?:最新|现在|今年|目前|刚刚|截至|当天|本周|本月|近期)")),
    ("官方/能力声明", re.compile(r"(?:官方|上线|发布|免费|开源|支持|限制|禁止|默认|已放行|已实测|协议|许可)")),
    ("排名/热度", re.compile(r"(?:第一|第\s*\d+\s*名|排名|热搜|榜首|星标|Stars|star)")),
    ("引文/原话", re.compile(r"[“「\"'《][^”」\"'》]{4,}[”」\"'》]")),
)
# 有效字流：只保留汉字/字母/数字，用于覆盖比对（与 ledger.effective 同口径）
_EFFECTIVE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")
# 分句符：保留标点，便于逐句定位
_SENT_SPLIT = re.compile(r"(?<=[。！？；!?;\n])")
# 数字 token：抓带单位或不带单位的数字，用于画面数字溯源
_NUMBER_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:[vV]?\d+(?:\.\d+)?(?:%|％|万|亿|倍|元|p|fps|LUFS|dB|dBTP|KB|MB|GB)?)(?![A-Za-z0-9])")
# 事实表中文表头别名 → 规范键
_COLUMN_ALIASES = {
    "id": "id", "事实id": "id", "编号": "id", "稳定id": "id",
    "claim": "claim", "事实": "claim", "断言": "claim", "说法": "claim", "原话": "claim",
    "status": "status", "状态": "status", "核查状态": "status",
    "source_url": "source_url", "url": "source_url", "出处": "source_url", "来源": "source_url", "链接": "source_url",
    "source_date": "source_date", "日期": "source_date", "来源日期": "source_date", "访问日期": "source_date",
    "evidence_level": "evidence_level", "证据等级": "evidence_level", "等级": "evidence_level",
    "formula": "formula", "算式": "formula", "计算": "formula",
    "note": "note", "备注": "note", "说明": "note", "冲突": "note",
    "version": "version", "版本": "version", "证据版本": "version",
    "used_in": "used_in", "用在": "used_in", "位置": "used_in",
}
# 规范化输出的全部字段
_FIELDS = ("id", "claim", "status", "source_url", "source_date", "evidence_level",
           "formula", "note", "version", "used_in")


def _effective(text: str) -> str:
    """把文本归一成有效字流，剔除标点与空白，避免标点差异造成误判。"""
    return _EFFECTIVE.sub("", str(text or ""))


def _stable_id(claim: str) -> str:
    """稳定事实 ID：由断言有效字流 sha256 前 8 位构成，稿件微调不漂移。"""
    eff = _effective(claim)
    return "F" + hashlib.sha256((eff or claim).encode("utf-8")).hexdigest()[:8]


def _as_text(value) -> str:
    """把 str / Path / 文本序列统一拼成字符串，便于抽句。"""
    if value is None:
        return ""
    if isinstance(value, Path):
        return value.read_text(encoding="utf-8")
    if isinstance(value, str):
        path = Path(value) if "\n" not in value and len(value) < 260 and Path(value).is_file() else None
        return path.read_text(encoding="utf-8") if path else value
    if isinstance(value, (list, tuple)):
        return "\n".join(_as_text(v) for v in value)
    return str(value)


def extract_claims(text, *, min_chars: int = 6) -> list[dict]:
    """从稿件抽出所有可证伪候选事实句（宁可多列，观点句标「观点」放行）。

    :param text: 纯文本 / 文件路径 / 文本片段列表
    :param min_chars: 有效字下限，过滤极短碎句
    :return: [{"id", "text", "reasons", "line", "numbers", "occurrences"}]
    """
    raw = _as_text(text)
    claims: dict[str, dict] = {}
    for lineno, line in enumerate(raw.splitlines(), 1):
        for sent in _SENT_SPLIT.split(line):
            s = sent.strip()
            if len(_effective(s)) < min_chars:
                continue
            hits = [label for label, pat in CLAIM_PATTERNS if pat.search(s)]
            if not hits:
                continue
            fid = _stable_id(s)
            nums = sorted(set(_NUMBER_TOKEN.findall(s)))
            if fid in claims:
                claims[fid]["occurrences"] += 1
                continue
            claims[fid] = {
                "id": fid, "text": s, "reasons": hits,
                "line": lineno, "numbers": nums, "occurrences": 1,
            }
    log.info("事实抽取完成：候选 %d 条（原文 %d 字）", len(claims), len(raw))
    return list(claims.values())


def _parse_markdown_table(raw: str) -> list[dict]:
    """解析 facts.md 里的 Markdown 表格（表头支持中英文别名）。"""
    rows = [ln.strip() for ln in raw.splitlines() if ln.strip().startswith("|")]
    if len(rows) < 2:
        return []
    header = [c.strip().lower() for c in rows[0].strip("|").split("|")]
    cols = [_COLUMN_ALIASES.get(c, c) for c in header]
    if "claim" not in cols:
        return []
    # 跳过分隔行 |---|---|
    data = []
    for line in rows[1:]:
        cells = [c.strip() for c in line.strip("|").split("|")]
        if all(set(c) <= set("-: ") for c in cells):
            continue
        entry = {cols[i]: cells[i] for i in range(min(len(cols), len(cells))) if cols[i]}
        if entry.get("claim"):
            data.append(entry)
    return data


def normalize_facts(source) -> list[dict]:
    """把 facts.md（Markdown 表格）/ facts.json / list[dict] / dict 归一成事实表。

    不合法状态不静默丢弃，保留原值交由 check_facts 报 fact_status_invalid。
    """
    if source is None:
        return []
    if isinstance(source, (list, tuple)):
        items = list(source)
    elif isinstance(source, dict):
        items = source.get("facts") or source.get("items") or [source]
    else:
        raw = _as_text(source)
        stripped = raw.lstrip()
        if stripped.startswith(("[", "{")):
            try:
                return normalize_facts(json.loads(stripped))
            except ValueError as e:
                raise ValueError(f"事实表 JSON 解析失败：{e}") from e
        items = _parse_markdown_table(raw)
    out = []
    auto_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError(f"事实表条目必须是 dict，收到 {type(item).__name__}")
        # 中文键归一，保留未知键不丢信息
        norm = {}
        for k, v in item.items():
            key = _COLUMN_ALIASES.get(str(k).strip().lower(), str(k).strip())
            norm[key] = "" if v is None else str(v).strip()
        claim = norm.get("claim", "")
        # 缺省状态留空（交由硬门拦截，绝不自动填「已核」）
        entry = {k: norm.get(k, "") for k in _FIELDS}
        # 中文状态/证据等级归一成规范枚举，非法值保留原样交门禁报错
        entry["status"] = STATUS_ALIASES.get(entry["status"], entry["status"])
        entry["evidence_level"] = EVIDENCE_ALIASES.get(entry["evidence_level"], entry["evidence_level"])
        explicit_id = bool(entry["id"])
        fid = entry["id"] or _stable_id(claim)
        if not explicit_id and fid in auto_ids:
            # 同一断言登记不同来源（冲突口径并列）时，用出处+状态派生稳定后缀，避免误报重复 ID
            sig = f"{entry['source_url']}|{entry['source_date']}|{entry['status']}"
            fid = fid + "_" + hashlib.sha256(sig.encode("utf-8")).hexdigest()[:4]
        entry["id"] = fid
        auto_ids.add(fid)
        # 顺序为保留 Input 顺序，附加原始键供审计
        entry["raw_keys"] = sorted(norm.keys())
        out.append(entry)
    log.info("事实表归一完成：%d 条", len(out))
    return out


def _tokens(text: str) -> set[str]:
    """抽出可比对 token：数字/版本号/英文词/中文二字以上片段。"""
    eff = _effective(text)
    toks = set(re.findall(r"\d+(?:\.\d+)?|[A-Za-z]{2,}|[\u4e00-\u9fff]{2,}", eff))
    return toks


def _claim_matches(fact: dict, claim: dict) -> float:
    """事实表条目与稿中候选句的覆盖度：精确包含优先，否则按 token 覆盖率。"""
    f_eff, c_eff = _effective(fact["claim"]), _effective(claim["text"])
    if not f_eff or not c_eff:
        return 0.0
    if f_eff in c_eff or c_eff in f_eff:
        return 1.0
    ft, ct = _tokens(fact["claim"]), _tokens(claim["text"])
    if not ft or not ct:
        return 0.0
    hit = len(ft & ct)
    return hit / max(1, min(len(ft), len(ct))) if hit >= 2 else 0.0


def _check_date(value: str, limits: dict) -> str | None:
    """校验来源日期格式与时效；返回 None 表示合格，否则返回错误码。"""
    if not value:
        return "missing"
    m = re.match(r"^(20\d{2})[-/年](\d{1,2})(?:[-/月](\d{1,2}))?", value)
    if not m:
        return "bad_format"
    try:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3) or 1)
        dt = date(y, mo, d)
    except ValueError:
        return "bad_format"
    if dt > date.today():
        return "future"
    if (date.today() - dt).days > limits["max_age_days"]:
        return "stale"
    return None


def check_facts(facts, *, text=None, spec=None, narration=None,
                strict: bool = False, limits: dict | None = None) -> dict:
    """事实清单过闸：三条底线 + 稿表对齐 + 画面数字溯源。

    :param facts: 事实表（文件路径 / Markdown / JSON / list[dict]）
    :param text: 稿件正文（文件路径或字符串）
    :param spec: 出图 spec dict（核对封面/步骤/避坑里出现的数字）
    :param narration: 口播文案（str / list[str]，核对旁白数字）
    :param strict: True 时警告也算不通过
    :param limits: 覆盖 FACT_LIMITS（max_age_days / min_overlap）
    :return: 结构化回执（schema/ok/all_ok/facts/claims/errors/warnings/summary）
    """
    cfg = dict(FACT_LIMITS)
    cfg.update(limits or {})
    rows = normalize_facts(facts)
    claims = extract_claims(text) if text is not None else []
    errors: list[dict] = []
    warnings: list[dict] = []

    def add(bucket: list[dict], code: str, detail: str, **extra):
        bucket.append({"code": code, "severity": "error" if bucket is errors else "warning",
                       "detail": detail, **extra})

    # 1) 逐条事实核查：三条底线（链接/日期/逐字原话）+ 状态合法性
    seen_ids: set[str] = set()
    seen_claims: dict[str, str] = {}
    for row in rows:
        fid, claim, status = row["id"], row["claim"], row["status"]
        if not claim:
            add(errors, "fact_claim_empty", f"事实 {fid} 缺少断言正文", fact_id=fid)
        if fid in seen_ids:
            add(errors, "fact_id_duplicate", f"事实 ID 重复：{fid}", fact_id=fid)
        seen_ids.add(fid)
        if status not in STATUSES:
            add(errors, "fact_status_invalid",
                f"{fid} 状态「{status or '空'}」非法，应为 {','.join(STATUSES)}", fact_id=fid)
            continue
        if status in ("unverified", "not_found"):
            add(errors, "fact_unverified",
                f"{fid} 状态为「{STATUS_LABELS[status]}」，禁止进入发布稿，须删掉或改成不带数字的说法",
                fact_id=fid, claim=claim)
            continue
        if status in ("verified", "secondary"):
            url = row["source_url"]
            # 本机实测事实以「可重复命令输出」代 URL（借鉴 claude-handbook 已实测证据等级），
            # 但必须在 note 写明命令或实测输出，绝不允许空口称已核
            measured_note = (status == "verified" and row["evidence_level"] == "measured"
                             and any(m in row["note"] for m in ("$", "命令", "实测", "输出")))
            if not url:
                if not measured_note:
                    add(errors, "fact_url_missing", f"{fid}「{status}」缺少出处 URL", fact_id=fid, claim=claim)
            elif not url.startswith(cfg["max_url_schemes"]):
                add(errors, "fact_url_invalid", f"{fid} 出处不是 http(s) 链接：{url}", fact_id=fid, claim=claim)
            dres = _check_date(row["source_date"], cfg)
            if dres == "missing":
                add(errors, "fact_date_missing", f"{fid}「{status}」缺少来源日期或访问日期", fact_id=fid, claim=claim)
            elif dres == "bad_format":
                add(errors, "fact_date_invalid", f"{fid} 日期格式应为 YYYY-MM-DD：{row['source_date']}", fact_id=fid)
            elif dres == "future":
                add(errors, "fact_date_future", f"{fid} 日期晚于今天：{row['source_date']}", fact_id=fid)
            elif dres == "stale":
                add(warnings, "fact_stale_date",
                    f"{fid} 来源日期 {row['source_date']} 超过 {cfg['max_age_days']} 天，须复核是否过期", fact_id=fid)
        elif status == "computed" and not row["formula"]:
            add(errors, "fact_formula_missing", f"{fid}「计算」状态必须附算式", fact_id=fid, claim=claim)
        level = row["evidence_level"]
        if level and level not in EVIDENCE_LEVELS:
            add(errors, "fact_evidence_invalid", f"{fid} 证据等级「{level}」非法", fact_id=fid)
        if level == "conditional" and not row["note"]:
            add(warnings, "fact_conditional_no_note",
                f"{fid} 标为条件性但缺条件说明，正文须紧邻写明条件", fact_id=fid, claim=claim)
        # 同一断言被登记两次且状态/出处冲突，必须写清分歧
        key = _effective(claim)
        sig = (status, row["source_url"])
        if key in seen_claims and seen_claims[key] != sig and not row["note"]:
            add(errors, "fact_conflict_undocumented",
                f"{fid} 与 {seen_claims[key]} 对同一断言口径冲突且未写分歧说明", fact_id=fid, claim=claim)
        seen_claims.setdefault(key, sig)

    # 2) 稿表对齐：候选事实句必须有条目覆盖；表里有但稿里没有的给警告
    matched_ids: set[str] = set()
    corpus = "\n".join(filter(None, [
        _as_text(text) if text is not None else "",
        json.dumps(spec, ensure_ascii=False) if spec is not None else "",
        _as_text(narration) if narration is not None else "",
    ]))
    for cl in claims:
        overlaps = [(r, _claim_matches(r, cl)) for r in rows]
        best = max(overlaps, key=lambda x: x[1]) if overlaps else (None, 0.0)
        if best[0] is None or best[1] < cfg["min_overlap"]:
            add(errors, "fact_claim_uncovered",
                f"第 {cl['line']} 行事实句无出处条目：{cl['text'][:60]}",
                fact_id=cl["id"], claim=cl["text"])
        else:
            matched_ids.add(best[0]["id"])
    if corpus:
        for row in rows:
            if row["claim"] and row["id"] not in matched_ids:
                # 表里的断言可能以改写形式出现，用有效字包含兜底，减少误报
                if _effective(row["claim"]) in _effective(corpus):
                    matched_ids.add(row["id"])
                else:
                    add(warnings, "fact_claim_unmatched",
                        f"事实表条目在稿中未找到对应（表与稿脱节）：{row['claim'][:60]}", fact_id=row["id"])

    # 3) 画面/旁白数字溯源：「画面上的每个数字都要在表里」
    # 用原始文本（非有效字流）抽数字，保留 %/p/倍 等单位；再按数字核心比对避免单位写法漂移
    raw_sourced = " ".join(" ".join(str(r.get(k, "")) for k in _FIELDS) for r in rows)
    # 出处白名单只含事实表与原稿/旁白，绝不含 spec 本身（否则画面数字自我背书）
    if text is not None:
        raw_sourced += " " + _as_text(text)
    if narration is not None:
        raw_sourced += " " + _as_text(narration)
    sourced_nums = set(_NUMBER_TOKEN.findall(raw_sourced))
    sourced_cores = {re.sub(r"[^0-9.]", "", n) for n in sourced_nums if re.sub(r"[^0-9.]", "", n)}
    rendered = []
    if spec is not None:
        rendered.append(("spec", json.dumps(spec, ensure_ascii=False)))
    if narration is not None:
        rendered.append(("narration", _as_text(narration)))
    for src_name, chunk in rendered:
        for num in sorted(set(_NUMBER_TOKEN.findall(chunk))):
            core = re.sub(r"[^0-9.]", "", num)
            if num not in sourced_nums and (not core or core not in sourced_cores):
                add(errors, "fact_number_unsourced",
                    f"{src_name} 中数字「{num}」在事实表与原稿均无出处", source=src_name, number=num)

    ok = not errors and (not strict or not warnings)
    rec = {
        "schema": FACTS_SCHEMA,
        "check": "事实清单与版本化出处溯源",
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "limits": cfg,
        "ok": ok,
        "all_ok": ok,
        "strict": bool(strict),
        "facts": rows,
        "claims": claims,
        "errors": errors,
        "warnings": warnings,
        "summary": {
            "fact_count": len(rows),
            "claim_count": len(claims),
            "covered_claim_count": len(matched_ids),
            "error_count": len(errors),
            "warning_count": len(warnings),
            "verified_count": sum(1 for r in rows if r["status"] == "verified"),
        },
    }
    log.info("事实清单门禁：%s（条目 %d / 候选 %d / 错误 %d / 警告 %d）",
             "PASS" if ok else "FAIL", len(rows), len(claims), len(errors), len(warnings))
    return rec


def run_facts_qc(facts, *, text=None, spec=None, narration=None,
                 strict: bool = False, limits: dict | None = None) -> dict:
    """总开关别名：与 qc/narration/subtitle 等模块保持一致的命名口径。"""
    return check_facts(facts, text=text, spec=spec, narration=narration,
                       strict=strict, limits=limits)


def format_report(rec: dict) -> str:
    """生成可读纯文本报告，零 markdown 装饰符号。"""
    lines = [
        "事实清单与出处溯源门禁报告",
        f"结论: {'PASS' if rec['ok'] else 'FAIL'}",
        f"事实条目: {rec['summary']['fact_count']} 条（已核 {rec['summary']['verified_count']}）",
        f"候选事实句: {rec['summary']['claim_count']} 条（已覆盖 {rec['summary']['covered_claim_count']}）",
        f"错误: {rec['summary']['error_count']} / 警告: {rec['summary']['warning_count']}",
    ]
    for row in rec["facts"]:
        lines.append(f"  [{row['id']}] {row['status'] or '未填'} | {row['claim'][:60]} | {row['source_url'] or '无出处'} | {row['source_date'] or '无日期'}")
    for item in rec["errors"]:
        lines.append(f"  ERROR {item['code']}: {item['detail']}")
    for item in rec["warnings"]:
        lines.append(f"  WARN  {item['code']}: {item['detail']}")
    return "\n".join(lines)


def dump_report(rec: dict, out, *, as_json: bool = False) -> Path:
    """把回执写盘（.json 输出结构化字典，其余输出可读文本）。"""
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(rec, ensure_ascii=False, indent=2) if as_json else format_report(rec)
    path.write_text(text + "\n", encoding="utf-8")
    log.info("事实清单回执已写入：%s", path)
    return path
