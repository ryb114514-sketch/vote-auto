# -*- coding: utf-8 -*-
"""
投票后台数据统计
================

直接读取投票站云端数据库，统计当前投票情况：
    · 各作品累计票数与排名
    · 各楼层 / 各部门票数分布
    · 各评委投票明细（编号、姓名、邮箱、票数、时间）
    · 按时间段的投票趋势

三个通道：
    pub3  大众评委·三层
    pub5  大众评委·五层
    pro   专业评委（需姓名+邮箱+口令登录，评委编号即 PRO-<邮箱>）

实现方式：无头 Chrome 加载页面后，复用页面自身的 WorkBuddyCloud SDK 查询，
不依赖任何外部凭据，也不会产生任何投票。

用法：
    python vote_stats.py                 # 统计 pub5（大众评委·五层）
    python vote_stats.py --mode pro      # 专业评委（含姓名+邮箱）
    python vote_stats.py --all-modes     # 所有通道一起看
    python vote_stats.py --mode pro --csv judges.csv   # 导出评委名单
    python vote_stats.py --json out.json # 导出 JSON
"""
import argparse
import csv
import json
import os
import shutil
import sys
import threading
import time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cdp_client as C

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _load_env_file():
    """极简 .env 读取，只为拿到 VOTE_URL_TMPL（代码里不留分享码）。"""
    p = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(p):
        return
    try:
        with open(p, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    except Exception:
        pass


_load_env_file()

# 须含 {mode} 占位符；来源：环境变量 VOTE_URL_TMPL 或同目录 .env 文件
PAGE_URL = os.environ.get("VOTE_URL_TMPL") or ""

MODE_LABEL = {
    "pub3": "大众评委 · 三层",
    "pub5": "大众评委 · 五层",
    "pro":  "专业评委",
}

# 在页面上下文中执行的查询脚本
JS_QUERY = r"""
(async () => {
  try {
    const cfg = window.LIKE_CLOUD;
    const cloud = WorkBuddyCloud.createWorkBuddyCloud(cfg);
    const db = cloud.database;
    if (!db) return { ok: false, err: 'db is null' };

    const out = { ok: true, ballots: [], config: null, states: [] };

    // 1) 全部投票记录（分页拉取，规避单次条数上限）
    let from = 0, guard = 0;
    while (guard++ < 200) {
      const r = await db.from('like_ballots').select('*')
                          .range(from, from + 999);
      if (r.error) return { ok: false, err: 'ballots: ' + String(r.error) };
      const rows = r.data || [];
      out.ballots.push(...rows);
      if (rows.length < 1000) break;
      from += 1000;
    }
    out.total = out.ballots.length;

    // 2) 配置表（作品权重 / 模式参数）
    try {
      const r = await db.from('like_config').select('*');
      out.config = r.error ? ('err: ' + String(r.error)) : (r.data || []);
    } catch (e) { out.config = 'err: ' + String(e); }

    // 3) 评委状态表（含专业评委的提交状态）
    try {
      const r = await db.from('like_state').select('*').limit(5000);
      out.states = r.error ? [] : (r.data || []);
    } catch (e) { out.states = []; }

    return out;
  } catch (e) {
    return { ok: false, err: String(e) };
  }
})()
"""


# 精简字段版查询：只需要统计用到的列。
# 全字段 select('*') 会把整行（含大字符串）都传回来，6000+ 条时明显更慢。
JS_QUERY_FAST = r"""
(async () => {
  try {
    const cloud = WorkBuddyCloud.createWorkBuddyCloud(window.LIKE_CLOUD);
    const db = cloud.database;
    if (!db) return { ok: false, err: 'db is null' };

    const out = { ok: true, ballots: [], states: [] };

    let from = 0, guard = 0;
    while (guard++ < 200) {
      const r = await db.from('like_ballots')
        .select('judge_key,judge_name,work_title,work_id,mode,floor,dept,created_at')
        .range(from, from + 999);
      if (r.error) return { ok: false, err: 'ballots: ' + String(r.error) };
      const rows = r.data || [];
      out.ballots.push(...rows);
      if (rows.length < 1000) break;
      from += 1000;
    }
    out.total = out.ballots.length;

    try {
      const r = await db.from('like_state').select('judge_key,mode,finalized').limit(5000);
      out.states = r.error ? [] : (r.data || []);
    } catch (e) { out.states = []; }

    return out;
  } catch (e) {
    return { ok: false, err: String(e) };
  }
})()
"""


class StatsReader:
    """常驻的无头 Chrome 读取器。

    每次刷新都重新启动并关闭 Chrome 的话，光「启动 + 收尾清理」就要 20 秒以上，
    面板看起来就像卡死了。这里保持一个后台实例常驻，重复查询只需 3 秒左右。

    用法：
        reader = StatsReader()
        data = reader.fetch()      # 首次约 8 秒，之后每次约 3 秒
        reader.close()             # 面板退出时调用
    """

    def __init__(self, mode="pro", idle_timeout=600):
        self.mode = mode
        self.idle_timeout = idle_timeout
        self.chrome = None
        self.cdp = None
        self.profile = os.path.join(
            os.environ.get("TEMP", "."), "votestats_reader_%d" % os.getpid())
        self._lock = threading.Lock()
        self._last = 0.0

    # -------------------------------------------------- 内部
    def _alive(self):
        if not self.cdp:
            return False
        try:
            return self.cdp.evaluate("1", timeout=6) == 1
        except Exception:
            return False

    def _boot(self):
        """（重新）启动浏览器并附加到投票页。"""
        self._shutdown()
        shutil.rmtree(self.profile, ignore_errors=True)
        if not PAGE_URL:
            raise RuntimeError(
                "未配置投票页地址：请在 .env 里写 VOTE_URL_TMPL=...&m={mode}，"
                "或设置同名环境变量")
        url = PAGE_URL.format(mode=self.mode)
        ch = C.Chrome(C.find_chrome(), self.profile, url,
                      window_pos=(0, 0), window_size=(1536, 960), headless=True)
        ch.launch()
        cdp = ch.attach_page(url_contains="like.html")
        try:
            C.wait_for(lambda: cdp.evaluate("!!(window.LIKE_CLOUD && window.WorkBuddyCloud)"),
                       timeout=25, interval=0.25, desc="云端 SDK 就绪")
        except TimeoutError:
            time.sleep(2)
        self.chrome, self.cdp = ch, cdp

    def _shutdown(self):
        ch, self.chrome, self.cdp = self.chrome, None, None
        if ch:
            try:
                ch.kill()
            except Exception:
                pass

    # -------------------------------------------------- 对外
    def fetch(self, timeout=60):
        """读取一次后台数据；连接失效时自动重建一次。"""
        with self._lock:
            last_err = None
            for attempt in (1, 2):
                try:
                    if not self._alive():
                        self._boot()
                    data = self.cdp.evaluate(JS_QUERY_FAST, await_promise=True,
                                             timeout=timeout)
                    if not data or not data.get("ok"):
                        raise RuntimeError((data or {}).get("err") or "查询失败")
                    self._last = time.time()
                    return data
                except Exception as e:
                    last_err = e
                    self._shutdown()          # 下一轮重建
                    if attempt == 2:
                        break
                    time.sleep(0.5)
            raise RuntimeError("%s" % last_err)

    def maybe_idle_close(self):
        """长时间没人用就关掉浏览器，避免常驻占内存。"""
        if self.chrome and self._last and time.time() - self._last > self.idle_timeout:
            with self._lock:
                if self.chrome and time.time() - self._last > self.idle_timeout:
                    self._shutdown()

    def close(self):
        with self._lock:
            self._shutdown()


def fetch_ballots(mode="pub5", timeout=120):
    """无头打开页面，用其 SDK 拉取全部投票记录（一次性，命令行用）。"""
    # 每次用独立目录，避免上一次的残留锁住新实例
    profile = os.path.join(os.environ.get("TEMP", "."),
                           "votestats_profile_%d" % os.getpid())
    shutil.rmtree(profile, ignore_errors=True)
    if not PAGE_URL:
        return {"ok": False, "err": "未配置投票页地址（.env 里的 VOTE_URL_TMPL）",
                "ballots": []}
    url = PAGE_URL.format(mode=mode)

    chrome = C.Chrome(C.find_chrome(), profile, url,
                      window_pos=(0, 0), window_size=(1536, 960), headless=True)
    try:
        chrome.launch()
        cdp = chrome.attach_page(url_contains="like.html")

        # 等待页面真正就绪（云端 SDK 可用），比固定 sleep 更快也更稳
        def ready():
            return cdp.evaluate(
                "!!(window.LIKE_CLOUD && window.WorkBuddyCloud)")
        try:
            C.wait_for(ready, timeout=25, interval=0.4, desc="云端 SDK 就绪")
        except TimeoutError:
            time.sleep(2)      # 兜底再等一会

        res = cdp.evaluate(JS_QUERY, await_promise=True, timeout=timeout)
        return res
    finally:
        try:
            chrome.kill()
        except Exception:
            pass
        # 稍等 Chrome 退出后再删目录，避免文件被占用
        for _ in range(10):
            if not os.path.exists(profile):
                break
            shutil.rmtree(profile, ignore_errors=True)
            time.sleep(0.4)


def judge_email(judge_key):
    """从评委编号中解析邮箱。

    专业评委的编号格式为 `PRO-<邮箱>`，例如 `PRO-ouyangqing@xdf.cn`；
    大众评委的编号是随机码（如 D5F-87QE），不含邮箱。
    """
    if not judge_key:
        return ""
    k = str(judge_key)
    if k.upper().startswith("PRO-") and "@" in k:
        return k[4:]
    return ""


def analyze(data, mode=None):
    """把原始记录整理成可读统计。

    mode 取值：
        None    全部通道
        "pub"   大众评委合计（pub3 + pub5）
        "pub3" / "pub5" / "pro"  单个通道
    """
    ballots = data.get("ballots") or []
    if mode == "pub":
        ballots = [b for b in ballots if str(b.get("mode", "")).startswith("pub")]
    elif mode:
        ballots = [b for b in ballots if b.get("mode") == mode]

    by_work = Counter(b.get("work_title") or b.get("work_id") for b in ballots)
    by_floor = Counter(b.get("floor") for b in ballots)
    by_dept = Counter(b.get("dept") for b in ballots)
    by_mode = Counter(b.get("mode") for b in ballots)

    per_judge = defaultdict(list)
    for b in ballots:
        per_judge[b.get("judge_key")].append(b)

    # 评委档案：key -> {姓名, 邮箱, 票数, 楼层, 作品, 时间}
    judges = {}
    for jk, rows in per_judge.items():
        first = rows[0]
        name = (first.get("judge_name") or "").strip()
        key = str(jk or "")
        email = judge_email(key)
        # 大众评委：judge_name 就是编号本身（匿名）
        if name == key:
            name = ""
        works = [(r.get("work_title") or r.get("work_id") or "") for r in rows]
        judges[key] = {
            "judge_key": key,
            "name": name,
            "email": email,
            "mode": first.get("mode"),
            "votes": len(rows),
            "floor": first.get("floor"),
            "dept": (first.get("dept") or ""),
            "works": works,
            "voted_dongfang": any("东方智教" in w for w in works),
            "last_at": max((r.get("created_at") or "") for r in rows),
            "first_at": min((r.get("created_at") or "") for r in rows),
        }

    # 投票时间趋势（按小时）
    by_hour = Counter()
    for b in ballots:
        ts = b.get("created_at") or ""
        if len(ts) >= 13:
            by_hour[ts[:13]] += 1

    # 专业评委提交状态
    finalized = {}
    for s in (data.get("states") or []):
        if s.get("mode") == "pro" or (mode and s.get("mode") == mode):
            finalized[str(s.get("judge_key"))] = s.get("finalized")

    return {
        "total": len(ballots),
        "by_work": by_work.most_common(),
        "by_floor": by_floor.most_common(),
        "by_dept": by_dept.most_common(),
        "by_mode": by_mode.most_common(),
        "judges": judges,
        "per_judge": per_judge,
        "by_hour": sorted(by_hour.items()),
        "finalized": finalized,
    }


def print_report(st, mode=None):
    line = "=" * 72
    print(line)
    title = "投票后台数据统计"
    if mode:
        title += "（%s / %s）" % (mode, MODE_LABEL.get(mode, mode))
    else:
        title += "（全部通道）"
    print(title)
    print(line)
    print("总票数：%d    参评人数：%d" % (st["total"], len(st["judges"])))

    if st["by_mode"]:
        print("\n--- 各通道票数 ---")
        for m, n in st["by_mode"]:
            print("  %-10s %5d 票   %s" % (m, n, MODE_LABEL.get(m, "")))

    if st["by_floor"]:
        print("\n--- 各楼层票数 ---")
        for f, n in st["by_floor"]:
            print("  %-10s %5d 票" % (f, n))

    if st["by_dept"]:
        print("\n--- 各部门票数 ---")
        for d, n in st["by_dept"]:
            print("  %-24s %5d 票" % (d or "(未知)", n))

    print("\n--- 作品排名 ---")
    if not st["by_work"]:
        print("  （无数据）")
    for i, (w, n) in enumerate(st["by_work"], 1):
        bar = "█" * min(40, n)
        print("  %2d. %-30s %5d 票  %s" % (i, w or "(未知)", n, bar))

    if st["by_hour"]:
        print("\n--- 投票时间趋势（按小时）---")
        for h, n in st["by_hour"]:
            print("  %s  %4d 票  %s" % (h, n, "▇" * min(40, n)))

    # 评委明细（有姓名/邮箱的排前面）
    items = sorted(st["judges"].items(),
                   key=lambda kv: (not kv[1]["email"], not kv[1]["name"],
                                   kv[1]["last_at"]),
                   reverse=False)
    named = [(k, v) for k, v in items if v["name"] or v["email"]]

    if named:
        print("\n--- 专业评委明细（姓名 + 邮箱 + 投票作品）---")
        print("  %-12s %-30s %3s %-6s %-5s %s" % (
            "姓名", "邮箱", "票数", "楼层", "东智", "投票作品"))
        for k, v in sorted(named, key=lambda kv: kv[1]["last_at"], reverse=True):
            fin = st["finalized"].get(k)
            mark = "✓" if v.get("voted_dongfang") else "-"
            print("  %-12s %-30s %3d %-6s %-5s %s%s" % (
                v["name"] or "(匿名)", v["email"] or "(无)", v["votes"],
                v["floor"] or "-", mark,
                "、".join(v["works"][:6]),
                "…" if len(v["works"]) > 6 else ""))

    anon = [(k, v) for k, v in items if not (v["name"] or v["email"])]
    if anon:
        print("\n--- 匿名评委明细（大众评委，最近 20 位）---")
        print("  %-16s %4s %-8s %s" % ("评委编号", "票数", "楼层", "最后投票"))
        for k, v in sorted(anon, key=lambda kv: kv[1]["last_at"], reverse=True)[:20]:
            print("  %-16s %4d %-8s %s" % (k, v["votes"], v["floor"] or "-",
                                            (v["last_at"] or "")[:16]))
    print(line)


def export_judges_csv(st, path):
    """导出评委名单（含姓名/邮箱）到 CSV。"""
    rows = sorted(st["judges"].values(),
                  key=lambda v: (not v["email"], not v["name"], v["last_at"]),
                  reverse=False)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        wtr = csv.writer(f)
        wtr.writerow(["评委编号", "姓名", "邮箱", "通道", "票数", "楼层",
                      "部门", "是否投东方智教", "首次投票", "最后投票", "投票作品"])
        for v in rows:
            wtr.writerow([
                v["judge_key"], v["name"], v["email"], v["mode"] or "",
                v["votes"], v["floor"] or "", v["dept"] or "",
                "是" if v.get("voted_dongfang") else "否",
                (v["first_at"] or "")[:19], (v["last_at"] or "")[:19],
                "、".join(v["works"]),
            ])
    return len(rows)


def main():
    ap = argparse.ArgumentParser(description="投票后台数据统计")
    ap.add_argument("--mode", default="pub5",
                    help="通道：pub3 / pub5 / pro（默认 pub5）")
    ap.add_argument("--all-modes", action="store_true", help="统计所有通道")
    ap.add_argument("--json", default=None, help="导出 JSON 文件")
    ap.add_argument("--csv", default=None, help="导出评委名单 CSV（含姓名邮箱）")
    args = ap.parse_args()

    mode = None if args.all_modes else args.mode
    print("正在读取后台数据（通道 %s）…" % (mode or "全部"), flush=True)
    data = fetch_ballots(mode=args.mode)
    if not data or not data.get("ok"):
        print("读取失败：%s" % (data or {}).get("err"))
        return 1

    st = analyze(data, mode)
    print_report(st, mode)

    if args.json:
        out = {
            "total": st["total"],
            "judges": len(st["judges"]),
            "by_work": dict(st["by_work"]),
            "by_floor": dict(st["by_floor"]),
            "by_dept": dict(st["by_dept"]),
            "by_mode": dict(st["by_mode"]),
            "by_hour": dict(st["by_hour"]),
            "judge_list": st["judges"],
        }
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
        print("\n已导出：%s" % args.json)

    if args.csv:
        n = export_judges_csv(st, args.csv)
        print("已导出评委名单：%s（%d 位）" % (args.csv, n))
    return 0


if __name__ == "__main__":
    sys.exit(main())
