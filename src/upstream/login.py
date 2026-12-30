"""Interactive Mac-only login for the Hainan collector. Never run by a timer."""
import base64
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from urllib.request import Request, build_opener

from .client import Target, UpstreamClient, UpstreamError, _NoRedirects

ORIGIN = None  # No upstream identity is provisioned in the source distribution.


def _request(*, login=None):
    if not ORIGIN:
        raise UpstreamError("未配置专用采集平台，不能使用交互登录。请使用本地资料导入。")
    path = "/prod-api/captchaImage" if login is None else "/prod-api/login"
    data = None if login is None else json.dumps(login).encode()
    request = Request(ORIGIN + path, data=data, headers={"Content-Type": "application/json"})
    try:
        with build_opener(_NoRedirects()).open(request, timeout=20) as response:
            return UpstreamClient._json(response.read(256 * 1024))
    except (OSError, ValueError, UpstreamError):
        raise UpstreamError("无法确认平台响应，请检查网络后手动重试") from None


def challenge():
    reply = _request()
    if (reply.get("code") != 200 or not reply.get("captchaEnabled", True)
            or not all(isinstance(reply.get(k), str) and reply[k] for k in ("uuid", "img"))):
        raise UpstreamError("平台验证码不可用，请检查登录方式")
    # The platform currently returns JPEG, which Tk on macOS cannot display directly.
    try:
        image = base64.b64decode(reply["img"], validate=True)
        if image.startswith(b"\xff\xd8"):
            with TemporaryDirectory() as temp:
                source = Path(temp) / "image.jpg"
                dest = Path(temp) / "image.png"
                source.write_bytes(image)
                subprocess.run(["/usr/bin/sips", "-s", "format", "png", source, "--out", dest],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=8)
                image = dest.read_bytes()
    except (ValueError, OSError, subprocess.SubprocessError):
        raise UpstreamError("验证码图片无法显示") from None
    return reply["uuid"], image


def login(user, password, code, uuid):
    if not all((user.strip(), password, code.strip(), uuid)):
        raise UpstreamError("请填写账号、密码和验证码")
    reply = _request(login=dict(username=user.strip(), password=password, code=code.strip(), uuid=uuid))
    token = reply.get("token")
    if reply.get("code") != 200 or not isinstance(token, str) or not token.strip():
        raise UpstreamError("登录未通过，请核对账号、密码及验证码")
    return Target(ORIGIN, (("Authorization", "Bearer " + token),))


def interactive(authorize):
    if not ORIGIN:
        raise UpstreamError("未配置专用采集平台，不能使用交互登录。请使用本地资料导入。")
    import tkinter as tk
    from tkinter import ttk
    from concurrent.futures import ThreadPoolExecutor

    root = tk.Tk()
    root.title("Gridline · 海南采集授权")
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=22)
    frame.grid()
    ttk.Label(frame, text="更新海南采集授权", font=("Helvetica", 18, "bold")).grid(
        row=0, columnspan=3, sticky="w")
    ttk.Label(frame, text=f"账号和密码仅发往 {ORIGIN}，本机不保存。\n登录成功后，将访问令牌交给已配对的采集服务器。").grid(
        row=1, columnspan=3, sticky="w", pady=(6, 12))
    fields = []
    for i, label in enumerate(("账号", "密码", "验证码"), start=2):
        ttk.Label(frame, text=label).grid(row=i, column=0, sticky="w", padx=(0, 12))
        entry = ttk.Entry(frame, width=32 if i != 4 else 12, show="•" if i == 3 else "")
        entry.grid(row=i, column=1, columnspan=2 if i != 4 else 1, sticky="ew", pady=5)
        fields.append(entry)
    user, password, code = fields
    status = tk.StringVar()
    ttk.Label(frame, textvariable=status, wraplength=375).grid(row=5, columnspan=3, sticky="w", pady=8)
    pool = ThreadPoolExecutor(max_workers=1)
    uuid = None
    busy = False
    completed = False

    def run(fn, then, message):
        nonlocal busy
        busy = True
        status.set(message)
        for widget in (*fields, refresh, submit):
            widget.configure(state="disabled")
        future = pool.submit(fn)

        def poll():
            nonlocal busy
            if not future.done():
                root.after(100, poll)
                return
            busy = False
            for widget in (*fields, refresh, submit):
                widget.configure(state="normal")
            try:
                then(future.result())
            except (UpstreamError, RuntimeError, tk.TclError, OSError) as exc:
                if isinstance(exc, UpstreamError):
                    status.set(str(exc) + "。请点击刷新验证码。")
                elif isinstance(exc, RuntimeError) and str(exc).startswith("授权已更新"):
                    status.set(str(exc))
                else:
                    status.set("未确认更新成功，请检查网络及服务器状态。")
                submit.configure(state="disabled")

        root.after(100, poll)

    def show(pair):
        nonlocal uuid
        key, image = pair
        refresh.image = tk.PhotoImage(data=image)
        refresh.configure(image=refresh.image, text="换一张", compound="left")
        uuid = key
        status.set("请本人填写验证码。点击图片可换一张。")

    def renew():
        nonlocal uuid
        uuid = None
        code.delete(0, "end")
        refresh.configure(image="", text="刷新验证码")
        run(challenge, show, "正在获取验证码…")

    def finish(_):
        nonlocal completed
        completed = True
        print("已完成授权与补采", flush=True)
        root.destroy()

    def send(_=None):
        nonlocal uuid
        if busy or not uuid or submit.instate(["disabled"]):
            return
        if not all(e.get() for e in fields):
            status.set("请填写账号、密码和验证码。")
            return
        args = user.get(), password.get(), code.get(), uuid
        uuid = None
        password.delete(0, "end")
        code.delete(0, "end")
        run(lambda: login(*args), lambda target: run(
            lambda: authorize(target), finish, "正在核验服务器授权并补采，可能需要几分钟…"
        ), "正在向平台登录…")

    refresh = ttk.Button(frame, text="刷新验证码", command=renew)
    refresh.grid(row=4, column=2, padx=(6, 0))
    submit = ttk.Button(frame, text="登录并更新服务器", command=send, default="active")
    submit.grid(row=6, column=1, columnspan=2, sticky="e")
    root.bind("<Return>", send)
    root.protocol("WM_DELETE_WINDOW", lambda: root.bell() if busy else root.destroy())
    user.focus_set()
    renew()
    try:
        root.mainloop()
    finally:
        pool.shutdown()
    if not completed:
        raise SystemExit("已退出授权窗口，未确认补采完成")
