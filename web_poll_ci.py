#!/usr/bin/env python3
"""段永平雪球监控 —— CI（GitHub Actions）通道。

与 web_poll.py 的区别：采集驱动从本机 bsk 换成 xq_fetch.js（Playwright 无头浏览器），
可以跑在 GitHub Actions / 任意有 Node 的机器上，不再依赖本机 WorkBuddy 浏览器。
去重、归档、推送逻辑全部复用 web_poll.py，保证与历史状态兼容。

流程：
  node xq_fetch.js -> [{id,text}] -> make_item -> 按帖子 ID 去重 -> publish ntfy
状态：web_state_ci.json（存已推送的帖子 ID，入库持久化，避免 CI 干净环境重复推送）。
指纹用帖子数字 ID 而非文本——相对时间/互动数会变，文本指纹会漂移导致重复推送。
"""
import json
import os
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import web_poll as w  # noqa: E402  复用归一化/推送逻辑
import xq_push as x   # noqa: E402

FETCH_JS = HERE / "xq_fetch.js"
STATE_FILE = HERE / "web_state_ci.json"


def log(msg):
    print(f"[xq-ci] {msg}")


def load_env():
    p = HERE / "local.env"
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


def read_cards():
    env = os.environ.copy()
    # 让 node 在全局装了 playwright 的机器上也能解析到模块
    if not env.get("NODE_PATH") and pathlib.Path("/Users/dzp/node_modules/playwright").exists():
        env["NODE_PATH"] = "/Users/dzp/node_modules"
    p = subprocess.run(
        ["node", str(FETCH_JS)],
        text=True, capture_output=True, timeout=120, env=env,
    )
    if p.returncode != 0:
        raise RuntimeError(f"xq_fetch.js 失败：{(p.stderr or '')[:300]}")
    try:
        cards = json.loads(p.stdout)
    except Exception as e:
        raise RuntimeError(f"xq_fetch.js 输出不是 JSON：{e}; {(p.stdout or '')[:200]}")
    out = []
    for c in cards:
        if not isinstance(c, dict) or not c.get("text", "").strip():
            continue
        cid = str(c.get("id") or "").strip()
        if not cid:
            log(f"警告：卡片无帖子 ID，跳过：{c['text'][:40]}")
            continue
        out.append({"id": cid, "text": c["text"].strip()})
    if not out:
        raise RuntimeError("没有抓到带 ID 的动态卡片")
    return out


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
    import datetime as dt
    s["last_run"] = dt.datetime.now(x.CST).isoformat(timespec="seconds")
    tmp = STATE_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def main():
    load_env()
    cfg = x.load_config()
    cards = read_cards()
    # 页面 DOM 里同一条帖子可能出现在多个区块（置顶区 + 正常信息流 + 转发引用），
    # 被 xq_fetch.js 抓成多张卡片。若不在「批内」先去重，下面 fresh 只跟历史 seen
    # 比较时，这一批里的 N 个同 ID 副本会被当成 N 条新帖连推 N 次（典型 3 次）。
    items = []
    batch_ids = set()
    dup_in_batch = 0
    for c in cards:
        cid = str(c["id"] or "").strip()
        if cid in batch_ids:
            dup_in_batch += 1
            continue
        batch_ids.add(cid)
        it = w.make_item(c["text"])
        it["fp"] = c["id"]  # 用帖子数字 ID 作稳定指纹，覆盖文本指纹
        it["url"] = f"https://xueqiu.com/1247347556/{c['id']}"
        items.append(it)
    if dup_in_batch:
        log(f"批内去重：丢弃 {dup_in_batch} 张重复卡片（同帖在页面多次渲染）")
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
    fresh = list(reversed(fresh))[-w.MAX_PER_RUN:]
    pushed, failed = 0, 0
    for it in fresh:
        # 复用 xq_push 标准格式，与 WAF 之前 / 本机通道保持一致；
        # CI 有帖子数字 ID，click 直接走帖子直链。
        payload = x.format_message(cfg, it)
        payload["click"] = it["url"]
        ok = x.publish(cfg, payload)
        if ok:
            pushed += 1
            seen.add(it["fp"])
            w.append_archive([it])
        else:
            failed += 1
            break  # 推送失败不写 seen，下一轮自动重试

    state["seen"] = list(seen)
    save_state(state)
    log(f"本轮完成：成功 {pushed} 条，失败 {failed} 条")
    return 0 if not failed else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        log(f"失败：{e}")
        raise SystemExit(2)
