# -*- coding: utf-8 -*-
"""后台启动 / 停止 辅助器。

用法：
    python launcher.py start [传给 autolike.py 的参数...]
    python launcher.py stop
    python launcher.py status

start：以后台进程（pythonw）方式启动 autolike.py，PID 写入 autolike.pid
stop ：先写停止标志让脚本优雅退出，超时则强制结束进程树，并清理 Chrome 残留
"""
import os
import signal
import subprocess
import sys
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(BASE_DIR, "autolike.py")
PID_FILE = os.path.join(BASE_DIR, "autolike.pid")
STOP_FILE = os.path.join(BASE_DIR, "autolike.stop")
LOG_FILE = os.path.join(BASE_DIR, "autolike.log")

# 调用 tasklist / taskkill / powershell 时不要弹控制台窗口
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def read_pid():
    try:
        with open(PID_FILE) as f:
            return int(f.read().strip())
    except Exception:
        return None


def pid_alive(pid):
    if not pid:
        return False
    try:
        out = subprocess.run(["tasklist", "/fi", "PID eq %d" % pid, "/fo", "csv", "/nh"],
                             capture_output=True, timeout=15,
                             creationflags=NO_WINDOW).stdout
        # tasklist 输出为系统 ANSI(GBK) 编码，需容错解码
        txt = out.decode("utf-8", "replace") if isinstance(out, bytes) else str(out)
        return str(pid) in txt
    except Exception:
        return False


def cmd_start(extra):
    if read_pid() and pid_alive(read_pid()):
        print("脚本已在运行（PID %d），如需重启请先运行 stop.bat" % read_pid())
        return
    if os.path.exists(STOP_FILE):
        os.remove(STOP_FILE)

    # 优先用 pythonw（无控制台窗口，完全后台）
    pythonw = None
    exe_dir = os.path.dirname(sys.executable)
    for cand in (os.path.join(exe_dir, "pythonw.exe"),
                 os.path.join(exe_dir, "python3.exe")):
        if os.path.isfile(cand):
            pythonw = cand
            break

    args = [pythonw or sys.executable, SCRIPT] + extra
    # stdout/stderr 直接继承父进程句柄，避免与脚本自身写同一日志文件造成交错乱码
    proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, cwd=BASE_DIR,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with open(PID_FILE, "w") as f:
        f.write(str(proc.pid))
    print("已在后台启动（PID %d）" % proc.pid)
    print("  日志：%s" % LOG_FILE)
    print("  停止：stop.bat 或在脚本目录创建 autolike.stop")


def kill_chrome_children(pid):
    """结束该脚本启动的 Chrome 进程树。"""
    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                   capture_output=True, timeout=30, creationflags=NO_WINDOW)


def kill_chrome_by_profile(timeout=25):
    """按 profile 目录精确杀掉残留的 Chrome 进程。

    Chrome 的 GPU / 渲染子进程会脱离父进程树，taskkill /T 杀不到，
    残留下来既占内存又锁住 profile 目录（下次启动会卡住）。
    """
    import tempfile
    for name in ("autolike_profile", "votestats_profile", "votestats_reader"):
        raw = os.path.join(tempfile.gettempdir(), name).replace("/", "\\").lower()
        ps = (
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            "Where-Object { $_.CommandLine -like '*" + raw + "*' } | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
            "-ErrorAction SilentlyContinue }"
        )
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-Command", ps],
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=timeout,
                           creationflags=NO_WINDOW)
        except Exception:
            pass


def cmd_stop():
    # 1) 写停止标志，让脚本自行优雅退出
    try:
        with open(STOP_FILE, "w") as f:
            f.write("stop")
        print("已发送停止标志，等待脚本退出…")
    except Exception as e:
        print("写停止标志失败：%s" % e)

    pid = read_pid()
    deadline = time.time() + 20
    while time.time() < deadline:
        if not pid_alive(pid):
            break
        time.sleep(0.5)

    # 2) 超时则强制结束
    if pid and pid_alive(pid):
        print("未在超时内退出，强制结束 PID %d" % pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
        time.sleep(1.5)
        if pid_alive(pid):
            kill_chrome_children(pid)

    # 3) 清理该 PID 名下残留的 Chrome（无痕窗口）
    if pid:
        kill_chrome_children(pid)

    # 4) 兜底：按 profile 路径清理脱离进程树的 Chrome 残留
    kill_chrome_by_profile()

    for f in (PID_FILE, STOP_FILE):
        try:
            os.remove(f)
        except Exception:
            pass
    print("已停止。")


def cmd_status():
    pid = read_pid()
    alive = pid_alive(pid)
    print("运行状态：%s（PID %s）" % ("运行中" if alive else "未运行", pid))
    if os.path.exists(STOP_FILE):
        print("存在停止标志 autolike.stop")
    if os.path.exists(LOG_FILE):
        print("日志文件：%s" % LOG_FILE)


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "start"
    if action == "start":
        cmd_start(sys.argv[2:])
    elif action == "stop":
        cmd_stop()
    elif action == "status":
        cmd_status()
    else:
        print("用法：python launcher.py start|stop|status")
        sys.exit(1)
