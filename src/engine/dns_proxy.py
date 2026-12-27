"""
Suylios Downloader - Embedded Rust DoH & TR DPI Local Proxy Manager.

Manages a single background ``suylios-engine proxy`` daemon listening strictly
on ``127.0.0.1:<ephemeral>`` (dual-protocol HTTP CONNECT + SOCKS5h). Zero
external ports, zero telemetry, live reconfiguration via stdin JSON commands.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import subprocess
import threading
import time
from typing import Any, Optional

from src.engine.rust_bridge import locate_rust_engine

logger = logging.getLogger("suylios.dns_proxy")


class LocalDnsProxyManager:
    """Thread-safe lifecycle manager for the embedded ``suylios-engine proxy`` daemon."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._proc: Optional[subprocess.Popen] = None
        self._port: int = 0
        self._http_proxy: str = ""
        self._socks5_proxy: str = ""
        self._provider: str = "disabled"
        self._dpi_mode: str = "superonline_oob"
        self._custom_url: str = ""

    def _is_alive_locked(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._port > 0

    def get_http_proxy(self) -> str:
        """Return ``http://127.0.0.1:<port>`` when the proxy daemon is alive, else ``""``."""
        with self._lock:
            if self._is_alive_locked():
                return self._http_proxy
            if self._proc is not None and self._proc.poll() is not None:
                self._clear_state_locked()
            return ""

    def get_socks5_proxy(self) -> str:
        with self._lock:
            if self._is_alive_locked():
                return self._socks5_proxy
            return ""

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            running = self._is_alive_locked()
            return {
                "running": running,
                "port": self._port if running else 0,
                "http_proxy": self._http_proxy if running else "",
                "socks5_proxy": self._socks5_proxy if running else "",
                "provider": self._provider,
                "dpi_mode": self._dpi_mode,
                "custom_url": self._custom_url,
            }

    def _clear_state_locked(self) -> None:
        self._proc = None
        self._port = 0
        self._http_proxy = ""
        self._socks5_proxy = ""

    def _read_json_line_with_timeout(
        self, proc: subprocess.Popen, timeout: float = 5.0
    ) -> Optional[dict[str, Any]]:
        result: dict[str, Any] = {}
        done = threading.Event()

        def _reader() -> None:
            try:
                if proc.stdout is None:
                    return
                for raw in proc.stdout:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                    except Exception:
                        continue
                    if isinstance(parsed, dict):
                        result["data"] = parsed
                        return
            finally:
                done.set()

        t = threading.Thread(target=_reader, daemon=True, name="dns-proxy-read")
        t.start()
        done.wait(timeout=timeout)
        return result.get("data")

    def configure(self, provider: str, dpi_mode: str = "superonline_oob", custom_url: str = "") -> str:
        """Start, reconfigure live, or stop the embedded DoH/DPI local proxy."""
        prov = str(provider or "disabled").strip().lower() or "disabled"
        dpi = str(dpi_mode or "superonline_oob").strip().lower() or "off"
        cust = str(custom_url or "").strip()

        with self._lock:
            self._provider = prov
            self._dpi_mode = dpi
            self._custom_url = cust

            if prov in ("disabled", "off", "none"):
                self._stop_locked()
                return ""

            # Live reconfigure if daemon is already alive
            if self._is_alive_locked() and self._proc is not None and self._proc.stdin is not None:
                msg = json.dumps(
                    {
                        "cmd": "reconfigure",
                        "provider": prov,
                        "dpi_mode": dpi,
                        "custom_url": cust,
                    },
                    ensure_ascii=False,
                )
                try:
                    self._proc.stdin.write(msg + "\n")
                    self._proc.stdin.flush()
                    resp = self._read_json_line_with_timeout(self._proc, timeout=3.0)
                    if resp and resp.get("ok"):
                        self._provider = str(resp.get("provider") or prov)
                        self._dpi_mode = str(resp.get("dpi_mode") or dpi)
                        logger.info(
                            "Embedded DoH proxy reconfigured: provider=%s dpi=%s port=%d",
                            self._provider,
                            self._dpi_mode,
                            self._port,
                        )
                        return self._http_proxy
                except Exception as exc:
                    logger.warning("Embedded DoH proxy reconfigure failed (%s), restarting…", exc)
                self._stop_locked()

            # Spawn fresh daemon
            rust_bin = locate_rust_engine()
            if not rust_bin:
                logger.warning("suylios-engine binary not found; embedded DoH proxy unavailable.")
                return ""

            payload = json.dumps(
                {
                    "provider": prov,
                    "dpi_mode": dpi,
                    "custom_url": cust,
                },
                ensure_ascii=False,
            )
            cflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
            try:
                proc = subprocess.Popen(
                    [rust_bin, "proxy", payload],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=1,
                    creationflags=cflags,
                )
            except Exception as exc:
                logger.error("Failed to start embedded DoH proxy: %s", exc)
                return ""

            resp = self._read_json_line_with_timeout(proc, timeout=5.0)
            if not resp or not resp.get("ok") or not resp.get("port"):
                logger.error("Embedded DoH proxy did not report ready: %s", resp)
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                return ""

            self._proc = proc
            self._port = int(resp["port"])
            self._http_proxy = str(resp.get("http_proxy") or f"http://127.0.0.1:{self._port}")
            self._socks5_proxy = str(resp.get("socks5_proxy") or f"socks5h://127.0.0.1:{self._port}")
            self._provider = str(resp.get("provider") or prov)
            self._dpi_mode = str(resp.get("dpi_mode") or dpi)
            logger.info(
                "Embedded DoH proxy ready on %s (provider=%s, dpi=%s)",
                self._http_proxy,
                self._provider,
                self._dpi_mode,
            )
            return self._http_proxy

    def _stop_locked(self) -> None:
        proc = self._proc
        self._clear_state_locked()
        if proc is None:
            return
        try:
            if proc.poll() is None and proc.stdin is not None:
                proc.stdin.write('{"cmd":"stop"}\n')
                proc.stdin.flush()
                time.sleep(0.05)
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def stop(self) -> None:
        with self._lock:
            self._stop_locked()


dns_proxy = LocalDnsProxyManager()
atexit.register(dns_proxy.stop)
