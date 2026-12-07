#!/usr/bin/env python3
"""段永平雪球监控兜底通道。

背景：2026-12-07 起 api.xueqiu.com / xueqiu.com 的 user_timeline JSON 被阿里云 WAF 拦截，
GitHub Actions 每轮 405。本脚本不改 WAF、不逆向 cookie，改用 WorkBuddy 内置浏览器
渲染公开个人主页，从 DOM 文章卡片读取最近动态，按内容指纹去重后继续推送 ntfy。

流程：
  bsk open -> 跳过登录浮层 -> bsk read article 卡片 -> 去重 -> publish()

状态：web_state.json（本地，不入库）。首跑只建基线，不刷屏。
"""
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import unicodedata

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import xq_push as x  # noqa: E402

PROFILE_URL = "https://www.xueqiu.com/u/1247347556"
BSK_SCOPE = "xq-web"
STATE_FILE = HERE / "web_state.json"
WEB_ARCHIVE = HERE / "archive" / "web_items.jsonl"
MAX_PER_RUN = 3

NAME = "大道无形我有型"
TIME_RE = re.compile(
    r"(?P<time>\d{1,2}分钟前|\d{1,2}小时前|昨天\s*\d{1,2}:\d{2}|\d{4}-\d{2}-\d{2}\s*\d{1,2}:\d{2})"
)
SOURCE_RE = re.compile(r"(?:iPhone|iPad|Android|Web|网页版)")
UI_RE = re.compile(
    r"查看对话|展开|收起|网页链接|转发\s*\d*|讨论\s*\d*|赞\s*\d*|收藏|投诉"
)


def log(msg):
    print(f"[xq-web] {msg}")


def load_env():
    p = HERE / "local.env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def run_bsk(*args, timeout=30):
    cmd = ["bsk", *args]
    p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def ensure_daemon():
    code, out = run_bsk("status", timeout=10)
    if code != 0 or "daemon version" not in out:
        run_bsk("daemon", "start", timeout=30)
        time.sleep(2)


def sync_json():
    code, out = run_bsk("sync", "--scope", BSK_SCOPE, "--json", timeout=30)
    if code != 0:
        raise RuntimeError(f"bsk sync 失败：{out[:300]}")
    try:
        return json.loads(out)
    except Exception as e:
        raise RuntimeError(f"bsk sync 输出不是 JSON：{e}; {out[:200]}")


def find_ref(vom, needle):
    # 只在顶层 L1 里找 ref，避免误点页面内容
    block = vom.split("L1 ", 1)[1] if "L1 " in vom else ""
    block = block.split("L2 ", 1)[0]
    if needle == "跳过":
        m = re.search(r'(@e\d+) link "跳过"', block)
    else:
        m = re.search(r'(@e\d+)', block)
    return m.group(1) if m else None


def dismiss_overlays(limit=4):
    """雪球未登录会出现登录浮层，WorkBuddy 环境偶尔有企业微信遮罩；只关闭顶层，不登录。"""
    for _ in range(limit):
        d = sync_json()
        vom = d.get("vom") or ""
        target = None
        if "link \"跳过\"" in vom:
            target = find_ref(vom, "跳过")
        elif 'image "企业微信"' in vom:
            target = find_ref(vom, "企业微信")
        if not target:
            return True
        obs = d.get("observation_id") or ""
        if not obs:
            raise RuntimeError("需要点击浮层但没有 observation_id")
        run_bsk("click", target, "--scope", BSK_SCOPE, "--observation", obs, timeout=15)
        time.sleep(2)
    d = sync_json()
    vom = d.get("vom") or ""
    if 'image "企业微信"' in vom or "link \"跳过\"" in vom:
        raise RuntimeError("顶层浮层未关闭")
    return True


def open_profile():
    """打开主页。雪球未登录会有登录浮层；只点「跳过」，不做登录。"""
    ensure_daemon()
    code, out = run_bsk("open", PROFILE_URL, "--scope", BSK_SCOPE, timeout=45)
    if code != 0 and "explicit current observation" in out:
        # 会话复用时 open 可能要求显式观察；同步一次再带上 observation
        d = sync_json()
        obs = d.get("observation_id") or ""
        code, out = run_bsk("open", PROFILE_URL, "--scope", BSK_SCOPE,
                            "--observation", obs, timeout=45)
    if code != 0 and "session" not in out:
        raise RuntimeError(f"bsk open 失败：{out[:300]}")
    time.sleep(3)
    dismiss_overlays()
    return True


def read_cards():
    code, out = run_bsk(
        "read",
        "--scope", BSK_SCOPE,
        "--selector", "article",
        "--fields-json", '[{"key":"text","read":"text"}]',
        "--max-nodes", "12",
        "--json",
        timeout=30,
    )
    if code != 0:
        raise RuntimeError(f"bsk read 失败：{out[:300]}")
    try:
        data = json.loads(out)
    except Exception as e:
        raise RuntimeError(f"bsk read 输出不是 JSON：{e}; {out[:200]}")
    items = data.get("items") or []
    if not items:
        raise RuntimeError("页面没有 article 卡片（可能被浮层挡住或页面改版）")
    cards = []
    for it in items:
        text = ((it or {}).get("values") or {}).get("text") or ""
        if text.strip():
            cards.append(text.strip())
    return cards


def normalize(text):
    s = unicodedata.normalize("NFKC", text)
    s = s.replace(NAME, "", 1)
    m = TIME_RE.search(s)
    when = ""
    if m:
        when = re.sub(r"\s+", " ", m.group("time")).strip()
        s = s.replace(m.group("time"), " ", 1)
    src = SOURCE_RE.search(s)
    source = src.group(0) if src else ""
    if src:
        s = s.replace(src.group(0), " ", 1)
    s = UI_RE.sub(" ", s)
    s = re.sub(r"[$（）()：:·\s\u3000]+", "", s)
    return {"text": s, "when": when, "source": source}


def kind_of(text):
    t = text.replace(NAME, "", 1)
    if t.lstrip().startswith("回复@") or "回复@" in t[:40]:
        return "回复"
    if "@" in t and "：" in t:
        return "转发"
    return "发帖"


def make_item(raw):
    # 互动计数（点赞/讨论数、列表末尾的小数字）会变化，不能进指纹；
    # 卡片正文总以「收藏」后的投诉/按钮区收尾，取它之前的核心内容。
    core = raw.split("收藏", 1)[0]
    n = normalize(core)
    fp = hashlib.sha256(n["text"].encode("utf-8")).hexdigest()[:16]
    kind = kind_of(raw)
    body = UI_RE.sub(" ", core.replace(NAME, "", 1)).strip()
    body = re.sub(
        r"^\s*(?:\d{1,2}分钟前|\d{1,2}小时前|昨天\s*\d{1,2}:\d{2}|"
        r"\d{4}-\d{2}-\d{2}\s*\d{1,2}:\d{2})\s*·?\s*(?:来自\s*\S+)?\s*",
        "", body,
    ).strip()
    body = re.sub(r"\s{3,}", "\n", body)
    body = re.sub(r"[ \t]{2,}", " ", body).strip()
    title = f"段永平 · {kind}"
    if n["when"]:
        title += f" · {n['when']}"
    return {
        "fp": fp,
        "title": title,
        "body": body,
        "when": n["when"],
        "source": n["source"],
        "raw": raw,
    }


def load_state():
    try:
        s = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(s.get("seen"), list):
            s["seen"] = []
        return s
    except Exception:
        return {"seen": [], "seeded": False, "last_run": ""}


def save_state(s):
    s["seen"] = list(dict.fromkeys(str(v) for v in s.get("seen", [])))[-1000:]
    s["last_run"] = dt.datetime.now(x.CST).isoformat(timespec="seconds")
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def append_archive(items):
    if not items:
        return
    WEB_ARCHIVE.parent.mkdir(parents=True, exist_ok=True)
    with WEB_ARCHIVE.open("a", encoding="utf-8") as f:
        for it in items:
            row = {
                "id": it["fp"],
                "kind": "web",
                "title": it["title"],
                "text": it["body"],
                "source": it["source"],
                "url": PROFILE_URL,
                "ts": dt.datetime.now(x.CST).isoformat(timespec="seconds"),
            }
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def publish_one(cfg, item):
    payload = {
        "topic": cfg["ntfy_topic"],
        "title": item["title"],
        "message": item["body"],
        "click": cfg["profile_url"],
    }
    return x.publish(cfg, payload)


def main():
    load_env()
    cfg = x.load_config()
    open_profile()
    cards = read_cards()
    items = [make_item(t) for t in cards]
    state = load_state()
    seen = set(state["seen"])

    if not state.get("seeded"):
        state["seen"] = [i["fp"] for i in items]
        state["seeded"] = True
        save_state(state)
        log(f"基线已建立：{len(items)} 条，不推送历史内容")
        return 0

    fresh = [i for i in items if i["fp"] not in seen]
    if not fresh:
        save_state(state)
        log("无新动态")
        return 0

    # 页面从新到旧；通知按时间正序推，最多 3 条
    fresh = list(reversed(fresh))[-MAX_PER_RUN:]
    pushed = []
    failed = []
    for it in fresh:
        ok = publish_one(cfg, it)
        (pushed if ok else failed).append(it)
        if ok:
            seen.add(it["fp"])
            append_archive([it])
        else:
            # 失败不写 seen，下一轮自动重试
            break

    state["seen"] = list(seen)
    save_state(state)
    log(f"本轮完成：成功 {len(pushed)} 条，失败 {len(failed)} 条")
    return 0 if not failed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        log(f"失败：{e}")
        raise SystemExit(2)
