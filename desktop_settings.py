"""Script-free Windows provider manager. Only the backend can reuse a stored key."""
from datetime import datetime
from html import escape
import json
import secrets
from urllib.parse import parse_qs

import httpx
from fastapi.responses import HTMLResponse, RedirectResponse

from education.config import Settings
from education.core.types import Actor
from education.infrastructure.database import Entity, put_entity
from education.infrastructure.llm import OpenAICompatibleClient

MIN_LIMIT, MAX_LIMIT = 1000, 256000


def valid_limit(value):
    return type(value) is int and MIN_LIMIT <= value <= MAX_LIMIT


def load_features(app):
    """Desktop switches belong to the local student, independent of provider credentials."""
    with app.state.database.transaction() as db:
        row = db.get(Entity, ("desktop_features", "local"))
        values = row.data if row else {}
    settings = app.state.runtime.settings
    settings.memory_enabled = values.get("memory") is True
    settings.proactive_enabled = values.get("proactive") is True
    limit = values.get("max_tokens")
    settings.max_tokens = limit if valid_limit(limit) else 24000


def save_features(app, memory, proactive, limit):
    if not valid_limit(limit):
        raise ValueError("Invalid desktop token limit")
    with app.state.database.transaction() as db:
        service = app.state.worker.proactive
        if proactive and not app.state.runtime.settings.proactive_enabled:
            prefs = service.preferences(db, "local")
            if prefs["version"] == 0:
                service.configure(db, Actor("local"), expected_version=0,
                                  task_reminders=True, monitor_learning=True, action_suggestions=True)
        put_entity(db, "desktop_features", "local",
                   dict(memory=memory, proactive=proactive, max_tokens=limit), "local")
    load_features(app)


PRESETS = {"DeepSeek": "https://api.deepseek.com", "OpenAI": "https://api.openai.com/v1",
           "其他兼容服务": ""}
CSP = ("default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; sandbox allow-forms allow-same-origin")


async def balance(key, transport=None):
    async with httpx.AsyncClient(timeout=8, transport=transport, trust_env=False) as client:
        result = await client.get("https://api.deepseek.com/user/balance",
                                  headers={"Authorization": "Bearer " + key})
        body = result.raise_for_status().json()
    values = [f"{item['currency']} {item['total_balance']}" for item in body["balance_infos"]
              if item["currency"] in ("CNY", "USD")]
    if not values:
        raise ValueError()
    return " · ".join(values) + (" · 余额不足" if not body["is_available"] else "")


class Profiles:
    def __init__(self, settings, path, protect):
        self.settings, self.path, self.protect = settings, path, protect
        self.items, self.active, self.warning = {}, "", ""
        if path.exists():
            try:
                data = json.loads(protect(path.read_bytes(), True))
                if isinstance(data, list):
                    provider, base, model, key = data
                    data = {"active": "legacy", "items": {"legacy": dict(
                        provider=provider, base=base, model=model, key=key, stream=True)}}
                self.apply(data["items"], data["active"])
            except (OSError, ValueError, KeyError, TypeError):
                self.warning = "原配置无法读取。请先备份或移走 model.dpapi，再重启知序。"

    def apply(self, items, active):
        p = items[active] if active else {}
        s = self.settings
        s.llm_base_url, s.llm_model = p.get("base", ""), p.get("model", "")
        s.llm_api_key, s.llm_stream = p.get("key", ""), p.get("stream", True)
        self.items, self.active = items, active

    def save(self, items, active):
        if self.warning:
            return self.page()
        try:
            temp = self.path.with_suffix(".tmp")
            temp.write_bytes(self.protect(json.dumps(dict(items=items, active=active)).encode()))
            temp.replace(self.path)
        except OSError:
            return self.page("保存失败，请检查数据目录权限。")
        self.apply(items, active)
        return RedirectResponse("/" if active else "/settings", 303)

    async def handle(self, request):
        if request.method == "GET":
            return self.page("学习设置已保存" if request.query_params.get("saved") == "1" else "",
                             edit=request.query_params.get("edit", ""),
                             preset=request.query_params.get("preset", "DeepSeek"))
        form = parse_qs((await request.body()).decode("ascii", "ignore"))
        def field(name):
            return form.get(name, [""])[0].strip()

        action, identity = field("action"), field("id")
        if action == "features":
            raw = field("max_tokens")
            if not (raw.isascii() and raw.isdecimal() and len(raw) <= 6 and valid_limit(int(raw))):
                return self.page(f"请选择有效的单轮安全上限（{MIN_LIMIT:,} 至 {MAX_LIMIT:,} 的整数）。")
            save_features(request.app, field("memory") == "on", field("proactive") == "on",
                          int(field("max_tokens")))
            return RedirectResponse("/settings?saved=1", 303)
        old = self.items.get(identity)
        if identity and not old:
            return self.page("配置已变更，请重试。")
        if old and action == "activate":
            return self.save(self.items, identity)
        if old and action == "remove":
            items = self.items.copy()
            del items[identity]
            return self.save(items, "" if identity == self.active else self.active)
        if old and action == "balance" and old["provider"] == "DeepSeek":
            try:
                value = await balance(old["key"])
                return self.page(credit=(identity, value))
            except (httpx.HTTPError, KeyError, TypeError, ValueError):
                return self.page("余额查询失败，请检查网络和账户权限。")
        if action != "save":
            return self.page("请刷新页面后重新提交。")
        provider, base, model, key = map(field, ("provider", "base", "model", "key"))
        base = base.rstrip("/")
        stream = field("stream") == "on"
        if not key and old and (provider, base) == (old["provider"], old["base"]):
            key = old["key"]
        if not key or key in base or key in model:
            return self.page("请仅在密钥栏填写 API Key。更换服务地址需提供新密钥。", edit=identity)
        candidate = dict(provider=provider, base=base, model=model, stream=stream)
        try:
            url = httpx.URL(base)
            if (provider not in PRESETS or not url.host or url.userinfo or url.query or url.fragment
                    or "\\" in base or not model or not key.isascii() or not key.isprintable()
                    or (url.scheme != "https" and not (url.scheme == "http" and url.host == "127.0.0.1"))
                    or (PRESETS[provider] and url.host != httpx.URL(PRESETS[provider]).host)):
                raise ValueError()
            probe = Settings(llm_base_url=base, llm_model=model, llm_api_key=key,
                             llm_timeout=15, llm_stream=stream)
            reply = await OpenAICompatibleClient(probe).complete(
                [{"role": "user", "content": "Reply OK"}], [], 64)
            if not reply.message.get("content"):
                raise ValueError()
        except Exception:
            return self.page("连接失败，请检查服务地址、模型、密钥和网络。若不支持流式输出请取消勾选。",
                             edit=identity, values=candidate)
        if identity and self.items.get(identity) is not old:
            return self.page("配置已变更，请重新编辑。")
        identity = identity or secrets.token_hex(12)
        return self.save({**self.items, identity: dict(candidate, key=key)}, identity)

    def page(self, message="", edit="", preset="DeepSeek", values=None, credit=None):
        edit = edit if edit in self.items else ""
        p = values or self.items.get(edit, {})
        name = p.get("provider", preset)
        if name not in PRESETS:
            name = "DeepSeek"
        cards = ""
        for i, item in self.items.items():
            selected = self.active == i
            amount = "暂未接入余额查询"
            if item["provider"] == "DeepSeek":
                amount = '<button name=action value=balance>查询余额</button>'
                if credit and credit[0] == i:
                    amount = f'余额 {escape(credit[1])} · {datetime.now():%H:%M} ' + amount
            use = '<span>● 使用中</span>' if selected else '<button name=action value=activate>切换使用</button>'
            cards += f"""<section class="{'selected' if selected else ''}">
<form method=post action=/settings><input type=hidden name=id value="{i}">
<div><b>{escape(item['provider'])}</b>{use}</div>
<h3>{escape(item['model'])}</h3><small>{escape(item['base'])} · {'流式' if item['stream'] else '完整回复'}</small>
<p>{amount}</p><a href="/settings?edit={i}">编辑配置</a></form>
<details><summary>移除</summary><form method=post action=/settings>
<input type=hidden name=id value="{i}"><button name=action value=remove>确认移除此配置和密钥</button></form></details></section>"""
        links = "".join(f'<a class="{"chosen" if n == name else ""}" href="/settings?preset={n}">{n}</a>'
                        for n in PRESETS)
        notice = escape(self.warning or message)
        return HTMLResponse(f"""<!doctype html><html lang=zh-CN><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>知序 · 模型设置</title>
<style>
*{{box-sizing:border-box}}body{{background:#f5f7f6;color:#183931;margin:0;font:15px/1.65 'Microsoft YaHei',sans-serif}}
main{{max-width:990px;margin:auto;padding:30px 20px}}header,div,nav,footer{{display:flex;align-items:center;justify-content:space-between;gap:10px}}
article{{display:grid;grid-template-columns:1fr 1.1fr;gap:24px;align-items:start}}aside{{min-width:0}}
section{{padding:22px;background:white;border:1px solid #dce5df;border-radius:16px;margin-bottom:14px;overflow-wrap:anywhere}}
.selected{{border-color:#25836a;box-shadow:0 3px 12px #15382a09}}h1,h2,h3,p{{margin:0 0 12px}}h2{{font-size:18px}}
small,p,summary{{color:#61766e;font-size:14px}}a,span{{color:#10684f;text-decoration:none;font-weight:600}}
input,button,select,nav a{{font:inherit;padding:8px 12px;border:1px solid #d4dfda;border-radius:9px;background:white;color:inherit}}
.setting{{display:flex;justify-content:space-between;align-items:center;gap:12px;font-weight:600}}
.setting input{{appearance:none;cursor:pointer;border:0;border-radius:20px;padding:3px;background:#879691;width:44px;flex:none}}
.setting input:before{{content:"";display:block;width:18px;height:18px;border-radius:50%;background:white}}
.setting input:checked{{background:#12634e}}.setting input:checked:before{{margin-left:20px}}
.features p{{margin:5px 0 16px}}.features select{{font-size:14px}}
button,summary{{cursor:pointer}}button:hover,a:hover,.chosen,span{{background:#e5f3eb;color:#115d49}}
span{{border-radius:20px;padding:3px 11px;font-size:13px}}input:not([type=checkbox]){{width:100%;margin:5px 0 15px}}
input:focus{{outline:2px solid #25836a}}nav{{justify-content:start;flex-wrap:wrap;margin-bottom:18px}}
.primary{{background:#125942;color:white;width:100%;padding:12px;font-weight:600}}p{{margin-top:12px}}summary{{margin-top:8px}}
[role=alert]:not(:empty){{background:#fff0da;color:#854019;padding:12px;margin-bottom:15px}}header{{margin-bottom:24px}}
@media(max-width:700px){{article{{display:flex;flex-direction:column}}article>*{{width:100%}}}}
</style><main><header><b>知序　/　模型设置</b><a href="/">返回学习空间 →</a></header>
<h1>模型服务</h1><p>切换已保存的配置无需重新输入密钥。切换前请等待当前回答结束。</p>
<div role=alert>{notice}</div><article><aside>
<section class=features><h2>学习设置</h2><form method=post action=/settings autocomplete=off>
<label class=setting>长期记忆<input type=checkbox role=switch name=memory {'checked' if self.settings.memory_enabled else ''}></label>
<p>跨对话记住学习信息。满 10 轮或等待 24 小时后由后台提取，可能产生模型费用。关闭后保留已有记录。</p>
<label class=setting>主动服务<input type=checkbox role=switch name=proactive {'checked' if self.settings.proactive_enabled else ''}></label>
<p>首次开启站内任务提醒、学习监测和规则建议。再次开启沿用原设置。模型分析需在「学习计划」中另选，可能计费。</p>
<label class=setting>单轮安全上限（Token）<input style="width:9em;margin:0" type=number name=max_tokens min={MIN_LIMIT} max={MAX_LIMIT} step=1 required value={self.settings.max_tokens}></label>
<p>请输入 {MIN_LIMIT:,} 至 {MAX_LIMIT:,} 的整数，默认 24,000。所有模型共用。过低可能无法回答，提高上限可能增加费用。</p>
<button class=primary name=action value=features>保存学习设置</button></form></section>
<h2>我的配置 · {len(self.items)}</h2>
{cards or '<section><b>还没有可用模型</b><p>选择供应商并连接后，就可以开始数学答疑。</p></section>'}
<a href="/settings">＋ 添加配置</a></aside>
<section><h2>{'编辑配置' if edit else '添加配置'}</h2>
{escape(name) if edit else '<nav>'+links+'</nav>'}
<form method=post action=/settings autocomplete=off>
<input type=hidden name=id value="{edit}"><input type=hidden name=provider value="{escape(name)}">
<label>API Base URL<input required type=url name=base placeholder="https://…" value="{escape(p.get('base', PRESETS[name]))}"></label>
<label>模型名称<input required name=model placeholder="输入账户可用的模型 ID" value="{escape(p.get('model',''))}"></label>
<label>API Key<input type=password name=key autocomplete=new-password {'required' if not edit else ''}
 placeholder="{'留空沿用原密钥，变更地址须重填' if edit else '仅保存在本机，使用 Windows 加密'}"></label>
<label><input type=checkbox name=stream {'checked' if p.get('stream', True) else ''}> 流式输出</label>
<p>请核对地址。连接会向该服务发送一次测试请求，可能计费。成功后自动启用并进入学习空间。</p>
<button class=primary name=action value=save>连接并保存</button></form></section></article>
<footer><small>仅本机可用 · Windows 加密存储</small><form method=post action=/stop><button>关闭知序</button></form></footer></main></html>""",
                            headers={"Content-Security-Policy": CSP})
