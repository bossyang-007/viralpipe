# -*- coding: utf-8 -*-
"""端到端冒烟：起本地假 OpenAI 服务，验证 writer.write 真实 HTTP 链路（非 monkeypatch）。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import viralpipe.writer as w

# 假响应稿件（六段结构齐全）
FAKE = {
    "title_candidates": ["我用一句话让娃做出3D网页", "不会建模？一句话搞定3D网页", "娃的3D网页我一句话就做出来了"],
    "sections": [
        {"heading": "痛点开场", "paragraphs": ["上次想给娃做个3D页面，卡在建模这一步整整一晚上。"]},
        {"heading": "准备工作", "paragraphs": ["打开Kimi，不用装任何软件。"]},
        {"heading": "分步拆解", "paragraphs": ["第一步：把需求说成一句话。", "第二步：点生成，等它跑完。"]},
        {"heading": "实战案例", "paragraphs": ["我输入做个会转的地球，47秒就出来了。"]},
        {"heading": "避坑指南", "paragraphs": ["别一次塞太多需求，拆成两句更稳。"]},
        {"heading": "互动投票", "paragraphs": ["你家娃最想做什么？评论区聊聊。"]},
    ],
    "code_blocks": [{"lang": "text", "code": "做个会转的地球，背景是星空"}],
    "narration": "不会建模也没关系，一句话就能让娃拥有自己的3D网页。",
}
CAPTURED = {}


class Handler(BaseHTTPRequestHandler):
    """最小假服务：记录鉴权头/端点/请求体，回一份合法稿件。"""

    def do_POST(self):
        # 读请求体并记录关键字段
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        CAPTURED["auth"] = self.headers.get("Authorization")
        CAPTURED["path"] = self.path
        CAPTURED["payload"] = json.loads(body)
        # 回包：标准 OpenAI choices 结构
        resp = {"choices": [{"message": {"content": json.dumps(FAKE, ensure_ascii=False)}}]}
        data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass  # 静默访问日志，冒烟输出保持干净


srv = HTTPServer(("127.0.0.1", 0), Handler)
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

# 走真实 HTTP 链路：load_config → _post_json → parse_response → validate_result
result = w.write("用Kimi一句话给娃做3D网页",
                 base_url=f"http://127.0.0.1:{port}/v1",
                 api_key="SMOKE-KEY")
srv.shutdown()

# 断言鉴权头、端点拼装、JSON 模式、六段结构
assert CAPTURED["auth"] == "Bearer SMOKE-KEY", CAPTURED["auth"]
assert CAPTURED["path"] == "/v1/chat/completions", CAPTURED["path"]
assert CAPTURED["payload"]["response_format"] == {"type": "json_object"}
assert len(result["sections"]) == 6, len(result["sections"])
print("E2E SMOKE PASS: 真实 HTTP 链路通，鉴权头/端点/JSON模式/六段结构全部正确")
print("  endpoint:", CAPTURED["path"])
print("  auth:", CAPTURED["auth"])
print("  sections:", [s["heading"] for s in result["sections"]])
