"""Single-user Windows entry point. No dotenv or shared server credentials."""
import asyncio
import ctypes as c
import msvcrt
import os
from pathlib import Path
import secrets
import sys
import webbrowser

import uvicorn
from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from education.api.app import create_app
from education.config import Settings
from desktop_settings import Profiles, load_features

HOST = "127.0.0.1:18763"
URL = "http://" + HOST
DATA = Path(os.environ["LOCALAPPDATA"]) / "Zhixu"
CONFIG = DATA / "model.dpapi"


class Blob(c.Structure):
    _fields_ = [("size", c.c_uint32), ("data", c.c_void_p)]


def protect(raw, decrypt=False):
    buffer = c.create_string_buffer(raw)
    source = Blob(len(raw), c.addressof(buffer))
    result = Blob()
    api = c.windll.crypt32
    operation = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not operation(c.byref(source), None, None, None, None, 1, c.byref(result)):
        raise c.WinError()
    try:
        return c.string_at(result.data, result.size)
    finally:
        c.windll.kernel32.LocalFree(c.c_void_p(result.data))


async def main():
    DATA.mkdir(exist_ok=True)
    lock = (DATA/"running.lock").open("a+b")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        sys.exit("知序已在运行或数据目录不可写，请检查已有控制台和目录权限。")
    secret = secrets.token_urlsafe()
    settings = Settings(database_url="sqlite:///" + (DATA/"education.db").as_posix(),
                        auth_tokens={"desktop": "local"})
    profiles = Profiles(settings, CONFIG, protect)
    app = create_app(settings)
    load_features(app)
    index = (ROOT/"frontend/dist/index.html").read_text(encoding="utf8").replace(
        "<head>", '<head><meta name="zhixu">')

    @app.middleware("http")
    async def local(request: Request, call_next):
        path = request.url.path
        if request.headers.get("host") != HOST or request.headers.get("origin", URL) != URL:
            return Response(status_code=403)
        if path == "/open/" + secret:
            response = RedirectResponse("/" if settings.llm_api_key else "/settings", 303)
            response.set_cookie("zhixu", secret, httponly=True, samesite="strict")
        elif request.cookies.get("zhixu") != secret:
            return Response("Reopen from Start.cmd", 403)
        elif path == "/stop" and request.method == "POST" and request.headers.get("origin") == URL:
            server.should_exit = True
            response = HTMLResponse("知序正在关闭，可以关闭此页。")
        elif path == "/settings":
            if request.method == "GET" or (request.method == "POST" and request.headers.get("origin") == URL):
                response = await profiles.handle(request)
            else:
                return Response(status_code=403)
        elif path in ("/", "/index.html"):
            response = HTMLResponse(index)
        else:
            response = await call_next(request)
        response.headers.update({"Cache-Control":"no-store", "Referrer-Policy":"same-origin",
                                 "Cross-Origin-Opener-Policy":"same-origin",
                                 "X-Frame-Options":"DENY"})
        return response

    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=18763, access_log=False))
    async def worker():
        while not server.started:
            if server.should_exit:
                return
            await asyncio.sleep(.1)
        link = URL + "/open/" + secret
        print("知序已启动，按 Ctrl+C 退出。浏览器未打开时请访问", link, flush=True)
        if "--no-browser" not in sys.argv:
            webbrowser.open(link)
        while not server.should_exit:
            if await app.state.worker.run_one() is None:
                await asyncio.sleep(1)

    async with asyncio.TaskGroup() as group:
        group.create_task(worker())
        await server.serve()
    app.state.database.engine.dispose()
    lock.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
