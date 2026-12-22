# -*- coding: utf-8 -*-
"""确定性可证伪：出图 manifest + 重渲比对模块。

借鉴竞品 LeClap（render 产出 manifest / verify --rerender 重渲比对）与
HyperFrames（同一输入逐帧一致、可 diff、可寻址重渲），把 viralpipe 的
「确定性」从一句口号升级成第三方可复现、可证伪的承诺：

1. 出图时把「输入 spec + 环境指纹（Pillow 版本 / 字体文件指纹）+ 每张 PNG 的
   sha256/尺寸/字节数」固化进 manifest.json；
2. 校验时先查文件在不在、hash 对不对、环境变没变；
3. --rerender 时用同一份 spec 重新渲染到临时目录，逐张比对 sha256，
   证明「同一输入必得同一输出」——字体或 Pillow 版本变化会立刻暴露为
   env_ok=False / rerender_ok=False。

设计约束：全用标准库 hashlib/json/tempfile/pathlib/importlib.metadata，
禁用 os 库（文件操作一律 pathlib），不碰任何密钥；逐行注释 + 多日志输出。
审计字段 created_at 不参与重渲比对（重渲只逐张比对产物 sha256）。
"""
import hashlib  # 产物摘要：确定性可证伪的核心（同一输入 → 同一 sha256）
import json  # manifest 序列化：ensure_ascii=False 保留中文可读
import logging  # 多日志输出，便于无人值守时按时间戳排查
import tempfile  # 重渲到系统临时目录，绝不覆盖被校验的原始产物
from datetime import datetime  # 仅用于审计时间戳，不参与确定性比对
from importlib.metadata import PackageNotFoundError, version  # 读 Pillow 版本做环境指纹
from pathlib import Path  # 全部文件操作走 pathlib，禁用 os 库

# 统一日志格式：与各模块保持一致
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.manifest")

# manifest 结构版本：字段语义变化时递增，verify 据此拒绝比对不兼容的旧档
SCHEMA = "viralpipe.manifest/1.0"


def _sha256(path: Path) -> str:
    """计算文件 sha256（分块读，兼容大图，不一次性载入内存）。"""
    h = hashlib.sha256()  # 初始化摘要对象
    with Path(path).open("rb") as f:  # 只读二进制打开，pathlib 风格
        for chunk in iter(lambda: f.read(65536), b""):  # 64KB 分块迭代到 EOF
            h.update(chunk)  # 逐块喂给摘要
    return h.hexdigest()  # 返回 64 位十六进制摘要


def env_fingerprint() -> dict:
    """采集影响出图像素的环境指纹：库版本 + Pillow 版本 + 字体文件 size/mtime_ns。

    字体是确定性出图的最大变量——换字体文件像素必变，故把微软雅黑两个 ttf/ttc
    的字节数与纳秒级修改时间也记进 manifest；重渲前比对可第一时间定位「图变了」
    是内容变了还是环境变了。
    """
    # 延迟导入：避免模块层就加载 PIL，加快 --help / 纯校验响应
    from viralpipe import __version__  # 库版本
    from viralpipe.draw import FONT_BOLD, FONT_REG  # 字体路径常量（跨平台由 draw 兜底）

    try:
        pillow_ver = version("Pillow")  # 正式安装的 Pillow 版本号
    except PackageNotFoundError:
        pillow_ver = "unknown"  # 极少数环境元数据缺失时降级标记，不抛错

    fonts = {}  # 字体指纹表：键=文件名，值={字节数, 纳秒修改时间}
    for fp in (FONT_REG, FONT_BOLD):  # 常规 / 加粗两套字体都记录
        f = Path(fp)  # 字符串路径转 Path
        if f.exists():  # 字体存在才记（Linux 走兜底字体时路径不同）
            st = f.stat()  # 取文件元数据
            fonts[f.name] = {"bytes": st.st_size, "mtime_ns": st.st_mtime_ns}
    # 返回完整环境指纹（顺序稳定：dict 按插入序）
    return {"viralpipe": __version__, "pillow": pillow_ver, "fonts": fonts}


def normalize_spec(cover_title, cover_subtitle, cover_steps, steps, pitfalls,
                   themes=None, sizes=None) -> dict:
    """把出图输入归一成可 JSON 序列化、可重放的确定性 spec。

    :param cover_title/cover_subtitle/cover_steps: 封面三要素
    :param steps: [(步骤标题, 操作说明), ...]
    :param pitfalls: 避坑提示文本列表
    :param themes: 主题名列表；None 取 draw 的 THEME_ORDER 默认值
    :param sizes: 尺寸预设列表；None 取 ("16:9",)
    :return: 规范化 spec dict（steps 转 list[list]，全部元素转 str 防 JSON 类型漂移）
    """
    from viralpipe.draw import THEME_ORDER  # 延迟导入默认主题顺序

    # 全部字段强制转 str / list[str]，保证 normalize 后 dict 结构唯一
    return {
        "cover_title": str(cover_title),
        "cover_subtitle": str(cover_subtitle),
        "cover_steps": [str(x) for x in cover_steps],
        "steps": [[str(t), str(d)] for t, d in steps],
        "pitfalls": [str(x) for x in pitfalls],
        "themes": [str(x) for x in (THEME_ORDER if themes is None else themes)],
        "sizes": [str(x) for x in (("16:9",) if sizes is None else sizes)],
    }


def render_from_spec(spec: dict, out_dir: Path | str, name: str) -> list[Path]:
    """按 spec 渲染一批图（复用 draw_all_themes，不写 manifest），返回按文件名排序的路径。

    :param spec: normalize_spec 产出的规范化 dict
    :param out_dir: 输出目录（不存在则创建）
    :param name: 产物基名（不含扩展名）
    :return: 生成的 PNG 路径列表（文件名升序，便于重渲逐张对齐比对）
    """
    from viralpipe.draw import draw_all_themes  # 延迟导入 PIL 绘制逻辑

    out_dir = Path(out_dir)  # 统一 Path
    out_dir.mkdir(parents=True, exist_ok=True)  # 幂等建目录
    base = out_dir / f"{name}.png"  # draw_all_themes 按基名派生各主题/尺寸文件名
    files = draw_all_themes(
        spec["cover_title"], spec["cover_subtitle"], spec["cover_steps"],
        [(t, d) for t, d in spec["steps"]], spec["pitfalls"], base,
        themes=spec["themes"], sizes=spec["sizes"],
    )
    files = sorted(files, key=lambda p: p.name)  # 文件名升序，重渲对齐稳定
    log.info("按 spec 渲染完成：%d 张图（name=%s）", len(files), name)
    return files


def _file_record(path: Path, base: Path) -> dict:
    """把一张产物固化为 manifest 中的一条记录（路径/sha256/尺寸/字节数）。"""
    from PIL import Image  # 延迟导入，仅读图像头取尺寸

    p = Path(path)  # 统一 Path
    data = p.read_bytes()  # 读全部字节用于摘要与字节数（出图一般几十 KB，可接受）
    with Image.open(p) as im:  # 只读打开图像头
        w, h = im.size  # 取像素尺寸
    # 相对 base 的路径用于重渲后按文件名对齐；跨目录时退回文件名
    rel = p.relative_to(base).as_posix() if p.is_relative_to(base) else p.name
    return {
        "path": rel,
        "sha256": hashlib.sha256(data).hexdigest(),  # 字节摘要：确定性的硬证据
        "size": [int(w), int(h)],  # 像素尺寸，防止「hash 对但尺寸被元数据欺骗」
        "bytes": len(data),  # 字节数，便于快速肉眼核对
    }


def build_manifest(spec: dict, files: list[Path], out_dir: Path | str,
                   name: str) -> dict:
    """由 spec + 已渲染文件构建 manifest dict（不落盘，便于单测独立断言）。"""
    base = Path(out_dir)  # 产物基准目录
    records = [_file_record(p, base) for p in files]  # 逐张算记录
    from viralpipe import __version__  # 库版本写进 manifest 便于追溯
    manifest = {
        "schema": SCHEMA,  # 结构版本
        "created_at": datetime.now().isoformat(timespec="seconds"),  # 审计时间（不参与比对）
        "tool_version": __version__,  # 生成时库版本
        "env": env_fingerprint(),  # 环境指纹（Pillow/字体）
        "name": name,  # 产物基名（重渲要用同名派生相同文件名）
        "spec": spec,  # 完整输入（可重放的核心）
        "files": records,  # 逐产物摘要
    }
    log.info("manifest 已构建：schema=%s 产物=%d 张 env=%s",
             SCHEMA, len(records), manifest["env"])
    return manifest


def render_tracked(spec: dict, out_dir: Path | str, name: str,
                   manifest_name: str = "manifest.json",
                   qc_check: bool = False) -> Path:
    """出图并落 manifest.json（render 侧主入口）。

    :param qc_check: True 时顺带跑 qc.run_qc（版面 + 产物文件级），把质检报告写进 manifest["qc"]
    :return: manifest.json 路径
    """
    out_dir = Path(out_dir)  # 统一 Path
    out_dir.mkdir(parents=True, exist_ok=True)  # 幂等建目录
    files = render_from_spec(spec, out_dir, name)  # 先出图
    manifest = build_manifest(spec, files, out_dir, name)  # 再算摘要
    if qc_check:  # 交付前自动验收：把可证伪指标固化进 manifest
        from viralpipe.qc import run_qc  # 延迟导入，避免无质检场景加载测量逻辑
        manifest["qc"] = run_qc(spec=spec, files=files)  # 版面 + 产物双检
        log.info("manifest 已附质检报告：all_ok=%s", manifest["qc"]["all_ok"])
    mp = out_dir / manifest_name  # manifest 落盘路径
    mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info("manifest 已落盘：%s", mp)
    return mp


def verify(manifest_path: Path | str, rerender: bool = False,
           qc_check: bool = False) -> dict:
    """校验 manifest：文件存在 / hash 一致 / 环境一致，可选重渲比对 + 质检。

    :param manifest_path: manifest.json 路径
    :param rerender: True 时用 spec 在临时目录重渲，逐张比对 sha256（可证伪核心）
    :param qc_check: True 时按 spec 跑可证伪质检，追加 qc_ok 布尔检查项
    :return: {检查项: bool}，含 all_ok 总开关；全部 True 才算通过
    """
    mp = Path(manifest_path)  # 统一 Path

    # 1. 读 manifest：不可读 / 非法 JSON 直接短路返回失败
    try:
        manifest = json.loads(mp.read_text(encoding="utf-8"))  # UTF-8 读取中文 spec
    except (OSError, ValueError) as e:
        log.error("manifest 读取失败：%s（%s）", mp, e)
        return {"readable": False, "all_ok": False}

    checks = {"readable": True}  # 初始化检查表
    # 2. schema 版本兼容检查
    checks["schema_ok"] = manifest.get("schema") == SCHEMA
    if not checks["schema_ok"]:
        log.error("manifest schema 不兼容：%r（期望 %s）", manifest.get("schema"), SCHEMA)

    spec = manifest.get("spec", {})  # 取回输入 spec
    records = manifest.get("files", [])  # 取回逐产物记录
    base = mp.parent  # 产物相对此目录

    # 3. 文件存在性 + sha256 一致性：任何一个失败都记 False，不提前跳出（一次看全）
    present = bool(records)  # 无产物记录也算失败
    hashes_ok = bool(records)
    for rec in records:
        p = base / rec["path"]  # 解析产物路径
        if not p.exists():  # 文件缺失
            log.error("产物缺失：%s", p)
            present = False
            hashes_ok = False
            continue
        actual = _sha256(p)  # 重算摘要
        if actual != rec["sha256"]:  # hash 不符 = 产物被改动
            log.error("产物被改动：%s（期望 %s，实得 %s）",
                      p, rec["sha256"][:16], actual[:16])
            hashes_ok = False
    checks["files_present"] = present
    checks["hashes_ok"] = hashes_ok

    # 4. 环境指纹一致性：Pillow/字体变了，重渲必不一致，提前给出诊断信号
    cur_env = env_fingerprint()  # 采集当前环境
    checks["env_ok"] = cur_env == manifest.get("env")
    if not checks["env_ok"]:
        log.warning("环境指纹变化：manifest=%s 当前=%s",
                    manifest.get("env"), cur_env)

    # 5. 重渲比对（可证伪核心）：同 spec 在临时目录重渲，逐张按文件名对齐比 sha256
    if rerender:
        checks["rerender_ok"] = _rerender_compare(manifest, records)
    else:
        checks["rerender_ok"] = None  # 未执行，明确标记 None 而非 False

    # 6. 可选质检（可证伪指标集）：按当前 spec 重跑版面检查，spec 被改也能抓
    qc_report = None
    if qc_check:
        from viralpipe.qc import run_qc  # 延迟导入
        qc_report = run_qc(spec=spec)
        checks["qc_ok"] = qc_report["all_ok"]

    # 7. 总开关：忽略 None（未执行的项），其余全部 True 才 all_ok
    checks["all_ok"] = all(v is None or v is True
                           for k, v in checks.items() if k != "all_ok")
    log.info("manifest 校验完成：%s（all_ok=%s）", checks, checks["all_ok"])
    # 质检报告作为附加字段返回（不混进 bool 检查表，避免污染 all_ok 计算）
    if qc_report is not None:
        checks["qc"] = qc_report
    return checks


def _rerender_compare(manifest: dict, records: list[dict]) -> bool:
    """用 manifest.spec 在临时目录重渲，按文件名对齐逐张比对 sha256。"""
    spec = manifest.get("spec")  # 取回完整输入
    name = manifest.get("name", "rerender")  # 用同名派生相同文件名
    if not spec:  # spec 缺失无法重渲
        log.error("manifest 缺 spec，无法重渲比对")
        return False
    # 期望表：文件名 → 记录中的 sha256
    expected = {Path(r["path"]).name: r["sha256"] for r in records}
    with tempfile.TemporaryDirectory() as td:  # 临时目录，自动清理，绝不覆盖原产物
        tmp = Path(td)  # 转 Path
        try:
            fresh = render_from_spec(spec, tmp, name)  # 同 spec 重渲
        except Exception as e:  # 渲染异常（字体丢失/参数非法等）判失败并记日志
            log.error("重渲失败：%s", e)
            return False
        # 实得表：文件名 → 重渲产物 sha256
        actual = {p.name: _sha256(p) for p in fresh}
    # 逐张对齐：文件名集合与每张 hash 都必须完全一致
    if expected != actual:
        # 打印差异项，方便定位是哪一张图不确定
        for fn in sorted(set(expected) | set(actual)):
            e = expected.get(fn)
            a = actual.get(fn)
            if e != a:
                log.error("重渲不一致：%s（期望 %s，实得 %s）",
                          fn, (e or "缺失")[:16], (a or "缺失")[:16])
        return False
    log.info("重渲比对通过：%d 张图逐张 sha256 一致，确定性可证伪", len(expected))
    return True
