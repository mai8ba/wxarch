"""只读核对小窗口。Tk 是可选依赖，命令行和 HTML 报告本身不需要它。"""
from __future__ import annotations

import io
import queue
import threading
import webbrowser
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

from . import config
from .library import safe_url


def create_report(source, expected, article, dest):
    """与命令行共享同一套核对、路径检查及选项校验，不启动子进程。"""
    from .cli import main
    args = ["audit", "--report", str(dest)]
    if source:
        args.extend(["--source", str(Path(source).expanduser().absolute())])
    if expected:
        args.extend(["--expected", str(Path(expected).expanduser().absolute())])
    if article:
        link = safe_url(article)
        if not link:
            raise RuntimeError("文章链接无法识别，请粘贴微信文章地址，或清空此栏核对全部资料。")
        args.extend(["--from-article", link])
    output = io.StringIO()
    with redirect_stdout(output), redirect_stderr(output):
        if main(args) != 0:
            raise RuntimeError(output.getvalue().strip() or "生成报告失败。")
    return Path(dest).resolve()


def show(args):
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError as exc:
        raise RuntimeError("图形入口需要带 Tk 的 Python。也可以使用 audit --source 文件夹 --report 核对.html。") from exc
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError("当前环境无法打开桌面窗口，可以使用 audit --source 文件夹 --report 核对.html。") from exc
    root.title("wxarch  ·  归档核对")
    root.configure(bg="#f3f7f8")
    ink, muted, green = "#17313d", "#526970", "#00695e"
    family = "Microsoft YaHei UI" if root.tk.call("tk", "windowingsystem") == "win32" else "TkDefaultFont"
    source = tk.StringVar(value=str(Path(args.source).resolve()) if args.source else "")
    expected, article = tk.StringVar(), tk.StringVar()
    status = tk.StringVar(value="只读取本机文件。报告不含正文，原资料保持不变。")
    events = queue.Queue()
    controls = []
    running = False
    normal, bold = (family, 10), (family, 10, "bold")
    pad = 25
    header = tk.Frame(root, bg=green, padx=pad, pady=17)
    header.pack(fill="x")
    tk.Label(header, text="wxarch   /   归档核对", fg="white", bg=green, font=(family, 15, "bold")).pack(anchor="w")
    tk.Label(header, text="核对文章链接、可读正文和互动记录，导出需要处理的条目。", bg=green,
             font=normal, fg="#d7f5ed").pack(anchor="w", pady=(4, 0))
    form = tk.Frame(root, bg="white", padx=pad, pady=16)
    form.pack(fill="both", expand=True)
    form.columnconfigure(0, weight=1)

    def fill(var, folder=False):
        if folder:
            path = filedialog.askdirectory(parent=root, title="选择已保存文章的文件夹", mustexist=True)
        else:
            path = filedialog.askopenfilename(parent=root, title="选择本机资料", filetypes=[
                ("本机资料", "*.csv *.tsv *.xlsx *.json *.jsonl *.ndjson *.zip *.md *.html *.htm"),
                ("全部文件", "*.*")])
        if path:
            var.set(path)

    def field(row, text, var, hint, buttons=()):
        tk.Label(form, text=text, bg="white", fg=ink, font=bold).grid(
            row=row, column=0, columnspan=3, sticky="w", pady=(9, 6))
        entry = ttk.Entry(form, textvariable=var, width=43, font=normal)
        entry.grid(row=row+1, column=0, columnspan=3-len(buttons), sticky="ew", ipady=4)
        controls.append(entry)
        for i, (name, handler) in enumerate(buttons):
            button = ttk.Button(form, text=name, command=handler, width=10)
            button.grid(row=row+1, column=3-len(buttons)+i, padx=(7, 0), ipady=3)
            controls.append(button)
        tk.Label(form, text=hint, bg="white", fg=muted, font=(family, 9)).grid(
            row=row+2, column=0, columnspan=3, sticky="w", pady=(4, 6))

    field(0, "1    选择本地资料", source, "支持文章文件夹、ZIP、Excel 和链接清单。留空会读取当前项目数据库。",
          (("选文件夹", lambda: fill(source, True)), ("选文件", lambda: fill(source))))
    field(3, "2    用一篇文章定位公众号（可选）", article,
          "粘贴文章链接，只核对同一公众号。短链接需已在本机资料中明确归属。")
    field(6, "3    对照已有的文章索引（可选）", expected,
          "按对照清单逐篇查缺。留空时仅核对已选资料。",
          (("选清单", lambda: fill(expected)), ("清空", lambda: expected.set(""))))
    bottom = tk.Frame(root, bg="#f3f7f8", padx=pad, pady=16)
    bottom.pack(fill="x")
    tk.Label(bottom, textvariable=status, fg=muted, bg="#f3f7f8", font=(family, 9)).pack(side="left")
    progress = ttk.Progressbar(root, mode="indeterminate")

    def worker(values):
        try:
            events.put((create_report(*values), None))
        except Exception as exc:
            events.put((None, str(exc)))

    def busy(value):
        nonlocal running
        running = value
        for control in controls:
            control.configure(state="disabled" if value else "normal")
        if value:
            status.set("正在核对本机资料，请稍候…")
            progress.pack(fill="x")
            progress.start()
        else:
            progress.stop()
            progress.pack_forget()

    def check():
        try:
            path, error = events.get_nowait()
        except queue.Empty:
            root.after(100, check)
            return
        busy(False)
        if error:
            status.set("报告未生成，请检查输入和保存位置。")
            messagebox.showerror("无法完成核对", error, parent=root)
        else:
            status.set("已保存报告，可继续核对其他资料。")
            try:
                opened = webbrowser.open(path.as_uri())
            except (OSError, webbrowser.Error):
                opened = False
            if not opened:
                messagebox.showinfo("报告已保存", str(path), parent=root)

    def start():
        values = [v.get().strip().strip('"') for v in (source, expected, article)]
        initial = Path(values[0]).expanduser().resolve().parent if values[0] else config.ROOT
        dest = filedialog.asksaveasfilename(
            parent=root, title="保存核对报告，请放在输入文件夹之外",
            initialdir=initial if initial.is_dir() else Path.home(), defaultextension=".html",
            initialfile=datetime.now().strftime("归档核对-%Y%m%d-%H%M%S.html"),
            filetypes=[("HTML 离线报告", "*.html")])
        if dest:
            busy(True)
            threading.Thread(target=worker, args=((*values, dest),), daemon=True).start()
            root.after(100, check)

    action = tk.Button(bottom, text="生成并打开报告", bg=green, fg="white", font=bold,
                       activebackground="#004b43", activeforeground="white", command=start,
                       relief="flat", cursor="hand2", padx=16, pady=7)
    action.pack(side="right", padx=(16, 0))
    controls.append(action)
    root.protocol("WM_DELETE_WINDOW", lambda: None if running else root.destroy())
    root.update_idletasks()
    root.minsize(root.winfo_reqwidth(), root.winfo_reqheight())
    root.mainloop()
    return 0
