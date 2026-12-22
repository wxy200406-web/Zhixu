"""Run against a freshly extracted distribution, with a loopback model only."""
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import datetime
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import threading
import time

import httpx

folder = Path(sys.argv[1]).resolve()
data = folder.parent / (folder.name + "-" + secrets.token_hex(4))
data.mkdir()
key = secrets.token_hex(24)
url = "http://127.0.0.1:18763"


class Mock(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Authorization"] in ("Bearer " + key, "Bearer browser-fixture")
        assert self.path == "/v1/chat/completions"
        self.send_response(200)
        if body.get("stream"):
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            pieces = ["2+2", "=4"]
            if isinstance(body["messages"][-1]["content"], list):
                photo = body["messages"][-1]["content"][1]["image_url"]["url"]
                assert photo.startswith("data:image/jpeg;base64,/9j/")
                pieces = ["## 积分方法\n", "**幂函数**的积分\n- 记得加常数\n", r"$$\int x^2\,dx=\frac{x^3}{3}+C$$"]
            if "长期记忆提取器" in body["messages"][0]["content"]:
                user = json.loads(body["messages"][-1]["content"])["batch"][-1]["user"]
                pieces = [json.dumps({"memories": [dict(layer="L3", content=user["content"],
                                                        source_ids=[user["id"]])]})]
            for piece in pieces:
                frame = {"choices": [{"delta": {"content": piece, "reasoning_content": "PRIVATE"},
                                      "finish_reason": "stop" if piece == pieces[-1] else None}]}
                self.wfile.write(("data: " + json.dumps(frame) + "\n\n").encode())
                self.wfile.flush()
                if body.get("tools") and piece == "2+2":
                    time.sleep(1.5)
            self.wfile.write(b'data: [DONE]\n\n')
            return
        self.end_headers()
        self.wfile.write(b'{"choices":[{"message":{"role":"assistant","content":"2+2=4"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5}}')


mock = HTTPServer(("127.0.0.1", 0), Mock)
threading.Thread(target=mock.serve_forever, daemon=True).start()
env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP", "USERPROFILE")}
env.update(LOCALAPPDATA=str(data), PATH=env["SystemRoot"]+"\\System32")
for restart in (False, True):
    command = [os.environ["COMSPEC"], "/d", "/c", "Start.cmd", "--no-browser"]
    process = subprocess.Popen(command,
                               cwd=folder, env=env, stdout=subprocess.PIPE, encoding="utf8")
    try:
        line = process.stdout.readline()
        assert url in line, process.wait(timeout=5)
        with httpx.Client(base_url=url, trust_env=False, headers={"Origin":url,"Authorization":"Bearer desktop"}) as client:
            assert client.get("/api/me").status_code == 403
            browser = len(sys.argv) > 2
            if not restart and browser:
                subprocess.run(["node", sys.argv[2], line.split()[-1], str(mock.server_port)], check=True)
            launch = client.get(line.split()[-1])
            assert launch.headers["location"] == ("/" if restart or browser else "/settings")
            assert "zhixu" in client.get("/").text
            assert "default-src 'none'" in client.get("/settings").headers["content-security-policy"]
            if not restart:
                if not browser:
                    assert client.post("/settings", data=dict(action="features", memory="on",
                        proactive="on", max_tokens=24000)).status_code == 303
                form = dict(provider="其他兼容服务", model="fake", key=key, action="save", stream="on", base="bad")
                assert "连接失败" in client.post("/settings", data=form).text
                form["base"] = f"http://127.0.0.1:{mock.server_port}/v1"
                assert client.post("/settings", data=form).status_code == 303
                assert client.post("/settings", data=dict(form, model="second", stream="")).status_code == 303
                import re
                ids = re.findall(r'name=id value="([a-f0-9]+)"', client.get("/settings").text)
                assert len(set(ids)) >= 2
                assert client.post("/settings", data=dict(action="activate", id=ids[-4])).status_code == 303
                def submit(path, **body):
                    return client.post("/api/"+path, json=dict(body,idempotency_key=secrets.token_hex(12))).raise_for_status().json()
                assignment = submit("assignments", exercise_ids=["Q03"], title="demo", purpose="generic")
                result = submit("attempts", exercise_id="Q03", student_answer="[1,+∞)",
                                assignment_id=assignment["assignment"]["assignment_id"])
                assert result["attempt"]["correctness"] == "incorrect"
                today = datetime.date.today().isoformat()
                submit("plans", plan_id=None, goal="函数定义域专项复习", start_date=today, end_date=today,
                       milestones=[dict(title="函数专项复习",knowledge_ids=["K01"], start_date=today,end_date=today)])
                session = client.post("/api/sessions",json={}).json()["session_id"]
                rid = submit(f"sessions/{session}/messages", session_id=session, content="2+2等于几？")["run_id"]
                for i in range(50):
                    if "2+2=4" in client.get(f"/api/sessions/{session}/messages").text:
                        break
                    time.sleep(.2)
                else:
                    raise AssertionError("chat")
                assert client.get("/api/runs/"+rid).json()["budget"]["max_tokens"] == (31725 if browser else 24000)
                user = client.get(f"/api/sessions/{session}/messages").json()["messages"][0]
                submit("memories/extractions", message_ids=[user["message_id"]])
                for _ in range(60):
                    if client.get("/api/memories").json()["memories"]:
                        break
                    time.sleep(.25)
            assert client.get("/api/memories").json()["memories"][-1]["content"] == "2+2等于几？"
            prefs = client.get("/api/proactive/settings").json()
            assert prefs["available"] and prefs["task_reminders"] and prefs["monitor_learning"]
            assert prefs["action_suggestions"] and not prefs["open_analysis"] and prefs["action_policy"] == "rules"
            if restart:
                if browser:
                    assert "required value=31725" in client.get("/settings").text
                assert client.post("/settings", data=dict(action="features", max_tokens=20000)).status_code == 303
                assert client.get("/api/memories").status_code == 422
                assert not client.get("/api/proactive/settings").json()["available"]
            assert client.get("/api/health").json()["model_configured"]
            assert client.get("/api/plans").json()["plans"]
            assert client.get("/api/mistakes/statistics").json()["total"]
            assert key not in client.get("/settings").text
            with sqlite3.connect(data/"Zhixu/education.db") as db:
                for _ in range(40):
                    if db.execute("SELECT count(*) FROM background_tasks WHERE status='success'").fetchone()[0]:
                        break
                    time.sleep(.2)
                else:
                    raise AssertionError("Worker did not complete any jobs")
            db.close()
            assert client.post("/stop").is_success
            assert process.wait(timeout=15) == 0
            assert all(key.encode() not in p.read_bytes() for p in (data/"Zhixu").glob("*"))
            print("passed", restart, data)
    finally:
        if process.poll() is None:
            subprocess.run(["taskkill.exe", "/pid", str(process.pid), "/t", "/f"], check=False)
