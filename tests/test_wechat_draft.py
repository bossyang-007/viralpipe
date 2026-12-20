# -*- coding: utf-8 -*-
"""wechat_draft 模块 mock 测试：无真实凭据也能全流程验证（凭据到位后另行实测）。

测试策略：monkeypatch 传输层三个函数（_get_json/_post_json/_post_multipart），
验证 URL 拼装、payload 结构、multipart 报文、errcode 校验与凭据兜底逻辑。
"""
import pytest

import viralpipe.wechat_draft as wd


# ---------- errcode 统一校验 ----------

def test_check_ok_when_no_errcode():
    """成功响应（无 errcode 字段）应原样返回，不抛错。"""
    resp = {"access_token": "AT", "expires_in": 7200}
    assert wd._check(resp) is resp  # 原样透传


def test_check_errcode_zero_passes():
    """errcode=0 视为成功，不抛错。"""
    assert wd._check({"errcode": 0, "media_id": "M"})["media_id"] == "M"


def test_check_errcode_nonzero_raises():
    """errcode 非 0 必须抛 WeChatAPIError，且带上原始错误码与错误信息。"""
    with pytest.raises(wd.WeChatAPIError) as ei:
        wd._check({"errcode": 40001, "errmsg": "invalid credential"})
    assert ei.value.errcode == 40001  # 错误码保留在异常对象上
    assert "invalid credential" in str(ei.value)  # 异常串里含原始 errmsg


# ---------- 第一步：access_token ----------

def test_get_access_token_builds_url(monkeypatch):
    """token 请求 URL 必须带 grant_type/appid/secret 三要素，成功返回 token。"""
    captured = {}

    def fake_get(url, timeout=30):
        captured["url"] = url  # 记录实际拼出的 URL 供断言
        return {"access_token": "TOKEN123", "expires_in": 7200}

    monkeypatch.setattr(wd, "_get_json", fake_get)  # 替换传输层
    token = wd.get_access_token("WXAPPID", "SECRETXYZ")
    assert token == "TOKEN123"  # 透传 token
    u = captured["url"]
    assert "grant_type=client_credential" in u  # 固定授权类型
    assert "appid=WXAPPID" in u and "secret=SECRETXYZ" in u  # 凭据进查询串


def test_get_access_token_missing_token_raises(monkeypatch):
    """响应既无 errcode 又无 access_token 时应明确报错。"""
    monkeypatch.setattr(wd, "_get_json", lambda url, timeout=30: {"weird": 1})
    with pytest.raises(wd.WeChatAPIError):
        wd.get_access_token("WXAPPID", "SECRETXYZ")


# ---------- 第二步：封面上传 ----------

def test_upload_cover_image_multipart(tmp_path, monkeypatch):
    """上传走 multipart：字段名 media、文件名/MIME/字节内容都要正确传递。"""
    img = tmp_path / "cover.png"  # 造一个假封面文件（内容不必是真 PNG）
    img.write_bytes(b"\x89PNG-fake-bytes")
    captured = {}

    def fake_upload(url, field, filename, content_type, data, timeout=60):
        captured.update(url=url, field=field, filename=filename,
                        content_type=content_type, data=data)
        return {"media_id": "MEDIA123"}

    monkeypatch.setattr(wd, "_post_multipart", fake_upload)
    media_id = wd.upload_cover_image("TOKEN123", img)
    assert media_id == "MEDIA123"  # media_id 透传
    assert captured["field"] == "media"  # 永久素材接口文件字段名固定 media
    assert captured["filename"] == "cover.png"  # 原文件名透传
    assert captured["content_type"] == "image/png"  # 后缀正确映射 MIME
    assert captured["data"] == b"\x89PNG-fake-bytes"  # 文件字节原样上传
    assert "type=image" in captured["url"]  # 素材类型为 image


def test_upload_cover_image_bad_suffix(tmp_path):
    """不支持的图片后缀直接拒绝，防止误传非图片文件。"""
    bad = tmp_path / "cover.html"  # 后缀不在白名单
    bad.write_text("<p>x</p>", encoding="utf-8")
    with pytest.raises(ValueError):
        wd.upload_cover_image("TOKEN123", bad)


def test_upload_cover_image_missing_file(tmp_path):
    """封面文件不存在时报 FileNotFoundError，不浪费一次接口调用。"""
    with pytest.raises(FileNotFoundError):
        wd.upload_cover_image("TOKEN123", tmp_path / "nope.png")


# ---------- 第三步：新建草稿 ----------

def test_create_draft_payload(monkeypatch):
    """draft/add 的 payload 必须是 articles[0] 且各字段对位正确。"""
    captured = {}

    def fake_post(url, payload, timeout=30):
        captured.update(url=url, payload=payload)
        return {"media_id": "DRAFT9"}

    monkeypatch.setattr(wd, "_post_json", fake_post)
    draft_id = wd.create_draft("TOKEN123", "标题", "<p>正文</p>", "MEDIA123",
                               author="小红猫", digest="摘要")
    assert draft_id == "DRAFT9"
    art = captured["payload"]["articles"][0]  # 单图文只放一个元素
    assert art["title"] == "标题" and art["content"] == "<p>正文</p>"
    assert art["thumb_media_id"] == "MEDIA123"  # 封面 media_id 对位
    assert art["author"] == "小红猫" and art["digest"] == "摘要"
    assert art["need_cover_image"] == 1  # 默认要封面
    assert "draft/add" in captured["url"]


def test_create_draft_title_too_long():
    """标题超 64 字符抛 ValueError，绝不静默截断（文字必准确底线）。"""
    with pytest.raises(ValueError):
        wd.create_draft("T", "标" * 65, "<p/>", "M")


def test_create_draft_digest_too_long():
    """摘要超 120 字符抛 ValueError。"""
    with pytest.raises(ValueError):
        wd.create_draft("T", "标题", "<p/>", "M", digest="摘" * 121)


def test_create_draft_missing_thumb():
    """缺封面 media_id 直接报错，不发无效请求。"""
    with pytest.raises(ValueError):
        wd.create_draft("T", "标题", "<p/>", "")


# ---------- 一键编排 publish_draft ----------

def test_publish_draft_pipeline(monkeypatch):
    """编排器按 token→上传→建草稿 顺序执行，封面 media_id 正确接力。"""
    calls = []  # 记录调用顺序与参数

    monkeypatch.setattr(wd, "get_access_token",
                        lambda appid, secret: calls.append(("token", appid)) or "TK")
    monkeypatch.setattr(wd, "upload_cover_image",
                        lambda token, path: calls.append(("upload", token)) or "MD")
    monkeypatch.setattr(wd, "create_draft",
                        lambda token, t, h, m, author="", digest="":
                        calls.append(("draft", token, m)) or "DRAFT")

    out = wd.publish_draft("标题", "<p/>", "c.png", secret="S", appid="A")
    assert out == "DRAFT"  # 最终返回草稿 media_id
    # 顺序必须是 token → upload → draft，且凭据逐级接力
    assert [c[0] for c in calls] == ["token", "upload", "draft"]
    assert calls[1][1] == "TK" and calls[2][1] == "TK" and calls[2][2] == "MD"


def test_publish_draft_default_appid(monkeypatch):
    """不传 appid 时用默认登记值（wx4f03327e594e30d5，非机密可入库）。"""
    got = {}
    monkeypatch.setattr(wd, "get_access_token", lambda appid, secret: got.update(appid=appid) or "TK")
    monkeypatch.setattr(wd, "upload_cover_image", lambda t, p: "MD")
    monkeypatch.setattr(wd, "create_draft", lambda t, x, h, m, author="", digest="": "D")
    wd.publish_draft("标题", "<p/>", "c.png", secret="S")
    assert got["appid"] == wd.APPID_DEFAULT  # 兜底到登记 AppID


def test_publish_draft_missing_secret(monkeypatch):
    """secret 缺失（传参和环境变量都没有）必须明确报错并提示环境变量名。"""
    monkeypatch.delenv("WECHAT_APPSECRET", raising=False)  # 清空环境变量模拟无凭据
    with pytest.raises(RuntimeError) as ei:
        wd.publish_draft("标题", "<p/>", "c.png")
    assert "WECHAT_APPSECRET" in str(ei.value)  # 报错信息指路环境变量


def test_publish_draft_secret_from_env(monkeypatch):
    """secret 也可从环境变量读取（正式推荐姿势），并接力给 token 步骤。"""
    monkeypatch.setenv("WECHAT_APPSECRET", "ENVSECRET")  # 模拟环境变量已配置
    got = {}
    monkeypatch.setattr(wd, "get_access_token",
                        lambda appid, secret: got.update(secret=secret) or "TK")
    monkeypatch.setattr(wd, "upload_cover_image", lambda t, p: "MD")
    monkeypatch.setattr(wd, "create_draft", lambda t, x, h, m, author="", digest="": "D")
    wd.publish_draft("标题", "<p/>", "c.png")
    assert got["secret"] == "ENVSECRET"  # 环境变量里的 secret 生效
