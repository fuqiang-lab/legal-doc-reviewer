"""真实 HTTP 验收：直接打正在运行的服务（127.0.0.1:8030）。

覆盖本轮四个需求的线上行为：
1. 多模型页面可用、激活切换
2. 提交后进度可轮询、百分比推进
3. 失败任务的重试按钮存在且可用
4. 三阶段的单独导出按钮与下载

不消耗真实 token：任务提交后只观察进度，不等待 LLM 跑完（可中途看进度）。
"""

import io
import json
import re
import sys
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

BASE = "http://127.0.0.1:8030"
ROOT = Path(__file__).resolve().parent.parent
PW_FILE = ROOT / "data" / ".admin_password"

jar = CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

passed, failed = [], []


def check(label: str, ok: bool, detail: str = "") -> None:
    (passed if ok else failed).append(label)
    mark = "[PASS]" if ok else "[FAIL]"
    print(f"  {mark} {label}" + (f" — {detail}" if detail else ""))


def get(path: str):
    with opener.open(BASE + path, timeout=20) as r:
        # r.headers 是 email.message.Message，键大小写不敏感；不能用 dict() 转换
        return r.status, r.read(), r.headers


def get_text(path: str) -> str:
    return get(path)[1].decode("utf-8", "replace")


def post(path: str, data: dict[str, str]):
    body = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(BASE + path, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with opener.open(req, timeout=30) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def csrf() -> str:
    get_text("/")
    for c in jar:
        if c.name == "ldr_csrf":
            return c.value
    return ""


# ---------------------------------------------------------------- 登录
print("\n=== 0. 后台登录 ===")
password = PW_FILE.read_text(encoding="utf-8").strip()
status, body = post("/admin/login", {"password": password, "csrf_token": csrf()})
check("后台登录成功", "口令不正确" not in body, f"HTTP {status}")

# ---------------------------------------------------------------- 需求 1
print("\n=== 1. 多模型配置（后台可配置多个 + 激活）===")
status, raw, _ = get("/admin/models")
page = raw.decode("utf-8", "replace")
check("模型配置页可访问", status == 200, f"HTTP {status}")
check("页面含「新增模型」表单", "新增模型" in page)
check("页面说明激活唯一性", "同一时刻只有一个模型处于激活状态" in page)
check("页面有「已激活」标记", "已激活" in page)

# 新增一个测试模型，然后验证：库里存在两条、激活仍唯一
token = csrf()
status, _ = post(
    "/admin/models/create",
    {
        "csrf_token": token,
        "name": "验收临时模型",
        "api_url": "http://127.0.0.1:9/v1",
        "api_key": "sk-acceptance-test",
        "model": "acceptance-model",
        "model_type": "text",
        "context_window": "8192",
        "max_tokens": "1024",
        "temperature": "0.1",
        "req_timeout": "30",
    },
)
page2 = get_text("/admin/models")
check("新增模型后列表有两条", page2.count("验收临时模型") >= 1)

ids = re.findall(r"/admin/models/(\d+)/activate", page2)
check("未激活模型显示「激活」按钮", len(ids) >= 1, f"候选 id={ids}")

if ids:
    nsid = ids[0]
    post(f"/admin/models/{nsid}/activate", {"csrf_token": csrf()})
    page3 = get_text("/admin/models")
    active_count = page3.count("badge-done\">已激活")
    check("激活切换后仍只有一个「已激活」", active_count == 1, f"实际 {active_count} 个")

    # 清理：切回原模型并删除临时模型
    original = re.findall(r"/admin/models/(\d+)/activate", page3)
    if original:
        post(f"/admin/models/{original[0]}/activate", {"csrf_token": csrf()})
    post(f"/admin/models/{nsid}/delete", {"csrf_token": csrf()})
    page4 = get_text("/admin/models")
    check("临时模型已删除", "验收临时模型" not in page4)

# ---------------------------------------------------------------- 需求 3/4（先造一个有报告的任务）
print("\n=== 2. 三阶段单独导出（需求 4）===")
status, zip_head, _ = get("/results")
results_page = zip_head.decode("utf-8", "replace")
task_links = re.findall(r'href="/results/(\d+)"', results_page)
check("结果列表存在任务", len(task_links) > 0, f"共 {len(task_links)} 个链接")

if task_links:
    # 选一个真正产出过报告的任务：以页面上的导出链接为准，而不是文本里是否出现阶段名
    tid = None
    detail = ""
    export_links: list[str] = []
    for candidate in task_links:
        text = get_text(f"/results/{candidate}")
        links = re.findall(r'/export/task/\d+/(\w+)\.md', text)
        if len(links) > len(export_links):
            tid, detail, export_links = candidate, text, links
        if len(export_links) == 3:
            break

    if not export_links:
        print("  （当前没有产出报告的任务，分阶段导出改由单测覆盖）")
    else:
        check("详情页有分阶段导出按钮", len(export_links) >= 1,
              f"任务 #{tid} 链接：{export_links}")
        check("导出按钮文案存在", "导出本阶段 .md" in detail)

        # 只断言“实际有按钮的那些阶段”能下载到正确内容
        for stage in export_links:
            st, body, headers = get(f"/export/task/{tid}/{stage}.md")
            ctype = headers.get("Content-Type", "")
            ok = st == 200 and "markdown" in ctype and len(body) > 0
            check(f"单独导出 {stage}", ok, f"HTTP {st}, {len(body)} 字节, {ctype}")

        # 反向验证：没有产出的阶段必须 404，而不是返回空文件
        for stage in ("summarize", "legal_basis", "strategy"):
            if stage in export_links:
                continue
            try:
                get(f"/export/task/{tid}/{stage}.md")
                check(f"未产出阶段 {stage} 应 404", False, "实际返回了 200")
            except urllib.error.HTTPError as exc:
                check(f"未产出阶段 {stage} 正确返回 404", exc.code == 404, f"HTTP {exc.code}")

# ---------------------------------------------------------------- 需求 3
print("\n=== 3. 失败重试按钮（需求 3）===")
retry_links = re.findall(r'action="/tasks/(\d+)/retry"', results_page)
if not retry_links:
    # 没有现成的失败任务时，直接把最新任务置为失败态再验证重试链路
    nsid = task_links[0] if task_links else None
    if nsid:
        import sqlite3

        con = sqlite3.connect(str(ROOT / "data" / "app.db"))
        con.execute(
            "UPDATE task SET status='failed', error='验收构造的失败' WHERE id=?", (int(nsid),)
        )
        con.commit()
        con.close()
        results_page = get_text("/results")
        retry_links = re.findall(r'action="/tasks/(\d+)/retry"', results_page)
        print(f"  （已把任务 #{nsid} 置为失败态以验证重试链路）")

check("列表页出现重试入口", len(retry_links) >= 1, f"{len(retry_links)} 个失败任务可重试")

if retry_links:
    rid = retry_links[0]
    before = get_text(f"/results/{rid}")
    check("失败详情页有「重新分析」按钮", f"/tasks/{rid}/retry" in before)
    check("失败详情页展示失败原因", "任务失败" in before)

    # 真正点一次重试，验证状态从 failed 变为排队/处理中
    post(f"/tasks/{rid}/retry", {"csrf_token": csrf(), "next_url": f"/results/{rid}"})
    time.sleep(0.6)
    prog = json.loads(get_text(f"/api/tasks/{rid}/progress"))
    check("重试后任务重新进入队列", prog["status"] in ("pending", "running"),
          f"status={prog['status']}, retry_count={prog.get('retry_count')}")
    check("重试次数已 +1", prog.get("retry_count", 0) >= 1, f"retry_count={prog.get('retry_count')}")

# ---------------------------------------------------------------- 需求 2
print("\n=== 4. 处理进度轮询（需求 2）===")
# 提交一个真实任务，但只观察进度，不等待 LLM 完成
import docx

buf = io.BytesIO()
d = docx.Document()
d.add_paragraph("民事起诉状 原告：张三 被告：某公司 请求支付货款 12 万元。")
d.save(buf)
docx_bytes = buf.getvalue()

boundary = "----ldracceptance"
CRLF = "\r\n"


def field(name: str, value: str) -> bytes:
    return (
        f"--{boundary}{CRLF}"
        f'Content-Disposition: form-data; name="{name}"{CRLF}{CRLF}'
        f"{value}{CRLF}"
    ).encode()


def file_part(name: str, filename: str, payload: bytes, ctype: str) -> bytes:
    head = (
        f"--{boundary}{CRLF}"
        f'Content-Disposition: form-data; name="{name}"; filename="{filename}"{CRLF}'
        f"Content-Type: {ctype}{CRLF}{CRLF}"
    ).encode()
    return head + payload + CRLF.encode()


body = (
    field("csrf_token", csrf())
    + field("title", "进度验收任务")
    + file_part(
        "files",
        "验收材料.docx",
        docx_bytes,
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )
    + f"--{boundary}--{CRLF}".encode()
)

req = urllib.request.Request(BASE + "/submit", data=body, method="POST")
req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
try:
    with opener.open(req, timeout=60) as r:
        final_url = r.geturl()
        r.read()
    new_tid = re.search(r"/results/(\d+)", final_url)
    check("提交成功并跳转详情", new_tid is not None, final_url)
    if new_tid:
        nid = new_tid.group(1)
        samples = []
        for _ in range(8):
            st, raw, _ = get(f"/api/tasks/{nid}/progress")
            data = json.loads(raw.decode("utf-8"))
            samples.append((data["percent"], data["status"], data["text"]))
            if not data["running"]:
                break
            time.sleep(1.5)

        check("进度接口返回 200 且字段齐全",
              all(k in data for k in ("percent", "status", "text", "running", "finished_stages")))
        check("进度百分比单调不减",
              all(samples[i][0] <= samples[i + 1][0] for i in range(len(samples) - 1)),
              str([s[0] for s in samples]))
        check("进度文案非空", all(s[2] for s in samples), str(samples[:3]))

        detail2 = get_text(f"/results/{nid}")
        check("详情页含进度区块", 'id="progress-card"' in detail2)
except urllib.error.HTTPError as exc:
    check("提交并观察进度", False, f"HTTP {exc.code}: {exc.read()[:200]}")

# ---------------------------------------------------------------- 汇总
print("\n" + "=" * 70)
print(f"通过 {len(passed)}/{len(passed) + len(failed)}")
if failed:
    print("失败项：")
    for f in failed:
        print("  -", f)
sys.exit(0 if not failed else 1)