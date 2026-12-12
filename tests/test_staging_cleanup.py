"""隔离验收的清理必须有界，不让上游残留请求阻止失败回执落盘。"""
import signal
import subprocess
import sys
from pathlib import Path


# 历史清理算法的离线回归；当前发布入口不执行旧协议。
STAGE = Path(__file__).resolve().parents[1] / "docs/archive/legacy-stage.sh.txt"


def test_stage_shell_syntax():
    subprocess.run(["bash", "-n", str(STAGE)], check=True)


def test_cleanup_terminates_an_unresponsive_owned_probe():
    source = STAGE.read_text()
    helper = source[source.index("stop_verify_server() {"):source.index("cmd_verify() {")]
    child = subprocess.Popen(
        [sys.executable, "-c", "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
         "print('ready', flush=True); signal.pause()"],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert child.stdout.readline().strip() == "ready"
        script = "warn() { printf '%s\\n' \"$*\" >&2; }\n" + helper + '\nstop_verify_server "$1"\n'
        result = subprocess.run(
            ["bash", "-c", script, "cleanup-test", str(child.pid)],
            capture_output=True, text=True, timeout=8,
        )
        assert result.returncode == 0, result.stderr
        assert "退出超时" in result.stderr
        assert child.wait(timeout=2) == -signal.SIGKILL
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=2)
        child.stdout.close()
