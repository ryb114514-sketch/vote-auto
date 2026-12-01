# -*- coding: utf-8 -*-
"""
点赞投票自动化脚本（大众评委 · 五层通道 m=pub5）
=================================================

每轮循环（每轮 = 一个全新无痕窗口 = 一个全新评委编号 = 3 张票）：
    1. 以【无痕模式】启动独立 profile 的 Chrome（全屏，不干扰桌面操作）
    2. 打开投票页，等启动页 → 登录页
    3. 点「进入投票」进入作品列表
    4. 本轮投 3 票：
         · 东方智教（固定）
         · 另 2 个作品按【加权随机】选出，其中「苍龙辅师」权重更大
       每次投票：滚动把目标作品的「⚡ 投出能量票」按钮对齐到屏幕坐标，
       在该屏幕坐标派发真实点击（CDP 派发：不移动系统光标、不抢焦点），
       再在弹出的确认框点「确认」，投票才真正写库
    5. 校验投票是否生效（已投数 / 剩余票 / 提示文案）
    6. 等待 15–45 秒（均匀随机）→ 关闭该无痕窗口 → 重新打开，重复

坐标说明：
    屏幕 3072×1920 物理像素，200% 缩放 ⇒ 物理 = 视口CSS × 2。
    参考截图里「投出能量票」按钮实际位于物理 x 1074–1968、y 984–1062，
    中心 x≈1521 与需求给的 1520 吻合；y 需求值 1430 偏大约 408 像素
    （因该按钮是卡片内第 2 个子元素，且列表可滚动）。
    故脚本不写死坐标：滚动把按钮对齐到目标屏幕点后再点击。

停止方式（任选）：
    * 控制台 Ctrl+C
    * 创建停止标志文件 autolike.stop（脚本同目录）
    * 运行 stop.bat

用法：
    python autolike.py                  # 无限循环
    python autolike.py --max-cycles 3   # 只跑 3 轮（自检）
    python autolike.py --dry-run        # 只验证定位与对齐，不真投
    python autolike.py --debug-shot     # 每轮保存截图
    python autolike.py --once-vote      # 每轮只投 1 票（东方智教），不投满 3 票
"""
import argparse
import io
import json
import os
import random
import re
import shutil
import signal
import sys
import tempfile
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cdp_client as C

# ============================================================ 配置
# 投票页地址：不写死在代码里（仓库可能是公开的）。
# 优先级：环境变量 VOTE_URL > 同目录 .env 文件里的 VOTE_URL。
#   VOTE_URL=https://xxx/like.html?sharecode=XXXX&m=pub5
def _load_env_file():
    """极简 .env 读取（KEY=VALUE 一行一个），只补充尚未设置的变量。"""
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


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_load_env_file()
URL = os.environ.get("VOTE_URL") or ""

CLICK_X = 1520        # 目标点击位置（屏幕物理坐标）
CLICK_Y = 1430
WAIT_MIN = 15.0       # 点击后等待秒数（均匀分布）
WAIT_MAX = 45.0

# 每轮投票计划：固定作品 + 加权随机作品
FIXED_WORKS = ["东方智教"]
RANDOM_WORKS = 2                     # 每轮随机补充的作品数
# 作品权重（越大越容易被抽中）；未列出的作品权重为 1
WORK_WEIGHTS = {
    "苍龙辅师": 6,                   # 随机比重大一些
    "东方智教": 1,
}

# 排名压制：大众票数排在「东方智教」之前的作品，权重乘以该系数。
# 目的：被我们随机投到的、本来就压在前面的队伍不要再拿票，把票分散给后面的。
AHEAD_WEIGHT_FACTOR = 0.1            # 0.1 = 降到原来的十分之一
RANK_BASE_TITLE = "东方智教"          # 排名基准作品
VOTE_TIMEOUT = 25                   # 单票从点击到确认写库的超时（秒）

PROFILE_DIR = os.path.join(tempfile.gettempdir(), "autolike_profile")
LOG_FILE = os.path.join(BASE_DIR, "autolike.log")
STOP_FILE = os.path.join(BASE_DIR, "autolike.stop")
STATE_FILE = os.path.join(BASE_DIR, "autolike_state.json")

WINDOW_POS = (0, 0)
WINDOW_SIZE = (1536, 960)   # 逻辑尺寸；200% 缩放下实际 3072×1920 物理像素

LOAD_TIMEOUT = 60
ALIGN_MAX_TRY = 8
LAUNCH_RETRY = 3

# 页面出现「VOTING CLOSED / 投票已截止」时用它作为本轮说明，主循环据此收工
CLOSED_NOTE = "投票已截止"

# ============================================================ 日志
_stop_flag = False


class Logger:
    def __init__(self, path):
        self.path = path
        try:
            self.fh = open(path, "a", encoding="utf-8")
        except Exception:
            self.fh = None
        # stdout 在中文 Windows 下默认是 GBK，GUI 侧按 UTF-8 解码会乱码。
        # 这里显式把 stdout 重新绑定为 UTF-8（errors=replace 兜底）。
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            try:
                sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8",
                                              errors="replace", line_buffering=True)
            except Exception:
                pass

    def __call__(self, msg, level="INFO"):
        line = "%s [%-5s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
        try:
            print(line, flush=True)
        except Exception:
            pass
        if self.fh:
            try:
                self.fh.write(line + "\n")
                self.fh.flush()
            except Exception:
                pass

    def close(self):
        if self.fh:
            try:
                self.fh.close()
            except Exception:
                pass


log = Logger(LOG_FILE)


# ============================================================ 状态文件（供 GUI 面板读取）
_votes = {}          # 作品 -> 累计票数
_stats = {"round": 0, "ok_rounds": 0, "fail_rounds": 0, "total_votes": 0}


def write_state():
    """把当前统计写入 autolike_state.json，供可视化面板跨进程读取。"""
    data = dict(_stats)
    data["votes"] = dict(_votes)
    data["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception:
        pass


# ============================================================ 基础工具
def stopped():
    if _stop_flag:
        return True
    return bool(STOP_FILE and os.path.exists(STOP_FILE))


def sleep_until(deadline, step=0.4):
    while time.time() < deadline:
        if stopped():
            return False
        time.sleep(min(step, max(0.05, deadline - time.time())))
    return True


def on_signal(signum, frame):
    global _stop_flag
    _stop_flag = True
    log("收到信号 %s，正在停止…" % signum, "WARN")


# ============================================================ 页面脚本
JS_STATE = r"""
(function() {
  const t = s => { const e = document.querySelector(s); return e ? e.textContent.trim() : null; };
  const on = document.querySelector('.view.on');
  const modal = document.querySelector('#modal');
  return {
    view: on ? on.id : null,
    left: t('#left-n'), used: t('#used-n'), total: t('#total-n'),
    ballot: t('#bl-count'), listCount: t('#list-count'), judge: t('#pub-id'),
    sync: (document.querySelector('#sync span') || {}).textContent,
    busy: !!document.querySelector('#sync.busy'),
    toast: t('#toast'), toastOn: !!(document.querySelector('#toast.on')),
    modalOn: !!(modal && modal.classList.contains('on')),
    modalTitle: t('#mk-title'),
    voted: document.querySelectorAll('.wk.voted').length,
    works: [...document.querySelectorAll('.wk')].map(c => ({
      title: (c.querySelector('.wk-title') || {}).textContent || '',
      dept: (c.querySelector('.wk-dept') || {}).textContent || '',
      votable: !!c.querySelector('.wk-btn[data-vote]:not([disabled])'),
      locked: c.classList.contains('voted')
    }))
  };
})()
"""

# 按标题找作品卡片，返回按钮视口坐标（自动滚动到可视区）
JS_FIND_WORK = r"""
(function(title) {
  const cards = [...document.querySelectorAll('.wk')];
  const card = cards.find(c => {
    const t = c.querySelector('.wk-title');
    return t && t.textContent.trim() === title;
  });
  if (!card) return { ok: false, reason: 'not-found' };
  const btn = card.querySelector('.wk-btn[data-vote]');
  if (!btn) return { ok: false, reason: 'no-button', locked: card.classList.contains('voted') };
  if (btn.disabled) return { ok: false, reason: 'disabled' };

  function scroller(el) {
    let n = el.parentElement;
    while (n) {
      const s = getComputedStyle(n);
      if (/(auto|scroll|overlay)/.test(s.overflowY) && n.scrollHeight > n.clientHeight + 2) return n;
      n = n.parentElement;
    }
    return null;
  }
  const sc = scroller(btn);
  const r = btn.getBoundingClientRect();
  return { ok: true, x: r.x, y: r.y, w: r.width, h: r.height,
           visible: r.top >= 0 && r.bottom <= innerHeight,
           hasScroller: !!sc };
})
"""

# 把指定作品的按钮滚动到视口目标 y（找不到合适位置则返回实际位置）
JS_ALIGN_WORK = r"""
(function(title, targetY) {
  const cards = [...document.querySelectorAll('.wk')];
  const card = cards.find(c => {
    const t = c.querySelector('.wk-title');
    return t && t.textContent.trim() === title;
  });
  if (!card) return { ok: false, reason: 'not-found' };
  const btn = card.querySelector('.wk-btn[data-vote]');
  if (!btn) return { ok: false, reason: 'no-button' };

  function scroller(el) {
    let n = el.parentElement;
    while (n) {
      const s = getComputedStyle(n);
      if (/(auto|scroll|overlay)/.test(s.overflowY) && n.scrollHeight > n.clientHeight + 2) return n;
      n = n.parentElement;
    }
    return null;
  }
  const sc = scroller(btn);
  if (!sc) {
    const r0 = btn.getBoundingClientRect();
    return { ok: true, x: r0.x, y: r0.y, w: r0.width, h: r0.height, aligned: false };
  }

  // 该作品按钮在滚动范围内的可达 y 区间（绝对量，不受当前滚动位置影响）
  const max = sc.scrollHeight - sc.clientHeight;
  const r = btn.getBoundingClientRect();
  const cy = r.top + r.height / 2;
  // 按钮中心在「滚动内容坐标系」中的位置 = 当前视口位置 + 当前 scrollTop
  const contentY = cy + sc.scrollTop;
  const yMin = contentY - max;     // 滚到底时按钮中心的视口 y
  const yMax = contentY;           // 滚到顶时按钮中心的视口 y

  // 目标锚点若可达就用它；否则取可达区间内离锚点最近的位置
  let want = targetY;
  let exact = true;
  if (targetY < yMin) { want = yMin; exact = false; }
  else if (targetY > yMax) { want = yMax; exact = false; }

  // 绝对赋值 scrollTop（增量写法会随滚动累积漂移）
  sc.scrollTop = Math.max(0, Math.min(max, contentY - want));
  const r2 = btn.getBoundingClientRect();
  return { ok: true, x: r2.x, y: r2.y, w: r2.width, h: r2.height,
           aligned: exact && Math.abs((r2.top + r2.height / 2) - targetY) < 3,
           exact: exact, yMin: Math.round(yMin), yMax: Math.round(yMax),
           maxScroll: max };
})
"""

# 检查视口某点命中什么
JS_HIT = r"""
(function(x, y) {
  const el = document.elementFromPoint(x, y);
  if (!el) return { hit: false };
  const btn = el.closest ? el.closest('.wk-btn') : null;
  const r = el.getBoundingClientRect();
  const br = btn ? btn.getBoundingClientRect() : null;
  return {
    hit: true, tag: el.tagName, id: el.id,
    cls: (el.className || '').toString().slice(0, 50),
    text: (el.textContent || '').trim().slice(0, 30),
    onButton: !!btn,
    btnRect: br ? { x: Math.round(br.x), y: Math.round(br.y), w: Math.round(br.width), h: Math.round(br.height) } : null,
    title: btn && btn.closest('.wk') ? (btn.closest('.wk').querySelector('.wk-title') || {}).textContent : null
  };
})
"""

# 取某作品按钮中心（视口坐标）
JS_BTN_CENTER = r"""
(function(title) {
  const cards = [...document.querySelectorAll('.wk')];
  const card = cards.find(c => {
    const t = c.querySelector('.wk-title');
    return t && t.textContent.trim() === title;
  });
  if (!card) return null;
  const b = card.querySelector('.wk-btn[data-vote]');
  if (!b) return null;
  const r = b.getBoundingClientRect();
  return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
})
"""

# 无头 / 容器模式用：把按钮滚到视口内，返回其中心与视口尺寸。
# 必须 scrollIntoView 后再取 rect —— 卡片在可滚动列表里，直接取可能落在视口外，
# 在无头环境（没有桌面、坐标不能为负）会点空。
JS_BTN_CENTER_SAFE = r"""
(function(title) {
  const cards = [...document.querySelectorAll('.wk')];
  const card = cards.find(c => {
    const t = c.querySelector('.wk-title');
    return t && t.textContent.trim() === title;
  });
  if (!card) return { ok: false, reason: 'card-not-found' };
  const b = card.querySelector('.wk-btn[data-vote]');
  if (!b) return { ok: false, reason: 'btn-not-found' };
  try { b.scrollIntoView({ block: 'center', inline: 'center' }); } catch (e) {}
  const r = b.getBoundingClientRect();
  if (r.width <= 0 || r.height <= 0) return { ok: false, reason: 'not-visible' };
  const cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  const vw = window.innerWidth, vh = window.innerHeight;
  return { ok: true, x: cx, y: cy, vw: vw, vh: vh,
           inView: cx >= 0 && cy >= 0 && cx <= vw && cy <= vh };
})
"""


def js_call(cdp, body, *args):
    expr = "(function(){return (%s).apply(null, %s);})()" % (body, json.dumps(list(args)))
    return cdp.evaluate(expr)

class Session:
    """持有 CDP 连接的对象；连接异常时自动重连。"""

    def __init__(self, chrome, cdp):
        self.chrome = chrome
        self.cdp = cdp

    def reconnect(self):
        """重新附加到页面 target。"""
        self.cdp = self.chrome.reattach(url_contains="like.html")
        return self.cdp

    def call(self, fn, *args, **kw):
        """执行一次 CDP 调用；连接类异常时自动重连并重试一次。"""
        try:
            return fn(self.cdp, *args, **kw)
        except (C.WSError, ConnectionError, OSError) as e:
            log("CDP 连接异常（%s），尝试重连…" % e, "WARN")
            try:
                self.reconnect()
            except Exception as e2:
                raise RuntimeError("重连失败：%s" % e2)
            return fn(self.cdp, *args, **kw)


def sess_js(session, body, *args):
    return session.call(js_call, body, *args)


# ------------------------------------------------------------ 大众票榜（排名压制用）
# 直接在当前页面里查云端 like_ballots，不额外启动浏览器。
# 只取 work_title / mode 两列，6000+ 条也只有小几十 KB，通常 2~4 秒。
JS_RANKING = r"""
async function(){
  try {
    const cloud = WorkBuddyCloud.createWorkBuddyCloud(window.LIKE_CLOUD);
    const db = cloud.database;
    if (!db) return { ok: false, err: 'db is null' };
    const cnt = {};
    let from = 0, guard = 0;
    while (guard++ < 80) {
      const r = await db.from('like_ballots')
        .select('work_title,mode')
        .range(from, from + 999);
      if (r.error) return { ok: false, err: String(r.error) };
      const rows = r.data || [];
      for (let i = 0; i < rows.length; i++) {
        const b = rows[i];
        const m = String(b.mode || '');
        if (m !== 'pub3' && m !== 'pub5') continue;   // 只看大众评委
        const t = b.work_title || '';
        if (t) cnt[t] = (cnt[t] || 0) + 1;
      }
      if (rows.length < 1000) break;
      from += 1000;
    }
    return { ok: true, counts: cnt };
  } catch (e) { return { ok: false, err: String(e) }; }
}
"""


def _norm_title(t):
    """标题归一化：去空白、转小写，避免页面标题与库里标题的空格差异导致匹配不上。"""
    return re.sub(r"\s+", "", (t or "")).lower()


def fetch_ranking(session, timeout=45):
    """读取大众票榜，返回 ({归一化标题: 票数}, 错误说明)。"""
    expr = "(async function(){ return await (%s).apply(null, []); })()" % JS_RANKING
    try:
        res = session.call(lambda cdp: cdp.evaluate(expr, await_promise=True,
                                                    timeout=timeout))
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)
    if not res or not res.get("ok"):
        return None, (res or {}).get("err") or "查询失败"
    counts = res.get("counts") or {}
    return {_norm_title(k): v for k, v in counts.items()}, ""


def cdp_evaluate_state(cdp):
    return cdp.evaluate(JS_STATE)


def sess_state(session):
    return session.call(cdp_evaluate_state)


def wait_view(session, names, timeout=LOAD_TIMEOUT):
    names = list(names)

    def probe():
        s = sess_state(session)
        return s if s and s.get("view") in names else None

    try:
        return C.wait_for(probe, timeout=timeout, interval=0.4, desc="视图 %s" % names)
    except TimeoutError:
        return None


def mask_url(s):
    """把网址里的敏感参数值打码 —— 日志会被回写到公开仓库，不能带分享码。"""
    if not s:
        return ""
    return re.sub(r"((?:sharecode|token|key|code|sign)=)[^&\"'\s]+", r"\1***", str(s),
                  flags=re.I)


def page_diag(cdp):
    """页面加载失败时的现场快照：URL、readyState、已渲染的视图、可见文字。"""
    js = r"""(() => {
      try {
        const views = [...document.querySelectorAll('[id^="v-"]')].map(e => e.id);
        const body = document.body ? document.body.innerText : '';
        return JSON.stringify({
          url: location.href.slice(0, 110),
          rs: document.readyState,
          views: views.join(','),
          txt: body.replace(/\s+/g, ' ').slice(0, 140)
        });
      } catch (e) { return 'diag-fail:' + e; }
    })()"""
    try:
        return mask_url(cdp.evaluate(js) or "")
    except Exception as e:
        return "diag-error:%s" % mask_url(str(e))


def wait_idle(session, timeout=20):
    """等待页面写库忙状态结束。

    like.js 的 onVote 开头是 `if (S.finalized || S.busy) return;`，
    页面处于 busy（写云端）期间的点击会被【静默丢弃】：不弹确认框、无任何
    提示，表现为「点了但没反应」。因此每次点击前必须确认页面已空闲。
    """
    def idle():
        s = sess_state(session)
        if not s:
            return None
        return s if not s.get("busy") else None

    try:
        return C.wait_for(idle, timeout=timeout, interval=0.25, desc="页面空闲")
    except TimeoutError:
        return None


def click_element(session, selector):
    """用 CDP 在元素中心派发真实点击（不移动系统光标）。"""
    def _do(cdp):
        box = cdp.evaluate(
            "(function(){const e=document.querySelector(%s);if(!e)return null;"
            "const r=e.getBoundingClientRect();"
            "if(r.width<=0||r.height<=0)return null;"
            "return {x:r.x+r.width/2,y:r.y+r.height/2};})()" % json.dumps(selector)
        )
        if not box:
            return False
        cdp.click_viewport(box["x"], box["y"])
        return True

    return session.call(_do)


def click_element_stable(session, selector, timeout=6, settle=2):
    """点击元素，但先等其位置稳定（弹窗有入场动画，立即取坐标会点空）。

    判据：连续两次读取的矩形差异 < 1px 且已显示（宽高 > 0）。
    返回是否成功点击。
    """
    js = ("(function(){const e=document.querySelector(%s);if(!e)return null;"
          "const r=e.getBoundingClientRect();"
          "if(r.width<=0||r.height<=0)return null;"
          "return {x:r.x+r.width/2,y:r.y+r.height/2,"
          "w:r.width,h:r.height};})()" % json.dumps(selector))

    deadline = time.time() + timeout
    prev = None
    while time.time() < deadline:
        cur = session.call(lambda c: c.evaluate(js))
        if cur:
            if prev and abs(cur["x"] - prev["x"]) < 1 and abs(cur["y"] - prev["y"]) < 1:
                session.call(lambda c: c.click_viewport(cur["x"], cur["y"]))
                return True
            prev = cur
        time.sleep(0.15)
    # 超时兜底：用最后一次读到的坐标点一次
    if prev:
        session.call(lambda c: c.click_viewport(prev["x"], prev["y"]))
        return True
    return False


def pick_random_works(works, fixed, count, rng, rank=None):
    """按权重随机选出 count 个作品（排除固定项与已锁定的作品）。

    works: [{title, votable, locked}]，来自页面
    rank : (归一化票榜 dict, 东方智教票数)；排名在基准之前的作品权重乘以
           AHEAD_WEIGHT_FACTOR，让它们的权重明显下降。
    """
    counts, base_n = (rank if rank else (None, 0))

    def weight_of(w):
        wt = float(WORK_WEIGHTS.get(w["title"], 1))
        if counts is not None:
            n = counts.get(_norm_title(w["title"]), 0)
            if n > base_n:                     # 排在基准作品前面 → 压制
                wt *= AHEAD_WEIGHT_FACTOR
        return wt

    pool = [w for w in works
            if w["votable"] and w["title"] not in fixed and not w.get("locked")]
    if len(pool) <= count:
        chosen = pool
    else:
        chosen = []
        remaining = list(pool)
        for _ in range(count):
            weights = [weight_of(w) for w in remaining]
            total = float(sum(weights))
            r = rng.random() * total
            acc = 0.0
            idx = len(remaining) - 1
            for i, w in enumerate(remaining):
                acc += weights[i]
                if r <= acc:
                    idx = i
                    break
            chosen.append(remaining.pop(idx))
    return [w["title"] for w in chosen]


# ============================================================ 单票
def cast_vote(session, title, ox, oy, scale, target_vx, target_vy, dry_run):
    """给指定作品投一票。返回 (成功, 说明)。

    流程：定位按钮 → 对齐到屏幕坐标 → 点击 → 等确认弹窗 → 点确认 → 等写库生效。
    """
    info = sess_js(session, JS_FIND_WORK, title)
    if not info or not info.get("ok"):
        return False, "未找到可投票作品《%s》(%s)" % (
            title, (info or {}).get("reason", "unknown"))

    # --- 对齐：滚动把按钮放到目标屏幕点对应位置 ---
    # target_vy < 0 表示「简单点击模式」（无头 / 容器内）：没有桌面锚点概念，
    # 直接把按钮滚到视口内并点它的实际中心。
    hit = None
    align_info = None
    if target_vy >= 0:
        for _ in range(ALIGN_MAX_TRY):
            res = sess_js(session, JS_ALIGN_WORK, title, target_vy)
            if not res or not res.get("ok"):
                break
            align_info = res
            time.sleep(0.3)
            hit = sess_js(session, JS_HIT, target_vx, target_vy)
            if hit.get("hit") and hit.get("onButton") and (hit.get("title") or "").strip() == title:
                break

    if target_vy >= 0 and hit and hit.get("onButton") and (hit.get("title") or "").strip() == title:
        click_x, click_y = target_vx, target_vy
        exact = True
    else:
        # 锚点不可达（列表首尾作品滚不到该位置）或简单点击模式 → 点按钮实际中心
        click_x, click_y = None, None
        for _try in range(3):
            ctr = sess_js(session, JS_BTN_CENTER_SAFE, title)
            if not ctr:
                break
            if ctr.get("ok") and ctr.get("inView"):
                click_x, click_y = ctr["x"], ctr["y"]
                break
            # 尚未进入视口：等一下再滚一次（列表可能有过渡动画）
            time.sleep(0.35)
        if click_x is None:
            fallback = sess_js(session, JS_BTN_CENTER, title)
            if not fallback:
                return False, "《%s》按钮不可点击" % title
            click_x, click_y = fallback["x"], fallback["y"]
        exact = False
        if target_vy >= 0:
            log("《%s》无法对齐到屏幕(%d,%d)（可达区间 y∈[%s,%s]），改点按钮实际位置 视口(%.0f,%.0f)" % (
                title, CLICK_X, CLICK_Y,
                (align_info or {}).get("yMin"), (align_info or {}).get("yMax"),
                click_x, click_y), "WARN")

    phys_x = int(ox + click_x * scale)
    phys_y = int(oy + click_y * scale)
    log("  投《%s》→ 视口(%.0f,%.0f) = 屏幕(%d,%d)%s" % (
        title, click_x, click_y, phys_x, phys_y, "" if exact else "（非锚点）"))

    if dry_run:
        return True, "dry-run：已定位《%s》，未实际投票" % title

    before = sess_state(session) or {}
    used_before = before.get("used")
    voted_before = before.get("voted") or 0

    # 清理可能残留的确认弹窗（上一票失败时可能未关闭），避免干扰本次点击
    if before.get("modalOn"):
        log("  清理残留的确认弹窗")
        session.call(lambda c: c.evaluate(
            "(()=>{const m=document.querySelector('#modal');"
            "if(m)m.classList.remove('on');return true;})()"))
        time.sleep(0.4)

    # --- 关键：等页面空闲后再点 ---
    # 页面 busy（写云端）时 onVote 会静默 return，点击被丢弃且无任何提示。
    if wait_idle(session, timeout=20) is None:
        log("  页面持续忙碌，放弃本次点击", "WARN")
        return False, "页面忙碌（写库未结束），点击被页面忽略"

    # --- 点击投票按钮 ---
    session.call(lambda c: c.click_viewport(click_x, click_y))

    # --- 等确认弹窗出现并点「确认」 ---
    def modal_shown():
        s = sess_state(session)
        return s if s and s.get("modalOn") else None

    try:
        s = C.wait_for(modal_shown, timeout=8, interval=0.25, desc="确认弹窗")
    except TimeoutError:
        s = None
    if s:
        log("  弹出确认框「%s」，点击确认" % (s.get("modalTitle") or ""))
        # 弹窗有入场动画，必须等位置稳定后再点，否则会点空
        if not click_element_stable(session, "#mk-ok"):
            log("  确认按钮未能点击", "WARN")

    # --- 等投票结果落地 ---
    def changed():
        s = sess_state(session)
        if not s:
            return None
        if s.get("busy"):
            return None            # 还在写库，等它真正结束再判定
        if s.get("used") and s.get("used") != used_before:
            return s
        if (s.get("voted") or 0) > voted_before:
            return s
        return None

    try:
        s = C.wait_for(changed, timeout=VOTE_TIMEOUT, interval=0.5, desc="投票生效")
    except TimeoutError:
        s = sess_state(session) or {}
        toast = s.get("toast") or ""
        return False, "投票未生效（已投=%s 剩余=%s 提示=%r）" % (
            s.get("used"), s.get("left"), toast)

    return True, "已投=%s 剩余=%s 票夹=%s 提示=%r" % (
        s.get("used"), s.get("left"), s.get("ballot"), s.get("toast"))


# ============================================================ 单轮
class RoundSession:
    """一轮投票会话：持有 Chrome 实例与窗口句柄，供主循环控制等待与关闭。"""

    def __init__(self, chrome, hwnd, session, ox, oy, scale, target_vx, target_vy):
        self.chrome = chrome
        self.hwnd = hwnd
        self.session = session
        self.cdp = session.cdp
        self.ox, self.oy = ox, oy
        self.scale = scale
        self.target_vx = target_vx
        self.target_vy = target_vy
        self.minimized = False

    def minimize(self):
        """最小化窗口：等待期间不占用桌面，页面与 CDP 仍可用。"""
        if self.hwnd and not self.minimized:
            C.minimize_window(self.hwnd)
            self.minimized = True
            time.sleep(0.3)

    def restore(self):
        """恢复窗口并回到原点，保证后续坐标换算准确。"""
        if self.hwnd and self.minimized:
            C.restore_window(self.hwnd)
            self.minimized = False
            time.sleep(0.4)

    def close(self):
        """彻底关闭：先最小化避免闪屏，再 kill 整个进程树 + 删除 profile。

        评委编号存于 localStorage，必须销毁浏览器进程才会重置，
        下一轮重新打开才是全新的评委身份（全新 3 张票）。
        """
        try:
            if self.hwnd:
                C.minimize_window(self.hwnd)
        except Exception:
            pass
        try:
            self.chrome.kill()
        except Exception as e:
            log("关闭窗口失败：%s" % e, "WARN")
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)


def run_round(args, round_no, rng):
    """执行一轮投票。返回 (session, 成功, 说明)。session 可能为 None。"""
    profile = PROFILE_DIR
    shutil.rmtree(profile, ignore_errors=True)

    chrome = None
    last_err = ""
    for attempt in range(1, LAUNCH_RETRY + 1):
        try:
            chrome = C.Chrome(
                C.find_chrome(args.chrome), profile, URL,
                window_pos=WINDOW_POS, window_size=WINDOW_SIZE,
                headless=args.headless,
                extra_args=[] if args.headless else ["--start-fullscreen"],
            )
            chrome.launch()
            cdp = chrome.attach_page(url_contains="like.html")
            break
        except Exception as e:
            last_err = "%s: %s" % (type(e).__name__, e)
            log("窗口启动失败（第 %d/%d 次）：%s" % (attempt, LAUNCH_RETRY, last_err), "ERROR")
            if chrome:
                chrome.kill()
                chrome = None
            if attempt < LAUNCH_RETRY:
                sleep_until(time.time() + 3 * attempt)
    if not chrome:
        return None, False, "窗口启动失败：" + last_err

    sess = None
    try:
        # 会话建立（带自动重连能力）
        sess = Session(chrome, cdp)

        # ---------- 页面就绪 ----------
        state = wait_view(sess, ["v-login", "v-geo", "v-vote", "v-closed"])
        if state and state["view"] == "v-closed":
            log("投票通道已关闭（页面显示 VOTING CLOSED），无需再投", "WARN")
            return None, False, CLOSED_NOTE
        diag = ""
        if not state:
            # 云端 relay 到国内站点时首屏可能偶发超时（实测同一份代码
            # 有时 4 秒进页面、有时 45 秒还没渲染）。重新加载再等一轮，
            # 并打印诊断信息，便于区分「网络没通」和「被围栏拦」。
            diag = page_diag(cdp)
            log("页面加载超时（%s），重新加载后重试…" % diag, "WARN")
            try:
                cdp.evaluate("location.reload()")
            except Exception:
                pass
            sleep_until(time.time() + 3)
            state = wait_view(sess, ["v-login", "v-geo", "v-vote", "v-closed"],
                              timeout=LOAD_TIMEOUT + 30)
        if state and state["view"] == "v-closed":
            log("投票通道已关闭（页面显示 VOTING CLOSED），无需再投", "WARN")
            return None, False, CLOSED_NOTE
        if not state:
            return None, False, "页面加载超时（未进入登录/投票视图）｜" + diag
        if state["view"] == "v-geo":
            log("遇到地理围栏拦截（需现场定位或口令），本轮跳过", "WARN")
            return None, False, "地理围栏拦截"

        # ---------- 窗口几何（必须在任何点击之前校准） ----------
        # 前台模式：窗口全屏位于 (0,0)，视口原点 == 客户区原点，
        #           故 物理 = 视口CSS × 缩放，屏幕点可直接换算为视口点。
        #           全屏启动存在竞态（窗口可能暂时落在屏幕中部），
        #           必须先 force_window_origin 归位，否则点击会落空。
        # 无头模式：没有桌面窗口，但页面视口尺寸与前台一致（1536×960），
        #           因此屏幕坐标 → 视口坐标的换算关系完全相同。
        scale, _dpi = C.system_scale()
        hwnd = None
        ox = oy = 0
        if not args.headless:
            wins = C.find_chrome_windows(pid=chrome.proc.pid)
            if not wins:
                return None, False, "未找到无痕窗口句柄"
            hwnd = wins[0][0]
            ox, oy, rect = C.force_window_origin(hwnd, WINDOW_POS[0], WINDOW_POS[1])
            log("窗口已归位: rect=%s 客户区=(%d,%d)" % (rect, ox, oy))
        else:
            rect = "(headless)"

        # ---------- 进入投票 ----------
        if state["view"] == "v-login":
            if not click_element(sess, "#btn-pub-in"):
                return None, False, "未找到「进入投票」按钮"
            state = wait_view(sess, ["v-vote"], timeout=20)
            if not state:
                return None, False, "进入投票视图超时"

        # 简单点击模式：无头 / 非 Windows 没有桌面窗口锚点，直接把按钮滚进视口点中心。
        # 传 target_vy = -1 作为标记，cast_vote 会走 JS_BTN_CENTER_SAFE 分支。
        simple = getattr(args, "simple_click", False) or args.headless or not C.IS_WIN
        if simple:
            target_vx = target_vy = -1.0
            log("简单点击模式：按元素中心点击（无桌面锚点）")
        else:
            target_vx = (CLICK_X - ox) / scale
            target_vy = (CLICK_Y - oy) / scale
        session = RoundSession(chrome, hwnd, sess, ox, oy, scale, target_vx, target_vy)
        log("第 %d 轮 | 评委编号=%s | 剩余票=%s 已投=%s | 窗口rect=%s 客户区=(%d,%d) 缩放=%.2f" % (
            round_no, state.get("judge"), state.get("left"), state.get("used"),
            rect, ox, oy, scale))
        if target_vy >= 0:
            log("  目标屏幕点 (%d,%d) → 视口CSS(%.1f,%.1f)" % (
                CLICK_X, CLICK_Y, target_vx, target_vy))

        # ---------- 选本轮作品 ----------
        works = state.get("works") or []
        fixed = list(FIXED_WORKS)
        avail = [w for w in works if w.get("votable")]
        if len(avail) < 1:
            return session, False, "没有可投票的作品"

        # ---------- 票榜：同时用于「目标票数」判定与「排名压制」 ----------
        counts, rerr = None, ""
        target_votes = int(getattr(args, "target_votes", 0) or 0)
        need_rank = (not args.once_vote) and (not args.no_rank_weight)
        if need_rank or target_votes > 0:
            counts, rerr = fetch_ranking(sess)

        # 目标模式：东方智教的大众票数达到 target 就不再投
        if target_votes > 0:
            base_now = (counts or {}).get(_norm_title(RANK_BASE_TITLE), 0)
            if counts is None:
                log("  目标判定：读取票榜失败（%s），本轮继续按目标上限未知处理" % rerr, "WARN")
            else:
                log("  目标进度：《%s》%d / %d 票%s" % (
                    RANK_BASE_TITLE, base_now, target_votes,
                    "（还差 %d）" % (target_votes - base_now) if base_now < target_votes else ""))
                _stats["target_now"] = base_now
                _stats["target_votes"] = target_votes
                write_state()
                if base_now >= target_votes:
                    log("  ★ 已达到目标票数（%d ≥ %d），停止投票" % (base_now, target_votes), "INFO")
                    # 本轮没有投票，自己先把浏览器关掉，避免残留（main 拿到的 session 为 None）
                    try:
                        chrome.kill()
                    except Exception:
                        pass
                    return None, True, "__TARGET_REACHED__|%d|%d" % (base_now, target_votes)

        if args.once_vote:
            plan = [w for w in fixed if any(a["title"] == w for a in avail)]
            if not plan:
                plan = [avail[0]["title"]]
        else:
            # 排名压制：排在「东方智教」前面的队伍权重下调
            rank = None
            if need_rank:
                if counts is None:
                    log("  读取票榜失败（%s），本轮按默认权重选队" % rerr, "WARN")
                else:
                    base_n = counts.get(_norm_title(RANK_BASE_TITLE), 0)
                    if base_n <= 0:
                        log("  票榜里未读到《%s》票数，本轮按默认权重选队" % RANK_BASE_TITLE,
                            "WARN")
                    else:
                        above = sorted(((t, n) for t, n in counts.items() if n > base_n),
                                       key=lambda kv: -kv[1])
                        rank = (counts, base_n)
                        log("  大众票榜：《%s》%d 票%s；排在它前面的 %d 支队伍本轮权重降为 %d%%" % (
                            RANK_BASE_TITLE, base_n,
                            "，榜首 %d 票" % above[0][1] if above else "",
                            len(above), int(AHEAD_WEIGHT_FACTOR * 100)))
                        if above:
                            log("    压制名单：%s" % "、".join(
                                "《%s》%d" % (t, n) for t, n in above[:6]))
            rest = pick_random_works(works, fixed, RANDOM_WORKS, rng, rank=rank)
            plan = [w for w in fixed if any(a["title"] == w for a in avail)] + rest
        if not plan:
            return session, False, "未能确定本轮投票目标"
        log("  本轮计划投票：%s" % "、".join("《%s》" % t for t in plan))

        # ---------- 依次投票 ----------
        # 固定作品（东方智教）优先，确保必投上；失败会重试
        results = []
        fixed_set = set(FIXED_WORKS)
        ordered = [t for t in plan if t in fixed_set] + [t for t in plan if t not in fixed_set]

        for t in ordered:
            if stopped():
                break
            tries = 3 if t in fixed_set else 1     # 固定作品最多重试 3 次
            ok, note = False, ""
            for attempt in range(1, tries + 1):
                ok, note = cast_vote(session.session, t, ox, oy, scale, target_vx, target_vy, args.dry_run)
                if ok:
                    break
                if attempt < tries:
                    log("  《%s》第 %d 次投票失败，重试中…" % (t, attempt), "WARN")
                    time.sleep(1.2)
            if ok and not args.dry_run:
                _votes[t] = _votes.get(t, 0) + 1
                _stats["total_votes"] += 1
                write_state()
            results.append((t, ok, note))
            log("  %s《%s》%s" % ("✓" if ok else "✗", t, note))
            time.sleep(0.8)

        if args.debug_shot:
            try:
                cdp.screenshot(os.path.join(BASE_DIR, "autolike_round%d.png" % round_no))
            except Exception:
                pass

        if args.dry_run:
            return session, True, "dry-run：定位 %d 个作品，未实际投票" % len(results)

        if not results:
            return session, False, "本轮未产生任何投票"

        good = sum(1 for _, ok, _ in results if ok)
        detail = "；".join("%s%s" % (t, "" if ok else "(失败)") for t, ok, _ in results)
        st = sess_state(session.session) or {}
        return session, good > 0, "成功 %d/%d（%s）｜已投=%s 剩余=%s" % (
            good, len(results), detail, st.get("used"), st.get("left"))

    except Exception as e:
        log("本轮异常：%s\n%s" % (e, traceback.format_exc()), "ERROR")
        return session, False, "异常：%s" % e


# ============================================================ 主循环
def main():
    ap = argparse.ArgumentParser(description="点赞投票自动化")
    ap.add_argument("--url", default=None,
                    help="投票页地址（也可用环境变量 VOTE_URL 或同目录 .env 文件）")
    ap.add_argument("--max-cycles", type=int, default=0, help="最多执行轮数，0=无限")
    ap.add_argument("--dry-run", action="store_true", help="只验证定位与对齐，不实际投票")
    ap.add_argument("--once-vote", action="store_true", help="每轮只投 1 票，不投满 3 票")
    ap.add_argument("--no-rank-weight", action="store_true",
                    help="关闭排名压制（默认会把排在「东方智教」前面的队伍权重调低）")
    ap.add_argument("--target-votes", type=int, default=0,
                    help="目标模式：东方智教的大众票数达到该值就停止投票（0=不限）")
    ap.add_argument("--headless", action="store_true",
                    help="无头模式（默认不弹窗，完全不影响桌面操作）；"
                         "不加此参数则显示全屏窗口")
    ap.add_argument("--windowed", action="store_true",
                    help="前台显示全屏窗口（不加此参数默认无头运行）")
    ap.add_argument("--debug-shot", action="store_true", help="每轮保存截图")
    ap.add_argument("--simple-click", action="store_true",
                    help="省锚点模式：直接点按钮中心（无头/容器环境自动启用）")
    ap.add_argument("--profile-dir", default=None,
                    help="自定义浏览器 profile 目录（云端多实例隔离时用）")
    ap.add_argument("--chrome", default=None, help="自定义 chrome.exe 路径")
    ap.add_argument("--wait-min", type=float, default=WAIT_MIN)
    ap.add_argument("--wait-max", type=float, default=WAIT_MAX)
    ap.add_argument("--seed", type=int, default=None, help="随机种子（可复现）")
    args = ap.parse_args()

    signal.signal(signal.SIGINT, on_signal)
    try:
        signal.signal(signal.SIGTERM, on_signal)
    except Exception:
        pass

    if os.path.exists(STOP_FILE):
        try:
            os.remove(STOP_FILE)
        except Exception:
            pass

    rng = random.Random(args.seed)
    # 清零统计并立即落盘，供 GUI 面板读取
    _votes.clear()
    _stats.update({"round": 0, "ok_rounds": 0, "fail_rounds": 0, "total_votes": 0,
                   "target_votes": int(getattr(args, "target_votes", 0) or 0),
                   "target_reached": False, "target_now": 0, "closed": False})
    write_state()
    # 默认无头运行：完全不弹窗，不打扰桌面操作
    # 加 --windowed 则显示全屏窗口（等待期间自动最小化）
    args.headless = not args.windowed
    if args.profile_dir:
        # 云端多实例隔离：每个实例用独立 profile，互不干扰
        globals()["PROFILE_DIR"] = os.path.abspath(args.profile_dir)
        log("  Profile  : %s" % PROFILE_DIR)
    # 投票地址：命令行 > 环境变量 > .env（代码里不留任何分享码）
    global URL
    if args.url:
        URL = args.url
    if not URL:
        log("未配置投票页地址。请任选一种方式：", "ERROR")
        log("  1) 命令行参数 --url \"https://.../like.html?sharecode=xxx&m=pub5\"", "ERROR")
        log("  2) 环境变量 VOTE_URL=...", "ERROR")
        log("  3) 在脚本同目录建 .env 文件，写一行 VOTE_URL=...", "ERROR")
        return
    log("=" * 66)
    log("点赞投票自动化启动")
    log("  运行模式 : %s" % ("无头（不弹窗，不影响桌面操作）" if args.headless
                             else "前台全屏窗口（等待期自动最小化）"))
    log("  目标页面 : %s" % mask_url(URL))
    log("  点击坐标 : 屏幕物理 (%d, %d)" % (CLICK_X, CLICK_Y))
    log("  每轮投票 : %s + 随机 %d 个（苍龙辅师 权重 %d，其余 %d）" % (
        "、".join(FIXED_WORKS), RANDOM_WORKS,
        WORK_WEIGHTS.get("苍龙辅师", 1), 1))
    log("  等待区间 : %.0f–%.0f 秒（均匀随机）" % (args.wait_min, args.wait_max))
    log("  停止方式 : Ctrl+C ｜ 或创建 %s" % STOP_FILE)

    ok_cnt = fail_cnt = rno = 0
    session = None
    try:
        while not stopped():
            if args.max_cycles and rno >= args.max_cycles:
                break
            rno += 1

            # ---- 本轮：开启全新无痕窗口（全新评委编号 → 全新 3 张票）----
            session, ok, note = run_round(args, rno, rng)
            # 目标模式达成：直接收工，不计为本轮失败
            if note == CLOSED_NOTE:
                # 投票通道已关闭：这是"终点"而不是"失败"，直接收工
                _stats["closed"] = True
                write_state()
                log("投票通道已关闭，脚本结束（已投出的票仍然有效）")
                rno -= 1          # 这一轮没有真正投票，不计轮次
                break
            if isinstance(note, str) and note.startswith("__TARGET_REACHED__"):
                parts = note.split("|")
                try:
                    now_n, tgt_n = int(parts[1]), int(parts[2])
                except Exception:
                    now_n, tgt_n = 0, 0
                _stats["target_reached"] = True
                _stats["target_votes"] = tgt_n
                _stats["target_now"] = now_n
                write_state()
                log("目标达成：《%s》%d / %d 票，脚本结束" % (RANK_BASE_TITLE, now_n, tgt_n))
                rno -= 1          # 这一轮没有真正投票，不计轮次
                break
            if stopped():
                # 被用户停止打断，不计为失败轮次
                log("第 %d 轮被手动停止" % rno, "WARN")
                if session:
                    session.close()
                    session = None
                break
            if ok:
                ok_cnt += 1
                _stats["ok_rounds"] += 1
                log("第 %d 轮成功：%s" % (rno, note))
            else:
                fail_cnt += 1
                _stats["fail_rounds"] += 1
                log("第 %d 轮失败：%s" % (rno, note), "WARN")
            _stats["round"] = rno
            write_state()

            if args.max_cycles and rno >= args.max_cycles:
                break
            if stopped():
                break

            # ---- 等待 15–45 秒（均匀随机）----
            # 等待期间把窗口最小化：不占用桌面，页面与 CDP 通道仍然可用
            wait = random.uniform(args.wait_min, args.wait_max)
            if session:
                session.minimize()
            log("等待 %.1f 秒后关闭本轮无痕窗口并重开…" % wait)
            if not sleep_until(time.time() + wait):
                break

            # ---- 彻底关闭本轮无痕窗口 ----
            # 必须销毁浏览器进程：评委编号存于 localStorage，
            # 只有彻底关闭才能在下轮重开时拿到新的评委身份与 3 张票。
            if session:
                session.restore()
                session.close()
                log("本轮无痕窗口已彻底关闭（进程树已结束，profile 已清理）")
                session = None
    finally:
        if session:
            try:
                session.close()
            except Exception:
                pass
        shutil.rmtree(PROFILE_DIR, ignore_errors=True)
        write_state()
        log("结束｜成功=%d 失败=%d 总轮次=%d" % (ok_cnt, fail_cnt, rno))
        log.close()


if __name__ == "__main__":
    main()
