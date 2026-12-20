# -*- coding: utf-8 -*-
"""公众号草稿箱直发模块（P0-A）：access_token → 封面素材 media_id → 新建草稿。

三步流水（对应微信公众平台接口）：
  1. get_access_token   → GET  /cgi-bin/token（client_credential 换取访问凭据）
  2. upload_cover_image → POST /cgi-bin/material/add_material（封面走永久素材拿 media_id）
  3. create_draft       → POST /cgi-bin/draft/add（标题 + HTML 正文 + thumb_media_id）

踩坑经验（来自官方文档 + 实战约定）：
- appsecret 严禁硬编码/入库，只从环境变量 WECHAT_APPSECRET（或调用方显式传参）读取；
- access_token 有效期 7200 秒且有每日调用上限，本模块「即取即用」不做缓存调度；
- 新建草稿 title 上限 64 字符、digest 上限 120 字符，超限直接报错不静默截断；
- 草稿 thumb_media_id 只收「永久素材」media_id，临时素材会被接口拒绝；
- 全部响应按 errcode 判定成败，非 0 一律抛 WeChatAPIError（带上 errcode/errmsg）。
"""
import json  # 请求体/响应体的 JSON 编解码
import logging  # 多日志输出，便于无人值守排查
import os  # 仅用于读取环境变量（规范禁的是 os 的文件操作，文件操作全部走 pathlib）
import uuid  # 生成 multipart 上传的随机 boundary
from pathlib import Path  # 文件操作统一用 pathlib（代码规范）

# 日志双份输出（控制台 + logger），无人值守运行时好排查
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("viralpipe.wechat_draft")

# 公众平台接口根地址（api.weixin.qq.com，官方稳定域名）
API_BASE = "https://api.weixin.qq.com"
# AppID 非机密可入库：用户 2026-12-20 提供并登记 ROADMAP 备注；appsecret 永不写在这里
APPID_DEFAULT = "wx4f03327e594e30d5"
# 公众号草稿接口的硬性长度限制（字符数，一个汉字算一个字符）
MAX_TITLE = 64   # 草稿标题上限
MAX_DIGEST = 120  # 摘要上限

# 常见图片后缀 → MIME 类型（封面素材上传用；不在表里的后缀直接报错防误传）
IMAGE_MIME = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
}


class WeChatAPIError(RuntimeError):
    """微信接口返回 errcode 非 0 时统一抛出，方便上层按错误码做降级/重试。"""

    def __init__(self, errcode, errmsg):
        # 保留原始错误码与错误信息，日志与异常串里都带全
        self.errcode = errcode
        self.errmsg = errmsg
        super().__init__(f"微信接口错误 errcode={errcode} errmsg={errmsg}")


def _check(resp):
    """统一校验微信响应：errcode 存在且非 0 即抛 WeChatAPIError，否则原样返回。"""
    # 部分成功响应没有 errcode 字段（如 token/media_id 返回），视为成功
    if resp.get("errcode", 0) not in (0, None):
        log.error("微信接口报错: %s", resp)
        raise WeChatAPIError(resp.get("errcode"), resp.get("errmsg", ""))
    return resp


# ---------- 传输层（测试时 monkeypatch 这三个函数即可全流程 mock） ----------

def _get_json(url, timeout=30):
    """GET 请求并解析 JSON 响应（token 接口用）。"""
    log.info("GET %s", url.split("secret=")[0] + "secret=***")  # 日志脱敏：secret 不落日志
    from urllib import request as _req  # 延迟导入标准库，保持模块轻量
    with _req.urlopen(url, timeout=timeout) as resp:  # urlopen 非凭据请求够用
        return json.loads(resp.read().decode("utf-8"))


def _post_json(url, payload, timeout=30):
    """POST JSON 请求并解析 JSON 响应（draft/add 接口用）。"""
    log.info("POST %s payload_keys=%s", url, list(payload.keys()))
    from urllib import request as _req
    # 中文正文按 UTF-8 编码，Content-Type 必须带 charset 否则公众号端可能乱码
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = _req.Request(url, data=data, method="POST",
                       headers={"Content-Type": "application/json; charset=utf-8"})
    with _req.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _post_multipart(url, field, filename, content_type, data, timeout=60):
    """POST multipart/form-data 文件上传（material/add_material 接口用），手拼报文零第三方依赖。"""
    log.info("UPLOAD %s file=%s bytes=%d", url.split("access_token=")[0], filename, len(data))
    from urllib import request as _req
    # 随机 boundary 防止与文件内容撞车
    boundary = "viralpipe-" + uuid.uuid4().hex
    # 报文结构：起始行 + 描述头 + 空行 + 文件字节 + 结束行（全部 UTF-8）
    head = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    req = _req.Request(url, data=head + data + tail, method="POST",
                       headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with _req.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# ---------- 业务层（三步流水 + 一键编排） ----------

def get_access_token(appid, secret, timeout=30):
    """第一步：用 appid+secret 换 access_token，成功返回 token 字符串。

    :param appid: 公众号 AppID（非机密）
    :param secret: 公众号 appsecret（严禁写死，只能传参或环境变量）
    :param timeout: 请求超时秒数
    """
    log.info("获取 access_token: appid=%s****", appid[:4])  # appid 只露前 4 位
    # token 接口是 GET + 查询串，grant_type 固定 client_credential
    url = (f"{API_BASE}/cgi-bin/token"
           f"?grant_type=client_credential&appid={appid}&secret={secret}")
    resp = _check(_get_json(url, timeout=timeout))
    token = resp.get("access_token")
    if not token:  # 理论上 errcode 校验已兜底，这里再保险一次
        raise WeChatAPIError("no_access_token", f"响应缺 access_token: {resp}")
    return token


def upload_cover_image(access_token, image_path, timeout=60):
    """第二步：上传封面图为「永久素材」拿 media_id（草稿缩略图只认这个）。

    :param access_token: get_access_token 拿到的凭据
    :param image_path: 封面图片本地路径（png/jpg/gif）
    :param timeout: 上传超时秒数（图片可能较大，默认放宽到 60s）
    :return: media_id 字符串
    """
    p = Path(image_path)
    if not p.exists():  # 文件不存在直接报错，不留给微信接口报模糊错
        raise FileNotFoundError(f"封面图不存在: {p}")
    mime = IMAGE_MIME.get(p.suffix.lower())
    if not mime:  # 后缀不在白名单直接拒绝，防把 html 当图传上去
        raise ValueError(f"不支持的封面格式: {p.suffix}（仅支持 {sorted(IMAGE_MIME)}）")
    # 永久素材接口：type=image + multipart 文件字段名固定为 media
    url = f"{API_BASE}/cgi-bin/material/add_material?access_token={access_token}&type=image"
    resp = _check(_post_multipart(url, "media", p.name, mime, p.read_bytes(), timeout=timeout))
    media_id = resp.get("media_id")
    if not media_id:
        raise WeChatAPIError("no_media_id", f"响应缺 media_id: {resp}")
    log.info("封面 media_id=%s…", media_id[:8])
    return media_id


def create_draft(access_token, title, html, thumb_media_id, author="", digest="",
                 need_cover=1, timeout=30):
    """第三步：新建草稿（进公众号后台草稿箱，不直接群发，人工确认后发布）。

    :param access_token: 访问凭据
    :param title: 标题（≤64 字符，超限抛 ValueError）
    :param html: 正文 HTML（公众号排版 HTML，图片需为微信域名素材）
    :param thumb_media_id: 封面图永久素材 media_id（upload_cover_image 的返回值）
    :param author: 作者名（可空）
    :param digest: 摘要（≤120 字符，空则微信端自动截取正文开头）
    :param need_cover: 是否生成封面图 1/0
    :return: 草稿 media_id（后台草稿箱里可查）
    """
    # 长度硬校验：超限报错而非静默截断，保证「文字必准确」的产品底线
    if len(title) > MAX_TITLE:
        raise ValueError(f"标题超长 {len(title)}>{MAX_TITLE} 字符: {title[:30]}…")
    if len(digest) > MAX_DIGEST:
        raise ValueError(f"摘要超长 {len(digest)}>{MAX_DIGEST} 字符")
    if not thumb_media_id:  # 缺封面直接报错，草稿接口会拒
        raise ValueError("缺少封面 thumb_media_id，请先调 upload_cover_image")
    log.info("新建草稿: title=%s html_len=%d", title, len(html))
    # draft/add 的 articles 数组目前单图文只放一个元素
    payload = {"articles": [{
        "title": title,             # 标题
        "author": author,           # 作者（可空）
        "digest": digest,           # 摘要（可空，微信自动截取）
        "content": html,            # 正文 HTML
        "thumb_media_id": thumb_media_id,  # 封面永久素材
        "need_cover_image": need_cover,    # 是否显示封面
    }]}
    url = f"{API_BASE}/cgi-bin/draft/add?access_token={access_token}"
    resp = _check(_post_json(url, payload, timeout=timeout))
    draft_id = resp.get("media_id")
    if not draft_id:
        raise WeChatAPIError("no_draft_id", f"响应缺 media_id: {resp}")
    log.info("草稿已建 media_id=%s…（进后台草稿箱人工确认发布）", draft_id[:8])
    return draft_id


def publish_draft(title, html, cover_image, secret=None, appid=None, author="", digest=""):
    """一键编排三步流水：token → 封面素材 → 草稿箱。

    凭据解析优先级：显式传参 > 环境变量（WECHAT_APPID / WECHAT_APPSECRET）> AppID 用默认登记值。
    appsecret 只来自传参或环境变量，缺失直接报错，绝不硬编码兜底。

    :param title: 文章标题（≤64 字符）
    :param html: 正文 HTML
    :param cover_image: 封面图片本地路径
    :param secret: 显式传入的 appsecret（可选）
    :param appid: 显式传入的 AppID（可选）
    :param author: 作者名（可选）
    :param digest: 摘要（可选）
    :return: 草稿 media_id
    """
    # AppID：传参 > 环境变量 > 默认登记值（AppID 非机密可入库）
    appid = appid or os.environ.get("WECHAT_APPID") or APPID_DEFAULT
    # appsecret：传参 > 环境变量；都没有就明确报错并提示配置方法
    secret = secret or os.environ.get("WECHAT_APPSECRET")
    if not secret:
        raise RuntimeError(
            "缺少 appsecret：请设置环境变量 WECHAT_APPSECRET 后重试"
            "（凭据严禁硬编码入库，符合代码规范）")
    # 三步流水顺序执行，任一步失败直接向上抛（上层日志已足够定位）
    token = get_access_token(appid, secret)
    media_id = upload_cover_image(token, cover_image)
    return create_draft(token, title, html, media_id, author=author, digest=digest)
