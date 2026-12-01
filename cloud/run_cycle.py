# -*- coding: utf-8 -*-
"""
云端批处理入口（GitHub Actions / 任意 Linux 机器通用）
=====================================================

把「无限循环」拆成「每次跑 N 轮」，适配无常驻进程的免费 CI：

    python cloud/run_cycle.py --rounds 4

每次运行：
    1. 读上一次的累计统计（data/state.json），累加
    2. 逐轮调用 autolike.py --max-cycles 1（每轮都是全新进程 + 全新 profile
       → 全新评委编号 → 全新 3 张票）
    3. 汇总本轮票数、失败原因，写出 data/state.json 与 data/log.txt
       （面板只读这两个文件）

退出码：0 正常；2 = 本轮全部失败（便于 CI 标红提醒）
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

STATE_FILE = os.path.join(ROOT, "autolike_state.json")
LOG_FILE = os.path.join(ROOT, "autolike.log")
OUT_DIR = os.path.join(ROOT, "data")
OUT_STATE = os.path.join(OUT_DIR, "state.json")
OUT_LOG = os.path.join(OUT_DIR, "log.txt")


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def load_prev():
    try:
        with open(OUT_STATE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def read_round_state():
    """autolike.py 每投一票都会刷新 autolike_state.json，读它拿本轮结果。"""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def tail_log(n=120):
    try:
        with open(LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-n:])
    except Exception:
        return ""


def scan_error(text):
    """从日志里认出值得让面板报警的状态。"""
    if not text:
        return ""
    hits = []
    if "地理围栏拦截" in text:
        hits.append("地理围栏拦截：当前出口 IP 不在现场 300 米范围内")
    if "登录/投票视图" in text and "超时" in text:
        hits.append("页面加载超时")
    if "DevTools" in text or "未找到" in text:
        hits.append("浏览器/页面异常")
    if "未生效" in text:
        hits.append("投票未生效")
    if "本轮异常" in text:
        hits.append("脚本异常")
    return "；".join(dict.fromkeys(hits))


def main():
    ap = argparse.ArgumentParser(description="云端批量投票（每次 N 轮）")
    ap.add_argument("--rounds", type=int, default=None, help="本次运行投几轮（每轮 3 票）")
    ap.add_argument("--target-votes", type=int, default=None,
                    help="目标模式：东方智教大众票数达到该值就停止（0=不限）")
    ap.add_argument("--wait-min", type=float, default=None)
    ap.add_argument("--wait-max", type=float, default=None)
    ap.add_argument("--config", default=os.path.join(ROOT, "config.json"))
    ap.add_argument("--profile-dir", default="/tmp/vote_profile")
    ap.add_argument("--python", default=sys.executable)
    args = ap.parse_args()

    # 配置优先级：命令行 > config.json > 默认值
    cfg = {}
    try:
        with open(args.config, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        print("[%s] 读取配置 %s：%s" % (now(), args.config, json.dumps(cfg, ensure_ascii=False)))
    except Exception:
        print("[%s] 未读到 config.json，使用默认配置" % now())

    rounds = args.rounds if args.rounds is not None else int(cfg.get("rounds") or 4)
    target = (args.target_votes if args.target_votes is not None
              else int(cfg.get("target_votes") or 0))
    wait_min = args.wait_min if args.wait_min is not None else float(cfg.get("wait_min") or 15)
    wait_max = args.wait_max if args.wait_max is not None else float(cfg.get("wait_max") or 45)

    os.makedirs(OUT_DIR, exist_ok=True)
    prev = load_prev()

    script = os.path.join(ROOT, "autolike.py")
    if not os.path.isfile(script):
        print("找不到 autolike.py：%s" % script)
        return 3

    ok_rounds = fail_rounds = 0
    votes = {}
    errors = []
    reached = False
    closed = False
    target_now = 0
    t0 = time.time()

    for i in range(1, rounds + 1):
        # 预算保护：CI 单次任务有时长上限，剩余时间不够就不再开新一轮
        elapsed = time.time() - t0
        budget = float(os.environ.get("RUN_BUDGET_SEC", "600"))
        need = 90 + wait_max           # 一轮最坏耗时估计
        if elapsed + need > budget and i > 1:
            print("[%s] 时间预算用尽（已 %.0fs），本次少跑一轮" % (now(), elapsed))
            break

        cmd = [args.python, script,
               "--max-cycles", "1",
               "--wait-min", str(wait_min),
               "--wait-max", str(wait_max),
               "--profile-dir", args.profile_dir]
        if target > 0:
            cmd += ["--target-votes", str(target)]
        print("[%s] === 第 %d/%d 轮 ===" % (now(), i, rounds), flush=True)
        try:
            r = subprocess.run(cmd, cwd=ROOT, timeout=arg_timeout(wait_max),
                               capture_output=True, text=True,
                               encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            print("  轮次超时，跳过")
            fail_rounds += 1
            errors.append("轮次超时")
            continue

        if r.stdout:
            print(r.stdout, end="", flush=True)
        if r.stderr and r.stderr.strip():
            print("--- stderr（便于排查崩溃）---", flush=True)
            print(r.stderr[-4000:], flush=True)

        st = read_round_state()
        rvotes = st.get("votes") or {}
        for k, v in rvotes.items():
            votes[k] = votes.get(k, 0) + int(v)

        # 目标模式达成：脚本会在这一轮直接收工
        if st.get("target_reached"):
            reached = True
            target_now = int(st.get("target_now") or 0)
            print("  ★ 已达到目标票数 %d / %d，本次运行立即结束" % (target_now, target))
            break
        # 投票通道已关闭：这是终点而不是失败，同样要停掉定时任务
        if st.get("closed"):
            reached = True
            closed = True
            print("  ★ 投票通道已关闭，本次运行结束（并会自动停用定时任务）")
            break
        if st.get("target_now"):
            target_now = int(st["target_now"])

        last_line = ""
        for line in tail_log(400).splitlines()[::-1]:
            if "轮成功" in line or "轮失败" in line:
                last_line = line
                break
        # 判定标准：以「本轮真的投出去了几票」为准，不强依赖退出码。
        # 收尾阶段清理浏览器可能让进程以非 0 退出（甚至被信号终止），
        # 只要票已经写进云端就算成功。
        got = sum(int(v) for v in rvotes.values())
        if (st.get("ok_rounds") or 0) > 0 or got > 0:
            ok_rounds += 1
            print("  OK：%s" % last_line)
            if r.returncode != 0:
                print("  （进程退出码 %d，但本轮已投出 %d 票，按成功计）"
                      % (r.returncode, got))
        else:
            fail_rounds += 1
            err = scan_error(tail_log(200)) or (last_line or "未知失败")
            if r.returncode != 0:
                err += "（退出码 %d）" % r.returncode
            errors.append(err)
            print("  FAIL：%s" % err)

    # ---------------- 汇总写入面板数据 ----------------
    per_work = dict(prev.get("per_work") or {})
    for k, v in votes.items():
        per_work[k] = per_work.get(k, 0) + v

    out = {
        "updated": now(),
        "updated_ts": int(time.time()),
        "run_rounds": ok_rounds + fail_rounds,
        "run_ok": ok_rounds,
        "run_fail": fail_rounds,
        "run_votes": sum(votes.values()),
        "cum_rounds": int(prev.get("cum_rounds") or 0) + ok_rounds + fail_rounds,
        "cum_votes": int(prev.get("cum_votes") or 0) + sum(votes.values()),
        "per_work": per_work,
        "last_run_votes": votes,
        "target_votes": target,
        "target_reached": bool(reached) or bool(prev.get("target_reached")),
        "closed": bool(closed) or bool(prev.get("closed")),
        "target_now": target_now or int(prev.get("target_now") or 0),
        "error": "；".join(dict.fromkeys([e for e in errors if e]))[:300],
        "runner": os.environ.get("GITHUB_RUN_ID", "") and "github-actions" or "shell",
        "duration": int(time.time() - t0),
    }
    with open(OUT_STATE, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    with open(OUT_LOG, "w", encoding="utf-8", errors="replace") as f:
        f.write(tail_log(120))

    print("[%s] 汇总：成功 %d 轮 / 失败 %d 轮 / 本次 %d 票 / 累计 %d 票 / 用时 %ds%s" % (
        now(), ok_rounds, fail_rounds, out["run_votes"], out["cum_votes"], out["duration"],
        "｜投票已截止" if closed else ("｜已达目标" if reached else "")))

    if reached:
        return 4
    return 0 if ok_rounds > 0 else 2


def arg_timeout(wait_max):
    """单轮超时：启动 + 页面加载（可能重试一次）+ 3 票 + 等待，给足余量。"""
    return max(240, wait_max + 210)


if __name__ == "__main__":
    sys.exit(main())
