import subprocess
import threading

from app.core.logger import log


def run_logged_command(cmd: list[str], timeout: int) -> None:
    """Run a CLI command while streaming its output lines to the logger."""
    process = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    timed_out = threading.Event()

    def _kill_on_timeout() -> None:
        timed_out.set()
        process.kill()

    timer = threading.Timer(timeout, _kill_on_timeout)
    timer.start()
    output_lines: list[str] = []
    try:
        if process.stdout is not None:
            for raw_line in process.stdout:
                line = raw_line.rstrip()
                if line:
                    output_lines.append(line)
                    log.info(line)
        returncode = process.wait()
    finally:
        timer.cancel()

    if timed_out.is_set():
        raise subprocess.TimeoutExpired(
            cmd=cmd,
            timeout=timeout,
            output="\n".join(output_lines),
        )
    if returncode != 0:
        raise subprocess.CalledProcessError(
            returncode=returncode,
            cmd=cmd,
            output="\n".join(output_lines),
        )
