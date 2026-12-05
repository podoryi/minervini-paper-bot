import glob
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

os.chdir(r"C:\Users\podor\minervini_bot")
os.makedirs("paper_logs", exist_ok=True)
LOG_FILE = os.path.join("paper_logs", "scheduler_run.log")


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    with open(LOG_FILE, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def kill_stale_bot_processes() -> None:
    my_pids = {os.getpid(), os.getppid()}
    ps_cmd = (
        "Get-CimInstance Win32_Process | "
        "Where-Object { $_.Name -like 'python*' -and $_.CommandLine -match 'minervini_bot' } | "
        "Select-Object -ExpandProperty ProcessId"
    )
    res = subprocess.run(["powershell", "-NoProfile", "-Command", ps_cmd], capture_output=True, text=True)
    for raw in res.stdout.splitlines():
        raw = raw.strip()
        if raw.isdigit():
            pid = int(raw)
            if pid not in my_pids:
                subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)


def sync_git_preserving_logs() -> None:
    bak_dir = os.path.join(tempfile.gettempdir(), "minervini_logs_bak")
    shutil.rmtree(bak_dir, ignore_errors=True)
    os.makedirs(bak_dir, exist_ok=True)
    for pat in ("paper_logs/*.json", "paper_logs/*.csv", "paper_logs/*.txt"):
        for src in glob.glob(pat):
            shutil.copy2(src, bak_dir)

    subprocess.run(["git", "rebase", "--abort"], capture_output=True)
    subprocess.run(["git", "merge", "--abort"], capture_output=True)
    subprocess.run(["git", "checkout", "--", "paper_logs/"], capture_output=True)
    pull = subprocess.run(["git", "pull", "--rebase", "--autostash", "origin", "main"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if pull.returncode != 0:
        log("[WARN] git pull 충돌 감지 - rebase 중단 후 로컬 V5.1_PRO 코드 유지")
        subprocess.run(["git", "rebase", "--abort"], capture_output=True)

    for src in glob.glob(os.path.join(bak_dir, "*")):
        shutil.copy2(src, "paper_logs")


def main() -> int:
    log("============================================================")
    log("[START] Minervini V5.3_G-14_50MA_COMP_H08_P80 US Bot Boot (UTF-8 Native)")
    kill_stale_bot_processes()

    log("[1/5] 무충돌 Git 동기화 중 (로컬 paper_logs 원장 보존)...")
    sync_git_preserving_logs()

    log("[2/5] 계좌 및 보유 포지션 상태 확인...")
    st = subprocess.run([sys.executable, "-u", "record_trade.py", "status"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    for line in st.stdout.splitlines():
        log("  " + line)

    log("[3/5] 메인 스크리닝 및 주문 엔진(main.py) 백그라운드 기동...")
    main_log = open(os.path.join("paper_logs", "main_engine.log"), "w", encoding="utf-8")
    main_proc = subprocess.Popen([sys.executable, "-u", "main.py"], stdout=main_log, stderr=subprocess.STDOUT)
    time.sleep(8)
    if os.path.exists(os.path.join("paper_logs", "main_engine.log")):
        with open(os.path.join("paper_logs", "main_engine.log"), encoding="utf-8", errors="replace") as f:
            for line in f.readlines()[-20:]:
                print("  " + line.rstrip(), flush=True)

    log("[4/5] 실시간 장중 피벗·손절·SGOV 파킹 감시 시작 (intraday_monitor.py)...")
    mon_log_path = os.path.join("paper_logs", "intraday_monitor.log")
    mon_proc = subprocess.Popen(
        [sys.executable, "-u", "intraday_monitor.py"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    with open(mon_log_path, "w", encoding="utf-8") as mf:
        assert mon_proc.stdout is not None
        for line in mon_proc.stdout:
            print(line, end="", flush=True)
            mf.write(line)
            mf.flush()
    mon_exit = mon_proc.wait()
    log(f"[4/5-END] intraday_monitor 종료 (exit={mon_exit})")

    log("[5/5] 장 마감 일일 복기 및 정산 실행...")
    rev = subprocess.run([sys.executable, "-u", "daily_review.py", "--save"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    for line in rev.stdout.splitlines():
        log("  " + line)
    if os.path.exists("audit_backtest.py"):
        subprocess.run([sys.executable, "-u", "audit_backtest.py", "--save"], capture_output=True)

    if main_proc.poll() is None:
        main_proc.terminate()
    main_log.close()
    log(f"[END] Finished exit={mon_exit}")
    return mon_exit


if __name__ == "__main__":
    raise SystemExit(main())
