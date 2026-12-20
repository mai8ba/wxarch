"""简体中文本机工作台。默认只读本机，联网同步必须由用户明确选择。"""
from __future__ import annotations

import io
import queue
import threading
import webbrowser
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path

from . import __version__, config
from .library import safe_url

MODES = {"audit":"核对缺漏","export":"导出资料","ocr":"图片识别","sync":"同步入库","fetch":"下载正文"}
PROVIDERS = {"本机文件或文件夹":"file","微信官方 · 已授权账号":"wechat","WCPlus · 已有资料":"wcplus"}
STAGES = {"清单与可用内容":[], "仅同步清单":["--stage","catalog"],
          "只补缺失正文":["--stage","body","--missing-only"],
          "只补缺失互动":["--stage","metrics","--missing-only"]}
FETCH = {"只预览待处理文章":["--plan"],"下载未处理文章":[],"只重试失败项":["--failed-only"]}
ARCHIVES = {"图文 HTML 与 Markdown":[],"纯 Markdown":["--md-only"],"PDF 文件":["--pdf-only"],"Word 文件":["--docx-only"]}
ENGINES = {"Windows 系统识别":"windows","本机 RapidOCR":"rapid"}
FORMAT = {"离线资料库":".html","Excel 清单与正文":".xlsx","Markdown 合集":".md","链接及指标表":".csv",
          "Word 文字版":".docx","PDF 文字版":".pdf","JSONL 资料":".jsonl"}


def create_report(source, expected, article, dest):
    """保留旧版调用方式。"""
    return execute("audit", source=source,expected=expected,article=article,dest=dest)[0]


def execute(mode, *, dest, source="", expected="", article="", draft="", limit="", begin="", end="",
            provider="file",stage="清单与可用内容",engine="windows",folder="", pages="",include_images=False,
            progress=None,cancelled=None,selection="",fetch_mode="只预览待处理文章",archive="图文 HTML 与 Markdown"):
    """窗口与命令行共用校验和落盘逻辑，返回可打开的报告及处理提示。"""
    from . import cli, local_service, sync
    if mode not in MODES:
        raise ValueError("请选择一个可用操作。")
    target = Path(dest).expanduser().absolute()
    path = Path(source).expanduser().absolute() if source else None
    args = [mode]
    sync_mode = mode=="sync"
    library_root = None
    if path and mode in ("audit","export") and path.name.lower()=="wxarch.db" and path.parent.name=="data":
        library_root = path.parent.parent
        path = None
    if path and mode!="fetch" and not (sync_mode and provider!="file"):
        snapshot = mode in ("audit","export") and path.suffix.lower() in (".db",".sqlite",".sqlite3")
        args.extend(["--index" if snapshot else "--source",str(path)])
    if mode!="ocr" and article:
        link = safe_url(article)
        if not link:
            raise RuntimeError("文章链接无法识别，请粘贴微信文章地址，或清空此栏核对全部资料。")
        args.extend(["--from-article",link])
    if mode in ("audit","export","fetch"):
        if draft and mode!="fetch":
            args.extend(["--ocr-file",str(Path(draft).expanduser().absolute())])
        if begin or end:
            args.append("--range="+begin+":"+end)
        if limit:
            if not limit.isdecimal() or int(limit)<1:
                raise ValueError("最近篇数需要填写正整数，或者留空查看全部。")
            args.extend(["--limit",limit])
    if mode=="audit":
        if expected:
            args.extend(["--expected",str(Path(expected).expanduser().absolute())])
        args.extend(["--report",str(target)])
    if mode=="export":
        if target.suffix.lower() not in FORMAT.values():
            raise ValueError("请选择支持的导出格式。")
        args.extend(["--out",str(target)])
        if target.suffix.lower()!=".csv":
            args.append("--with-body")
    if mode=="ocr":
        if not path or engine not in ENGINES.values():
            raise ValueError("请先选择微信 HTML 源文件或目录和本机识别方式。")
        if include_images:
            args.append("--include-images")
        args.extend(["--engine",engine,"--review",str(target),"--out",str(target.with_suffix(".jsonl"))])
    if mode=="fetch":
        if not folder or not Path(folder).is_dir():
            raise ValueError("请选择已同步资料的项目文件夹。")
        if not article and not selection:
            raise ValueError("请用一篇文章或保存好的选单确定下载范围。")
        if fetch_mode not in FETCH or archive not in ARCHIVES:
            raise ValueError("请确认任务方式和保存格式。")
        if selection:
            args.extend(["--selection",str(Path(selection).expanduser().absolute())])
        args.extend(["--report",str(target),*FETCH[fetch_mode],*ARCHIVES[archive]])
        ns = cli.build_parser().parse_args(args)
        ns.progress,ns.cancelled = progress,cancelled
        previous=config.ROOT
        output=io.StringIO()
        try:
            config.set_root(folder)
            with redirect_stderr(output), redirect_stdout(output):
                code=ns.func(ns)
        finally:
            config.set_root(previous)
        if code==2:
            return target,"下载已暂停，剩余任务保留在库中。"
        if code:
            raise RuntimeError(output.getvalue().strip() or "下载未完成。")
        return target, "已生成预览，尚未下载。" if ns.plan else "任务结束，请核对报告中的处理结果。"
    if sync_mode:
        if provider not in PROVIDERS.values() or stage not in STAGES:
            raise ValueError("请选择支持的同步来源和内容。")
        if not folder or not Path(folder).is_dir():
            raise ValueError("请选择存放本机资料库的项目文件夹。")
        if provider=="file" and not path:
            raise ValueError("请选取需要同步的资料来源。")
        if provider!="file" and not article:
            raise ValueError("在线同步时请提供目标公众号的一篇文章长链接。")
        if provider!="file" and not pages:
            pages="5"
        if pages:
            if not pages.isdecimal():
                raise ValueError("同步页数需为正整数。")
            args.extend(["--max-pages",pages])
        args.extend(["--provider",provider,"--report",str(target),*STAGES[stage]])
        ns = cli.build_parser().parse_args(args)
        previous = config.ROOT
        try:
            config.set_root(folder)
            try:
                result = sync.synchronize(ns, progress=progress, cancelled=cancelled)
            except Exception:
                if (config.ROOT/"data"/"wxarch.db").is_file():
                    local_service.event("sync","error")
                raise
            if not result["done"]:
                local_service.event("sync","pause")
            status = "已读到来源末页" if result["done"] else "已暂停，保留断点"
            return target, f"{status}，去重 {result['distinct']} 篇，新增 {result['added']} 篇。"
        finally:
            config.set_root(previous)
    output = io.StringIO()
    previous=config.ROOT
    try:
        if library_root:
            config.set_root(library_root)
        with redirect_stdout(output),redirect_stderr(output):
            code = cli.main(args)
    finally:
        config.set_root(previous)
    if code == 0:
        return target, "报告和识别稿均已保存。" if mode=="ocr" else "已保存，可以继续处理其他资料。"
    if mode=="ocr" and code==2 and target.is_file():
        return target, "部分图片没有可用文字，请查看复核页。"
    raise RuntimeError(output.getvalue().strip() or "生成文件失败。")


def show(args):
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError as exc:
        raise RuntimeError("图形入口需要带 Tk 的 Python，也可直接使用命令行。") from exc
    try:
        root = tk.Tk()
    except tk.TclError as exc:
        raise RuntimeError("当前环境无法打开桌面窗口，可使用 audit 或 export 命令。") from exc
    root.title("wxarch  ·  公众号资料工作台")
    bg,ink,muted,green,light = "#f2f6f6","#16333d","#536b71","#00675c","#e3f4ee"
    root.configure(bg=bg)
    family = "Microsoft YaHei UI" if root.tk.call("tk", "windowingsystem")=="win32" else "TkDefaultFont"
    normal,bold,small = (family,10),(family,10,"bold"),(family,9)
    pad = 24
    mode = tk.StringVar(value="audit")
    source = tk.StringVar(value=str(Path(args.source).resolve()) if args.source else "")
    expected,article,draft,limit,begin,end,pages = [tk.StringVar() for _ in range(7)]
    project = tk.StringVar(value=str(config.ROOT) if (config.ROOT/"data"/"wxarch.db").is_file() else "")
    selection=tk.StringVar()
    fetch_mode=tk.StringVar(value=next(iter(FETCH)))
    archive=tk.StringVar(value=next(iter(ARCHIVES)))
    picker = tk.StringVar(value=next(iter(PROVIDERS)))
    stage = tk.StringVar(value=next(iter(STAGES)))
    engine = tk.StringVar(value=next(iter(ENGINES)))
    include_images = tk.BooleanVar(value=False)
    export_format = tk.StringVar(value=next(iter(FORMAT)))
    status,hint = tk.StringVar(),tk.StringVar()
    events,stop = queue.Queue(),threading.Event()
    running = False
    controls, panels, radios = [],{},{}
    head = tk.Frame(root,bg=green,padx=pad,pady=15)
    head.pack(fill="x")
    tk.Label(head,text="公众号资料工作台",fg="white",bg=green,font=(family,15,"bold")).pack(side="left")
    tk.Label(head,text="wxarch   /   "+__version__,bg=green,fg="#d0eee8",font=normal).pack(side="right")
    bar = tk.Frame(root,bg="white",padx=pad,pady=12)
    bar.pack(fill="x")
    for i,(key,title) in enumerate(MODES.items()):
        b=tk.Radiobutton(bar,text=title,value=key,variable=mode,indicatoron=False,
                         command=lambda:layout(),background="white",selectcolor=light,
                         fg=green,activebackground=light,font=bold,cursor="hand2",pady=7,relief="flat",
                         borderwidth=0,highlightthickness=0)
        b.grid(row=0,column=i,sticky="ew",padx=1)
        bar.columnconfigure(i,weight=1,uniform="choice")
        controls.append(b)
        radios[key]=b
    form=tk.Frame(root,bg="white",padx=pad,pady=5)
    form.pack(fill="both",expand=True)
    form.columnconfigure(0,weight=1)

    def choose(var,directory=False,patterns=None):
        if directory:
            value=filedialog.askdirectory(parent=root,title="选择本机文件夹",mustexist=True)
        else:
            value=filedialog.askopenfilename(parent=root,title="选择本机资料",filetypes=[
                ("本机资料",patterns or "*.txt *.csv *.tsv *.xlsx *.json *.jsonl *.ndjson *.zip *.md *.html *.htm *.db *.sqlite"),
                ("全部文件","*.*")])
        if value:
            var.set(value)

    def section(key):
        frame=tk.Frame(form,bg="white")
        frame.columnconfigure(0,weight=1)
        panels[key]=frame
        return frame

    def label(frame,text,**kw):
        return tk.Label(frame,text=text,font=kw.pop("font",bold),bg="white",fg=kw.pop("fg",ink),**kw)

    def field(key,text,var,buttons=()):
        f=section(key)
        label(f,text).grid(row=0,column=0,columnspan=3,sticky="w",pady=(4,5))
        box=ttk.Entry(f,textvariable=var,font=normal,width=44)
        box.grid(row=1,column=0,sticky="ew",ipady=4)
        controls.append(box)
        for i,(name,handler) in enumerate(buttons,1):
            button=ttk.Button(f,text=name,command=handler,width=10)
            button.grid(row=1,column=i,padx=(7,0),ipady=3)
            controls.append(button)

    field("source","本机资料　·　文件夹、清单或归档文件",source,
          (("选文件夹",lambda:choose(source,True)),("选文件",lambda:choose(source))))
    field("article","同一公众号的一篇文章链接",article)
    field("expected","对照清单　·　可选，逐条核对本地缺失",expected,
          (("选清单",lambda:choose(expected)),("清空",lambda:expected.set(""))))
    field("draft","图片识别稿　·　可选，单独关联已提取的文字",draft,
          (("选 JSONL",lambda:choose(draft,patterns="*.jsonl")),("清空",lambda:draft.set(""))))
    field("selection","限定选单　·　使用核对报告或资料库保存的 JSON",selection,
          (("选文件",lambda:choose(selection,patterns="*.json")),("清空",lambda:selection.set(""))))
    field("project","资料库位置　·　保留文章与同步进度",project,
          (("选文件夹",lambda:choose(project,True)),))
    datebox=section("dates")
    for i,(title,variable,width) in enumerate((("起始日",begin,12),("结束日",end,12),("最近篇数",limit,7))):
        label(datebox,title).grid(row=0,column=i*2,sticky="w",padx=(0 if i==0 else 12,6))
        box=ttk.Entry(datebox,textvariable=variable,font=normal,width=width)
        box.grid(row=0,column=i*2+1,ipady=4,sticky="ew")
        datebox.columnconfigure(i*2+1,weight=1)
        controls.append(box)
    datebox.columnconfigure(0,weight=0)

    def combo(key,title,var,values):
        f=section(key)
        f.columnconfigure(0,weight=0)
        f.columnconfigure(1,weight=1)
        label(f,title).grid(row=0,column=0,padx=(0,14))
        widget=ttk.Combobox(f,textvariable=var,values=list(values),state="readonly",font=normal,width=22)
        widget.grid(row=0,column=1,ipady=3,sticky="ew")
        widget.bind("<<ComboboxSelected>>",lambda e:layout())
        controls.append(widget)
        return widget

    combo("operation","任务方式",fetch_mode,FETCH)
    combo("archive","保存格式",archive,ARCHIVES)
    combo("format","导出格式",export_format,FORMAT)
    combo("engine","识别方式",engine,ENGINES)
    include=ttk.Checkbutton(section("pictures"),text="在复核页嵌入本机原图，点选文字可定位图中位置（最多 96 MiB）",
                            variable=include_images)
    include.grid(row=0,column=0,sticky="w")
    controls.append(include)
    combo("picker","选择来源",picker,PROVIDERS)
    stages=combo("stage","同步内容",stage,STAGES)
    label(panels["stage"],"本次页数上限").grid(row=0,column=2,padx=(14,7))
    pagebox=ttk.Entry(panels["stage"],textvariable=pages,width=8,font=normal)
    pagebox.grid(row=0,column=3,ipady=4)
    controls.append(pagebox)
    about=tk.Label(form,textvariable=hint,bg="white",fg=muted,font=small,justify="left",anchor="w")
    bottom=tk.Frame(root,bg=bg,padx=pad,pady=16)
    bottom.pack(fill="x")
    message=tk.Label(bottom,textvariable=status,fg=muted,bg=bg,font=small,justify="left",anchor="w")
    message.pack(side="left",fill="x",expand=True)
    progressbar=ttk.Progressbar(root,mode="indeterminate")

    def layout():
        action=mode.get()
        if action!="fetch":
            fetch_mode.set(next(iter(FETCH)))
        service=PROVIDERS[picker.get()]
        allowed=list(STAGES)[:2] if service=="wechat" else list(STAGES)
        stages.configure(values=allowed)
        if stage.get() not in allowed:
            stage.set(allowed[0])
        views={
            "audit":(["source","article","expected","draft","dates"],
                     "留空读取当前项目库。链接和日期可选，日期按 2026-01-31 填写。",
                     "生成并打开报告"),
            "export":(["source","article","draft","dates","format"],
                      "范围留空会导出当前资料。日期按 2026-01-31 填写。资料库包含本地正文。",
                      "保存导出结果"),
            "ocr":(["source","engine","pictures"],
                   "只读取本机微信 HTML 短文和纯图文章，优先使用本地图片，缺图时核对同名 Word。\n"
                   "输出同名的识别稿 JSONL 和复核页 HTML，原始文件保持不变。","识别并打开复核页"),
            "fetch":(["project","article","selection","dates","operation","archive"],
                     "用文章链接或选单指定范围。篇数按每个号限制，留空处理全部符合条件的文章。\n"
                     "仅下载有权保存的公开内容。遇到验证请暂停，在原平台正常查看。",
                     "生成任务预览" if FETCH[fetch_mode.get()]==["--plan"] else "联网下载并查看报告"),
            "sync":(["picker"]+(["source"] if service=="file" else [])+["article","project","stage"],
                    {"file":"按文章标识更新项目库，链接和页数可选。同一范围中断后可以继续。",
                     "wechat":"仅限自己管理或已获授权的账号。需在本机配置 WXARCH_ACCESS_TOKEN。\n"
                              "请填入该号文章长链接，页数留空时读取 5 页。仅同步已发布素材。",
                     "wcplus":"需配置 WCPLUS_API_TOKEN。只读已采集资料，使用目标号文章长链接。\n"
                              "页数留空时读取 5 页。不会发起新采集或收费调用。"}[service],
                    "同步并查看报告" if service=="file" else "联网同步并查看报告")
        }
        sections,text,button=views[action]
        for frame in panels.values():
            frame.grid_forget()
        for i,key in enumerate(sections):
            panels[key].grid(row=i,column=0,sticky="ew",pady=(2,10))
        about.grid(row=len(sections),column=0,sticky="ew",pady=(0,8))
        hint.set(text)
        submit.configure(text=button)
        status.set(("本次将从已授权接口读取数据。" if service!="file" else "本次会更新选定的本机资料库。")
                   if action=="sync" else "将请求公开文章并保存到项目文件夹。"
                   if action=="fetch" and "--plan" not in FETCH[fetch_mode.get()] else "只读取本机文件，保留原始资料。")

    def worker(operation,kwargs):
        try:
            result=execute(operation,**kwargs,progress=lambda data:events.put(("page",data)),cancelled=stop.is_set)
            events.put(("done",result))
        except (Exception,SystemExit) as exc:
            events.put(("error",str(exc)))

    def busy(value):
        nonlocal running
        running=value
        for w in controls:
            w.configure(state="disabled" if value else "readonly" if isinstance(w,ttk.Combobox) else "normal")
        if value:
            stop.clear()
            status.set("正在处理，请稍候…")
            progressbar.pack(fill="x")
            progressbar.start()
            if mode.get()=="sync" or mode.get()=="fetch" and "--plan" not in FETCH[fetch_mode.get()]:
                pause.configure(state="normal",text="本篇后暂停" if mode.get()=="fetch" else "本页后暂停")
                pause.pack(side="right")
        else:
            progressbar.stop()
            progressbar.pack_forget()
            pause.pack_forget()

    def check():
        try:
            event,value=events.get_nowait()
        except queue.Empty:
            root.after(100,check)
            return
        if event=="page":
            if not stop.is_set():
                status.set(f"正文已处理 {value['processed']} / {value['total']} 篇。" if "processed" in value else
                           f"已存 {value['pages']} 页，读到 {value['records']} 条，新增 {value['added']} 篇。")
            root.after(5,check)
            return
        busy(False)
        if event=="error":
            status.set("请检查输入和保存位置。")
            messagebox.showerror("无法完成操作",value,parent=root)
            return
        path,note=value
        status.set(note)
        if path.suffix.lower()==".html":
            try:
                if webbrowser.open(path.as_uri()):
                    return
            except (OSError,webbrowser.Error):
                pass
        messagebox.showinfo("文件已保存",str(path),parent=root)

    def start():
        operation=mode.get()
        variables=dict(source=source,expected=expected,article=article,draft=draft,limit=limit,
                       begin=begin,end=end,folder=project,pages=pages,stage=stage,selection=selection,
                       fetch_mode=fetch_mode,archive=archive)
        vals={k:v.get().strip().strip('"') for k,v in variables.items()}
        vals.update(provider=PROVIDERS[picker.get()],engine=ENGINES[engine.get()],include_images=include_images.get())
        try:
            initial=Path(vals["source"]).expanduser().resolve().parent if vals["source"] else config.ROOT
        except (RuntimeError, ValueError, OSError):
            initial=Path.home()
        kind=export_format.get() if operation=="export" else {"audit":"归档核对","ocr":"图片文字复核","sync":"同步核对","fetch":"下载任务"}[operation]
        extension=FORMAT.get(kind,".html")
        dest=filedialog.asksaveasfilename(
            parent=root,title="保存到输入文件夹之外",initialdir=initial if initial.is_dir() else Path.home(),
            defaultextension=extension,initialfile=kind+datetime.now().strftime("-%Y%m%d-%H%M%S")+extension,
            filetypes=[(kind,"*"+extension)])
        if dest:
            vals["dest"]=dest
            busy(True)
            threading.Thread(target=worker,args=(operation,vals),daemon=True).start()
            root.after(100,check)

    def request_pause():
        stop.set()
        pause.configure(state="disabled")
        status.set("正在保存进度，完成后暂停。")

    submit=tk.Button(bottom,bg=green,fg="white",font=bold,activebackground="#004b43",activeforeground="white",
                     command=start,relief="flat",cursor="hand2",padx=16,pady=7)
    submit.pack(side="right",padx=(12,0))
    controls.append(submit)
    pause=ttk.Button(bottom,text="本页后暂停",command=request_pause)
    root.protocol("WM_DELETE_WINDOW",lambda:None if running else root.destroy())
    layout()
    root.update_idletasks()
    width=max(root.winfo_reqwidth(),int(root.winfo_fpixels("1i")*6.85))
    message.configure(wraplength=int(width*0.55))
    about.configure(wraplength=width-2*pad)
    root.minsize(width,1)
    root.mainloop()
    return 0
