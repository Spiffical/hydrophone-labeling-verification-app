import faulthandler
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path

from app.config import get_config
from app.main import create_app
from app.utils.http_performance import QuickRequestHandler


def find_free_port(preferred: int = 8050) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


def enable_thread_dumps() -> None:
    """`kill -USR1 <pid>` prints every thread's stack to stderr (the server log)
    and the server carries on: shows what a hung dashboard is waiting on."""
    if hasattr(signal, "SIGUSR1"):
        faulthandler.register(signal.SIGUSR1, all_threads=True)


def main():
    enable_thread_dumps()
    config = get_config()

    if config.get("reset_mock"):
        generator = Path(__file__).resolve().parent / "scripts" / "generate_mock_data.py"
        if generator.exists():
            result = subprocess.run([sys.executable, str(generator)])
            if result.returncode != 0:
                raise SystemExit("Mock data generation failed.")
        else:
            raise SystemExit(f"Mock data generator not found at {generator}")

    app = create_app(config)

    server_cfg = config.get("server", {})
    host = server_cfg.get("host") or os.environ.get("HOST", "127.0.0.1")
    preferred_port = server_cfg.get("port")
    if preferred_port is None:
        preferred_port = int(os.environ.get("PORT", "8050"))
    port = find_free_port(preferred_port)
    if port != preferred_port:
        print(f"Port {preferred_port} in use, switching to {port}")

    app.run(debug=False, host=host, port=port, threaded=True, request_handler=QuickRequestHandler)


if __name__ == "__main__":
    main()
