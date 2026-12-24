# -*- coding: utf-8 -*-
"""原文块账本：输入 → 字幕/口播/图内文字逐块对账，防漏字与格式残留（阶段 16）。

借鉴 article2media「原文块账本」工程实践：曾有「斜体紧挨粗斜体」残留一个 `*`
被账本拦下并固化为自测用例。它比单点指标更底层——保证源内容的每一个有效字
都被下游产物按序承接，不丢字、不串块、不残留 markdown/HTML 标记。

设计取向（对齐「确定性生产流水线」定位）：
- 纯标准库、零模型零显卡零网络，判定完全确定、可重复；
- 把「原文块」与「产物块」都归一成有效字流（只保留字母/数字/汉字），标点空白
  与屏幕词/发音词双轨的措辞差异不造成误报；
- 逐块顺序对账（前向游标），既能发现整块丢失，也能指出丢在第几块、丢了哪些字；
- 格式残留单独查：目标里出现源文没有的 `*`/反引号/尖括号标签等即预警；
- 每块可按 id 显式标记「允许省略」（如投票互动、版权声明不进口播）。

对外入口：
1. `as_blocks`：把 str / list / dict / Path 归一成带 id 的原文块列表；
2. `as_chunks`：把字幕时间轴 / 旁白 / manifest spec / 视频配置归一成产物块列表；
3. `reconcile`：逐块顺序对账，返回逐块明细与覆盖率；
4. `run_ledger_qc`：多产物流总开关，输出统一错误-警告分级报告；
5. `format_report` / `dump_report`：可读文本报告与 JSON 报告落盘。

设计约束：禁用 os 库（文件操作一律 pathlib）、逐行注释 + 多日志输出、密钥零涉及。
"""
import json  # 报告与 JSON 源/目标序列化，ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于无人值守时按时间戳排查
import re  # 识别 markdown/HTML 残留标记与纯 HTML 判定
from html.parser import HTMLParser  # 标准库解析 HTML 块级文本，零第三方依赖
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.ledger")

# 报告结构版本：字段语义变化时递增，便于下游按版本解析
LEDGER_SCHEMA = "viralpipe.ledger/1.0"

# 账本默认指标集（全部可由调用方覆盖）
LEDGER_METRICS = {
    "min_coverage": 0.0,       # 最低覆盖率门槛（0=不单独设门槛，由逐块错误把关）
    "max_missing_preview": 40, # 单条问题里最多展示多少个漏字，防止报告过长
    "max_candidates": 200,     # 单块最多扫描多少个候选起点，保证长文确定性耗时
}

# 需要在下游产物里警惕的 markdown / HTML 残留标记（源文没有却冒出来即预警）
_MARKER_RE = re.compile(
    r"(\*\*|__|`|<[a-zA-Z/][^>]*>|&nbsp;|&amp;|&lt;|&gt;|\[[^\]]*\]\([^)]*\))"
)

# 判定一段文本是否应按 HTML 解析（含常见成对标签）
_HTML_TAG_RE = re.compile(r"</?(?:p|div|section|h[1-6]|li|pre|blockquote|table|tr|td|br)\b[^>]*>", re.I)

# HTML 块级标签集合：遇到这些标签结束时产出一块文本
_BLOCK_TAGS = frozenset({"p", "div", "section", "h1", "h2", "h3", "h4", "h5", "h6",
                         "li", "pre", "blockquote", "tr", "td", "th", "article"})


class _BlockHTMLParser(HTMLParser):
    """标准库 HTMLParser 子类：只收集块级文本，跳过 script/style 与注释。"""

    def __init__(self):
        """初始化缓冲与跳过标志。"""
        super().__init__(convert_charrefs=True)  # 自动解实体（&nbsp; 等）
        self.blocks = []      # 收集到的块级文本
        self._buf = []        # 当前块文本片段
        self._skip = 0        # 处于 script/style 内部时的嵌套深度计数

    def handle_starttag(self, tag, attrs):
        """进入 script/style 时打开跳过计数；块级起始标签前先收尾上一缓冲。"""
        t = tag.lower()  # 统一小写
        if t in ("script", "style"):  # 非正文内容
            self._skip += 1
        elif t in _BLOCK_TAGS and self._buf:  # 新块开始前，先把已有文本落块
            self._flush()

    def handle_endtag(self, tag):
        """块级结束标签收尾一块；离开 script/style 时减跳过计数。"""
        t = tag.lower()  # 统一小写
        if t in ("script", "style") and self._skip > 0:  # 退出跳过区
            self._skip -= 1
        elif t in _BLOCK_TAGS:  # 块级结束：落块
            self._flush()

    def handle_data(self, data):
        """收集正文文本（跳过 script/style）。"""
        if self._skip == 0:  # 不在跳过区才收集
            self._buf.append(data)

    def _flush(self):
        """把当前缓冲拼成一块并清空（空块忽略）。"""
        text = "".join(self._buf).strip()  # 去首尾空白
        self._buf = []  # 清空缓冲
        if text:  # 非空才落块
            self.blocks.append(text)

    def finish(self):
        """解析结束后收尾最后一块，返回块列表。"""
        self._flush()
        return self.blocks


def effective(text) -> str:
    """提取有效字流：只保留字母/数字/汉字，剔标点、空白与格式符号。

    Python 的 str.isalnum() 对 CJK 汉字与英文字母、数字均为 True，
    对标点、空白、markdown 符号均为 False，口径确定且跨平台一致。

    :param text: 任意文本（None 视为空串）
    :return: 有效字串（顺序与原文一致）
    """
    return "".join(ch for ch in str(text or "") if ch.isalnum())


def _split_lines(text: str) -> list[str]:
    """纯文本切块：空行分段，单行按行切（保留原文顺序，忽略空行）。"""
    raw = str(text or "")  # 统一字符串
    blocks = []  # 结果列表
    for para in re.split(r"\n\s*\n", raw):  # 先按空行切段
        for line in para.splitlines():  # 再按行切，防止一整段挤成一块
            s = line.strip()  # 去首尾空白
            if s:  # 忽略空行
                blocks.append(s)
    return blocks


def _read_input(value, label: str):
    """把 Path 读成文本/JSON，非 Path 原样返回；读取失败归 ValueError。"""
    if isinstance(value, Path):  # 传了路径
        try:
            raw = value.read_text(encoding="utf-8")  # 统一 UTF-8
        except OSError as e:
            raise ValueError(f"{label} 读取失败: {value} ({e})") from e
        if value.suffix.lower() == ".json":  # JSON 文件尝试解析
            try:
                return json.loads(raw)
            except ValueError as e:
                raise ValueError(f"{label} JSON 解析失败: {value} ({e})") from e
        return raw
    return value


def _item_text(item) -> tuple[str, bool]:
    """从单块对象提取 (文本, 是否显式允许省略)，兼容 str/dict 常见字段。"""
    if isinstance(item, str):  # 纯字符串块
        return item.strip(), False
    if isinstance(item, dict):  # 字典块：按优先级取文本字段
        head = str(item.get("heading") or item.get("title") or "").strip()
        body = str(item.get("body") or "").strip()
        # writer 的 sections 常是 heading + body 组合，两者都要承接，不能只取 body
        if head or body:
            joined = (head + " " + body).strip() if head and body else (head or body)
            return joined, bool(item.get("optional", False))
        for key in ("text", "content", "narration", "subtitle"):
            if isinstance(item.get(key), str) and item[key].strip():
                # 允许 dict 里带可选标记（如投票卡不进口播）
                return item[key].strip(), bool(item.get("optional", False))
    return "", False  # 其他类型忽略（不静默丢字：调用方会看到块数不符）


def as_blocks(source) -> list[dict]:
    """把原文归一成带 id 的块列表。

    支持：纯文本（空行/换行切块）、HTML 字符串（块级解析）、JSON 文件、
    list[str|dict]、dict（含 blocks/sections/paras/narration/text 键）。

    :param source: 原文输入（str / list / dict / Path）
    :return: [{"id": "b1", "text": "...", "optional": False}, ...]
    """
    src = _read_input(source, "原文")  # Path 先读成文本/JSON
    if src is None:  # 空输入直接返回空列表
        return []
    if isinstance(src, str):  # 字符串：判 HTML 或纯文本
        if _HTML_TAG_RE.search(src):  # HTML：用标准库解析器抽块级文本
            parser = _BlockHTMLParser()
            parser.feed(src)
            texts = parser.finish()
        else:  # 纯文本：空行/换行切块
            texts = _split_lines(src)
    elif isinstance(src, dict):  # 字典：取常见块容器字段
        container = None  # 先找数组型容器
        for key in ("blocks", "sections", "paras", "paragraphs", "items"):
            if isinstance(src.get(key), list):
                container = src[key]
                break
        if container is None:  # 没有数组容器，取单值文本字段
            texts = _split_lines(str(src.get("narration") or src.get("text") or ""))
        else:
            texts = container
    elif isinstance(src, (list, tuple)):  # 列表直接用
        texts = list(src)
    else:
        raise ValueError(f"不支持的原文类型: {type(src).__name__}")
    blocks = []  # 归一化结果
    for i, item in enumerate(texts, 1):  # 逐块提取
        text, optional = _item_text(item)  # 取文本与可选标记
        if not text:  # 空块跳过
            continue
        bid = f"b{i}"  # 稳定编号（按原文出现顺序）
        if isinstance(item, dict) and item.get("id"):  # 尊重调用方自定义 id
            bid = str(item["id"])
        blocks.append({"id": bid, "text": text, "optional": optional})
    log.info("原文块账本：原文归一 %d 块，有效字 %d",
             len(blocks), len(effective("".join(b["text"] for b in blocks))))
    return blocks


def as_chunks(target) -> list[dict]:
    """把下游产物归一成带标签的块列表。

    支持：字幕时间轴（list[dict] 或 {"captions"/"segments"/"subtitles": [...]}）、
    旁白文本、manifest spec（cover_title/cover_subtitle/steps/pitfalls）、
    视频配置（segments[].narration / subtitle / lines）、Path（txt/json）。

    :param target: 产物输入
    :return: [{"label": "字幕#1", "text": "..."}, ...]
    """
    obj = _read_input(target, "产物")  # Path 先读成文本/JSON
    if obj is None:  # 未提供该产物流
        return []
    chunks = []  # 归一化结果
    if isinstance(obj, str):  # 纯文本按行切块
        for i, line in enumerate(_split_lines(obj), 1):
            chunks.append({"label": f"文本#{i}", "text": line})
    elif isinstance(obj, (list, tuple)):  # 数组：逐项取文本
        for i, item in enumerate(obj, 1):
            if isinstance(item, dict) and ("narration" in item or "lines" in item):
                # 视频配置 segment：同时展开字幕/旁白/画面行，不丢任何一个字段
                for key in ("subtitle", "narration"):
                    if isinstance(item.get(key), str) and item[key].strip():
                        chunks.append({"label": f"块#{i}.{key}", "text": item[key].strip()})
                for j, line in enumerate(item.get("lines") or [], 1):
                    if line:
                        chunks.append({"label": f"块#{i}.lines#{j}", "text": str(line)})
            else:  # 字幕时间轴或普通块：按字段优先级取一项
                text, _ = _item_text(item)
                if text:
                    chunks.append({"label": f"块#{i}", "text": text})
    elif isinstance(obj, dict):  # 字典：按用途展开
        # 1) 字幕/时间轴包装
        for key in ("captions", "subtitles", "segments"):
            if isinstance(obj.get(key), list) and key != "segments":
                for i, item in enumerate(obj[key], 1):
                    text, _ = _item_text(item)
                    if text:
                        chunks.append({"label": f"{key}#{i}", "text": text})
                return chunks
        # 2) manifest spec：封面/步骤/避坑逐字段展开（确定性顺序）
        if "cover_title" in obj and "steps" in obj:
            for key in ("cover_title", "cover_subtitle"):
                if obj.get(key):
                    chunks.append({"label": key, "text": str(obj[key])})
            for key in ("cover_steps",):
                for i, item in enumerate(obj.get(key) or [], 1):
                    text, _ = _item_text(item)
                    if text:
                        chunks.append({"label": f"{key}#{i}", "text": text})
            for i, step in enumerate(obj.get("steps") or [], 1):
                if isinstance(step, (list, tuple)):  # [标题, 说明]
                    for j, part in enumerate(step, 1):
                        text, _ = _item_text(part)
                        if text:
                            chunks.append({"label": f"steps#{i}.{j}", "text": text})
                else:  # 单字符串步骤
                    text, _ = _item_text(step)
                    if text:
                        chunks.append({"label": f"steps#{i}", "text": text})
            for i, item in enumerate(obj.get("pitfalls") or [], 1):
                text, _ = _item_text(item)
                if text:
                    chunks.append({"label": f"pitfalls#{i}", "text": text})
            return chunks
        # 3) 视频配置（segments 里含 subtitle / narration / lines）
        if isinstance(obj.get("segments"), list):
            for i, seg in enumerate(obj["segments"], 1):
                if not isinstance(seg, dict):
                    continue
                for key in ("subtitle", "narration"):
                    if seg.get(key):
                        chunks.append({"label": f"segments#{i}.{key}", "text": str(seg[key])})
                for j, line in enumerate(seg.get("lines") or [], 1):
                    if line:
                        chunks.append({"label": f"segments#{i}.lines#{j}", "text": str(line)})
            return chunks
        # 4) 单值文本字段兜底
        for key in ("text", "narration", "subtitle", "content"):
            if isinstance(obj.get(key), str) and obj[key].strip():
                chunks.append({"label": key, "text": obj[key].strip()})
                break
    else:
        raise ValueError(f"不支持的产物类型: {type(obj).__name__}")
    return chunks


def _marker_hits(text: str) -> list[str]:
    """统计文本里的 markdown/HTML 残留标记（用于格式残留预警）。"""
    return _MARKER_RE.findall(str(text or ""))


def _greedy_align(need: str, joined: str, start: int, max_gap: int) -> tuple:
    """从给定起点左到右贪心对齐一个源块，允许有限目标插入/源文漏字。

    与全局序列对齐（SequenceMatcher）相比，贪心局部对齐不会为了抬高全局
    相似度而跨块吞掉后续原文块；游标停在「最后一个真正命中的字」之后，
    天然避免级联误报。

    :param need: 源块有效字串
    :param joined: 产物有效字流
    :param start: 候选起点
    :param max_gap: 目标侧允许跳过的最长插入串
    :return: (漏字串, 最长连续命中, 目标侧跳过字数, 末次命中位置+1)
    """
    i, j = 0, start  # 源块下标与产物流下标
    deleted, skipped = [], 0  # 源文漏字与目标侧额外插入字数
    run, max_run, last_hit = 0, 0, start  # 连续命中计数与末次命中位置
    while i < len(need) and j < len(joined):  # 逐字推进
        if need[i] == joined[j]:  # 命中：双下标前进
            last_hit, run = j + 1, run + 1
            max_run = max(max_run, run)
            i += 1
            j += 1
            continue
        # 当前源字在目标侧没直接命中：在 max_gap 窗口内找它的下一次出现
        found = -1  # 相对偏移
        limit = min(max_gap, len(joined) - j - 1)  # 有界前瞻（留足下标空间）
        for k in range(1, limit + 1):  # 逐位查找
            if joined[j + k] == need[i]:
                found = k
                break
        if found > 0:  # 目标侧多出插入词：跳过但不记源文漏字
            skipped += found
            j += found
            run = 0  # 连续命中打断
        else:  # 源文该字确实没进产物：记漏字，目标下标不动
            deleted.append(need[i])
            i += 1
            run = 0
    if i < len(need):  # 目标流已尽，剩余源字全算漏字
        deleted.extend(need[i:])
    return "".join(deleted), max_run, skipped, last_hit


def _align_block(need: str, joined: str, owners: list[str], pos: int,
                 m: dict, later_blocks: list[str]) -> tuple[str, str, list[str], int, int]:
    """非连续匹配时精确定位漏字：有界贪心对齐，找出「丢了哪几个字」。

    先用前向 find 尝试精确连续匹配；若跳过区里已包含后续原文块的内容，
    说明这对块发生了顺序倒置，不认这个匹配。精确匹配失败则在游标附近的
    有限候选起点上做有界贪心对齐，按「漏字最少 → 插入最少 → 起点最早」
    确定性择优，并要求至少连续命中 3 字防误对齐。

    :param need: 当前源块有效字串
    :param joined: 产物有效字流
    :param owners: 每个字所属产物块标签
    :param pos: 前向游标
    :param m: 指标字典
    :param later_blocks: 其余源块的有效字串（用于顺序倒置检测）
    :return: (status, missing, chunks, next_pos, matched_at)
    """
    found = joined.find(need, pos)  # 精确连续匹配
    if found >= 0:  # 命中：先排除顺序倒置（跳过的区域里不得含后续整块）
        skipped = joined[pos:found]  # 被跳过的产物字
        inverted = any(lb and lb in skipped for lb in later_blocks)  # 后续块跑到前面
        if not inverted:  # 顺序正常才算完整承接
            span = owners[found:found + len(need)]
            chunks = sorted(set(span), key=span.index)
            return "ok", "", chunks, found + len(need), found
    # 有界贪心对齐：候选起点限制在游标附近，避免吞掉别的块
    max_gap = max(4, min(12, len(need) // 4))  # 目标侧允许跳过的插入长度（防跨块吞并）
    end = min(len(joined), pos + int(m["max_candidates"]))  # 候选起点上界
    min_run = 3 if len(need) >= 3 else len(need)  # 至少连续命中 3 字才认作同一块
    best = None  # (score, start, deleted, last_hit)
    for start in range(pos, end):  # 逐候选起点
        deleted, max_run, skipped, last_hit = _greedy_align(need, joined, start, max_gap)
        if max_run < min_run:  # 连续命中太短，视作不同块（防「乙内容」误贴「丙内容」）
            continue
        # 总偏差（源文漏字 + 目标插入）最少优先，同分时漏字更少、起点更早胜出
        score = (-(len(deleted) + skipped), -len(deleted), -start)
        if best is None or score > best[0]:  # 更优对齐胜出
            best = (score, start, deleted, last_hit)
    if best is None or not best[2]:  # 无候选或对齐没检出漏字
        return "missing", need, [], pos, pos
    _, start, deleted, last_hit = best  # 拆最优结果
    span = owners[start:last_hit]  # 已承接部分覆盖的产物块
    chunks = sorted(set(span), key=span.index)
    status = "partial" if len(deleted) < len(need) else "missing"
    # 游标停在末次命中之后，绝不越过尚未对齐的后续块
    return status, deleted, chunks, max(last_hit, pos + 1), start


def reconcile(source_blocks: list[dict], target_chunks: list[dict],
              allow_omit=None, metrics: dict = None) -> dict:
    """逐块顺序对账：源文每个有效字都必须按序出现在产物流里。

    算法（完全确定、O(块数 × 候选数 × 块长)）：
    1. 把产物块拼成一条有效字流，并记住每个字所属的块标签；
    2. 用前向游标 pos 保证源块承接顺序（不串块、不倒置）；
    3. 对每块源文优先做精确连续匹配；失败则在有限候选起点里取最长公共前缀，
       精确指出「丢在第几块、丢了哪些字」；
    4. 源文没有的标记却出现在产物里 → 格式残留预警。

    :param source_blocks: as_blocks 产出的原文块列表
    :param target_chunks: as_chunks 产出的产物块列表
    :param allow_omit: 允许省略的块 id 集合（或布尔 True 表示全部可选）
    :param metrics: 指标覆盖字典
    :return: {"rows", "blocks_total", "blocks_ok", "blocks_missing", "blocks_omitted",
              "source_chars", "matched_chars", "missing_chars", "coverage",
              "residual_markers", "ok"}
    """
    m = dict(LEDGER_METRICS)  # 复制默认指标
    for key, val in (metrics or {}).items():  # 逐项覆盖
        if key not in m:  # 未知键直接报错不静默忽略
            raise ValueError(f"未知账本指标: {key}")
        m[key] = val
    omit = set() if allow_omit is None else (set(allow_omit) if not isinstance(allow_omit, bool) else allow_omit)
    # 1) 构建产物有效字流 + 字→块标签映射
    stream, owners = [], []  # 有效字列表与对应块标签
    for chunk in target_chunks:  # 逐产物块展开
        label = chunk.get("label", "?")  # 块标签
        for ch in effective(chunk.get("text", "")):  # 逐有效字登记
            stream.append(ch)
            owners.append(label)
    joined = "".join(stream)  # 便于 find 连续匹配
    pos, rows = 0, []  # 前向游标与逐块明细
    source_chars = matched_chars = 0  # 累计字数统计（只统计必须承接的块）
    # 预计算每块有效字串，便于顺序倒置检测
    eff = [effective(b.get("text", "")) for b in source_blocks]
    for i, block in enumerate(source_blocks):  # 逐块对账
        bid = block.get("id", "?")  # 块 id
        need = eff[i]  # 本块有效字串
        if not need:  # 空块跳过
            continue
        # 显式允许省略的块：记 omitted，不占游标也不计入覆盖率分母
        if omit is True or (bid in omit) or block.get("optional"):
            rows.append({"id": bid, "status": "omitted", "source": block["text"],
                         "effective_chars": len(need), "chunks": [],
                         "missing": "", "missing_count": 0})
            continue
        source_chars += len(need)  # 累计必须承接的源文有效字
        later = [x for x in eff[i + 1:] if x]  # 后续必承接块
        status, missing, chunks, next_pos, matched_at = _align_block(
            need, joined, owners, pos, m, later)  # 顺序对齐 + 漏字定位
        pos = next_pos  # 游标推进
        matched_chars += len(need) - len(missing)  # 累计已承接字数
        rows.append({"id": bid, "status": status, "source": block["text"],
                     "effective_chars": len(need), "chunks": chunks,
                     "missing": missing[:int(m["max_missing_preview"])],
                     "missing_count": len(missing), "matched_at": matched_at})
        if missing:  # 有漏字打警告日志
            log.warning("账本漏字：块 %s 丢失 %d 字 → %s",
                        bid, len(missing), missing[:20])
    # 2) 格式残留检测：产物里冒出源文没有的 markdown/HTML 标记
    src_raw = "".join(b["text"] for b in source_blocks)  # 源文原样串
    src_markers = _marker_hits(src_raw)  # 源文已有标记（不算残留）
    residual = []  # 残留明细
    for i, chunk in enumerate(target_chunks, 1):  # 逐产物块扫描
        hits = _marker_hits(chunk.get("text", ""))  # 本块标记
        extra = []  # 源文没有的标记
        for mark in hits:  # 逐标记比对（按出现次数抵消）
            if mark in src_markers:
                src_markers.remove(mark)
            else:
                extra.append(mark)
        if extra:  # 有残留
            residual.append({"label": chunk.get("label", f"块#{i}"),
                             "markers": extra, "text": chunk.get("text", "")[:80]})
            log.warning("账本格式残留：%s 出现 %s", chunk.get("label", f"块#{i}"), extra)
    coverage = round(matched_chars / source_chars, 4) if source_chars else 1.0
    missing_total = source_chars - matched_chars
    result = {
        "rows": rows, "blocks_total": len(rows),
        "blocks_ok": sum(1 for r in rows if r["status"] == "ok"),
        "blocks_missing": sum(1 for r in rows if r["status"] in ("missing", "partial")),
        "blocks_omitted": sum(1 for r in rows if r["status"] == "omitted"),
        "source_chars": source_chars, "matched_chars": matched_chars,
        "missing_chars": missing_total, "coverage": coverage,
        "residual_markers": residual,
        "ok": missing_total == 0 and not residual and coverage >= float(m["min_coverage"]),
    }
    log.info("账本对账完成：%d 块，覆盖 %d/%d 字（%.2f%%），漏字 %d，残留 %d",
             len(rows), matched_chars, source_chars, coverage * 100,
             missing_total, len(residual))
    return result


def run_ledger_qc(source, targets: dict, allow_omit=None, metrics: dict = None,
                  strict: bool = False) -> dict:
    """总开关：把原文块对账到多个产物流，输出统一错误-警告分级报告。

    :param source: 原文输入（str / list / dict / Path）
    :param targets: {"流名": 产物输入, ...}，如 {"narration": ..., "subtitles": ...}
    :param allow_omit: 允许省略的块 id 集合 / True；也可按流名给字典
    :param metrics: 指标覆盖字典
    :param strict: 警告（格式残留）也一票否决
    :return: {"schema", "metrics", "checks", "streams", "errors", "warnings", "all_ok"}
    """
    blocks = as_blocks(source)  # 原文只解析一次，保证各流对账同一基准
    if not isinstance(targets, dict) or not targets:  # 至少给一个产物流
        raise ValueError("targets 必须是非空字典，如 {'narration': ...}")
    m = dict(LEDGER_METRICS)  # 复制默认指标
    for key, val in (metrics or {}).items():  # 覆盖校验
        if key not in m:
            raise ValueError(f"未知账本指标: {key}")
        m[key] = val
    streams, errors, warnings = {}, [], []  # 分流结果、错误、警告
    for name, target in targets.items():  # 逐产物流对账
        # allow_omit 可按流名分别指定，也可全局共用
        omit = allow_omit.get(name) if isinstance(allow_omit, dict) else allow_omit
        res = reconcile(blocks, as_chunks(target), allow_omit=omit, metrics=m)
        streams[name] = res  # 保存完整对账明细
        for row in res["rows"]:  # 逐块漏字转统一错误
            if row["status"] in ("missing", "partial"):  # 整块丢或部分丢
                errors.append({
                    "severity": "error", "code": "ledger_block_" + row["status"],
                    "stream": name, "block": row["id"],
                    "detail": f"产物流 {name} 块 {row['id']} 漏 {row['missing_count']} 字"
                              f"（已承接 {','.join(row['chunks']) or '无'}）："
                              f"漏字「{row['missing']}」",
                    "suggestion": "核对上游原文块是否被截断/改写，补齐后重跑账本",
                })
        if res["coverage"] < float(m["min_coverage"]):  # 覆盖率硬门槛（可选）
            errors.append({
                "severity": "error", "code": "ledger_coverage_low", "stream": name,
                "detail": f"产物流 {name} 覆盖率 {res['coverage']:.2%}"
                          f" < 门槛 {float(m['min_coverage']):.2%}",
                "suggestion": "检查是否整段内容未进入该产物流，或把该流设为允许省略",
            })
        for item in res["residual_markers"]:  # 格式残留转警告
            warnings.append({
                "severity": "warning", "code": "ledger_residual_marker",
                "stream": name, "block": item["label"],
                "detail": f"产物流 {name} 的 {item['label']} 出现源文没有的标记"
                          f" {item['markers']}：{item['text']}",
                "suggestion": "清理 markdown/HTML 残留符号，避免成片/字幕里冒出星号或标签",
            })
    checks = {name: res["ok"] for name, res in streams.items()}  # 各流开关
    all_ok = not errors and (not warnings if strict else True)  # 总开关
    report = {
        "schema": LEDGER_SCHEMA, "metrics": m, "checks": checks,
        "streams": streams, "errors": errors, "warnings": warnings,
        "all_ok": all_ok,
    }
    log.info("原文块账本质检完成：流 %d 错误 %d 警告 %d strict=%s → %s",
             len(streams), len(errors), len(warnings), strict,
             "PASS" if all_ok else "FAIL")
    return report


def format_report(report: dict) -> str:
    """把账本报告渲染成人类可读纯文本（CLI 打印 / --report 落盘）。"""
    lines = ["viralpipe 原文块账本质检报告",
             f"schema: {report.get('schema', LEDGER_SCHEMA)}"]
    for name, ok in report.get("checks", {}).items():  # 各流开关
        res = report.get("streams", {}).get(name, {})  # 该流明细
        lines.append(f"  {name}: {'OK' if ok else 'FAIL'}"
                     f"（{res.get('blocks_ok', 0)}/{res.get('blocks_total', 0)} 块，"
                     f"覆盖 {res.get('coverage', 0):.2%}，漏字 {res.get('missing_chars', 0)}）")
    lines.append(f"错误: {len(report.get('errors', []))}  "
                 f"警告: {len(report.get('warnings', []))}")
    for item in report.get("errors", []) + report.get("warnings", []):  # 逐条明细
        sug = item.get("suggestion")
        extra = f" → 建议: {sug}" if sug else ""
        lines.append(f"  [{item['severity'].upper()}] {item['code']} "
                     f"({item.get('stream', '-')}/{item.get('block', '-')}): "
                     f"{item['detail']}{extra}")
    lines.append(f"结论: {'PASS' if report.get('all_ok') else 'FAIL'}")
    return "\n".join(lines)


def dump_report(report: dict, out=None, print_report=None) -> None:
    """落盘可选 JSON 报告与文本报告（路径为 None 时跳过）。"""
    if out:  # JSON 报告：下游流水线消费
        p = Path(out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("JSON 账本报告已落盘: %s", p)
    if print_report:  # 文本报告：人读/贴日志
        p = Path(print_report)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(format_report(report), encoding="utf-8")
        log.info("文本账本报告已落盘: %s", p)
