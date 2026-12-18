"""Local-only ForgeReceipts UI. Binds 127.0.0.1. No CDN, no telemetry."""

from __future__ import annotations

import base64
import errno
import json
import mimetypes
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from forgereceipts import __version__
from forgereceipts.debug import debug_enabled, debug_log
from forgereceipts.demo import SAMPLE_NAME, sample_sha256, write_sample
from forgereceipts.exchange import (
    SAVED_PLAIN,
    dump_bundle,
    dump_receipt,
    load_receipts_from_text,
    verify_payload,
    verify_text,
    parse_payload,
)
from forgereceipts.filing import render_html, render_txt, templates as filing_templates
from forgereceipts.forensics import reverify_bytes, reverify_path, sha256_bytes, sha256_path
from forgereceipts.guide import topics_for
from forgereceipts.jurisdictions import DEFAULT_JURISDICTION, get_jurisdiction
from forgereceipts.legal import NOT_LEGAL_ADVICE, catalog as legal_catalog, reference as legal_reference
from forgereceipts.limits import MAX_BODY, MAX_FILE_BYTES
from forgereceipts.lock import SessionLock
from forgereceipts.paths import data_dir as resolve_data_dir
from forgereceipts.plain import NOT_LEGAL_PROOF, TOO_BIG, PlainError, parse_json_bytes
from forgereceipts.score import pattern_strength
from forgereceipts.settings import load_settings, save_settings
from forgereceipts.store import ForgeStore, verify_jsonl
from forgereceipts.tools import availability as tools_availability, run as tools_run

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787


# --- Port fallback (ARCH-001 port collisions) ---------------------------------
# The documented default port stays the first try. When the caller did not pick a
# port and the default is taken (EADDRINUSE on bind), bind the next free port in
# default..default+PORT_FALLBACK_SPAN directly (no connect_ex probe). An explicit
# --port never moves: it fails with an accurate "already in use" message.
PORT_FALLBACK_SPAN = 20


def port_in_use(exc: OSError) -> bool:
    return exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048


def bind_with_fallback(factory, host: str, port: int, fallback: bool):
    """Call factory(host, candidate) which binds; return (server, bound_port).

    factory must raise OSError (or the app's own bind error) when the port is taken.
    """
    port = int(port)
    if not fallback or port <= 0:
        return factory(host, port), port
    last_exc: OSError | None = None
    for candidate in range(port, min(port + PORT_FALLBACK_SPAN, 65535) + 1):
        try:
            return factory(host, candidate), candidate
        except OSError as exc:
            if not port_in_use(exc):
                raise
            last_exc = exc
    raise OSError(
        errno.EADDRINUSE,
        f"no free port in {port}-{min(port + PORT_FALLBACK_SPAN, 65535)} ({last_exc})",
    )


def cli_port_choice(port, default_port: int, argv=None, env_names=()):
    """Return (port, fallback). fallback is False when --port (or a port env var) was given."""
    # argv=None means the process arguments; pass the argv that argparse parsed.
    args = list(sys.argv[1:] if argv is None else argv)
    if any(a == "--port" or a.startswith("--port=") for a in args):
        return (default_port if port is None else int(port)), False
    for name in env_names:
        raw = (os.environ.get(name) or "").strip()
        if raw:
            try:
                return int(raw), False
            except ValueError:
                raise ValueError(f"{name} must be an integer port (got {raw!r}).") from None
    return (default_port if port is None else int(port)), True
# --- end port fallback --------------------------------------------------------
STATIC_DIR = Path(__file__).resolve().parent / "static"

_STATE = threading.local()


def _app_state(data_dir: Path) -> dict[str, Any]:
    # Process-wide singleton keyed by data_dir string.
    cache = getattr(_app_state, "_cache", None)
    if cache is None:
        cache = {}
        setattr(_app_state, "_cache", cache)
    key = str(data_dir.resolve())
    if key not in cache:
        cache[key] = {
            "dir": data_dir,
            "store": ForgeStore(data_dir),
            "lock": SessionLock(data_dir),
        }
    return cache[key]


def reset_state() -> None:
    setattr(_app_state, "_cache", {})


class ForgeHandler(BaseHTTPRequestHandler):
    server_version = f"ForgeReceipts/{__version__}"

    @property
    def data_dir(self) -> Path:
        return Path(getattr(self.server, "forge_data_dir"))  # type: ignore[arg-type]

    def log_message(self, fmt: str, *args: object) -> None:
        sys_stderr = __import__("sys").stderr
        line = "127.0.0.1 local %s" % (fmt % args)
        sys_stderr.write(line + "\n")
        if debug_enabled():
            debug_log(line)

    def _state(self) -> dict[str, Any]:
        return _app_state(self.data_dir)

    def _send(self, status: int, body: bytes, content_type: str, extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-ForgeReceipts", "local-only")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
        self._send(status, raw, "application/json; charset=utf-8")

    def _plain_error(self, exc: BaseException, status: int = 400) -> None:
        payload: dict[str, Any] = {
            "error": str(exc),
            "plain": True,
            "disclaimer": NOT_LEGAL_PROOF,
        }
        if debug_enabled():
            payload["debug_type"] = type(exc).__name__
        self._json(payload, status)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length > MAX_BODY:
            raise PlainError(TOO_BIG)
        raw = self.rfile.read(length) if length else b"{}"
        return parse_json_bytes(raw)

    def _wants_json(self) -> bool:
        """Machine clients that ask for JSON. Browsers ask for HTML first."""
        accept = (self.headers.get("Accept") or "").lower()
        if not accept or accept.strip() == "*/*":
            return False
        for part in accept.split(","):
            media = part.split(";", 1)[0].strip()
            if media in {"text/html", "application/xhtml+xml"}:
                return False
            if media == "application/json":
                return True
        return False

    def _spa(self) -> None:
        if self._wants_json():
            _host, port = self.server.server_address[:2]
            self._json(
                {
                    "name": "ForgeReceipts",
                    "version": __version__,
                    "author": "Aziel Eliab",
                    "open": f"http://127.0.0.1:{port}/",
                    "hint": "forgereceipts ui",
                    "disclaimer": NOT_LEGAL_PROOF,
                }
            )
            return
        index = STATIC_DIR / "index.html"
        body = index.read_bytes()
        self._send(200, body, "text/html; charset=utf-8")

    def _static(self, name: str) -> None:
        # Prevent path traversal.
        dest = (STATIC_DIR / name).resolve()
        if STATIC_DIR.resolve() not in dest.parents and dest != STATIC_DIR.resolve():
            self._json({"error": "not found"}, 404)
            return
        if not dest.is_file():
            self._json({"error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(str(dest))[0] or "application/octet-stream"
        if dest.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        if dest.suffix in {".js", ".css", ".html", ".webmanifest", ".json"}:
            ctype = {
                ".js": "application/javascript; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".html": "text/html; charset=utf-8",
                ".webmanifest": "application/manifest+json",
                ".json": "application/json; charset=utf-8",
            }[dest.suffix]
        self._send(200, dest.read_bytes(), ctype)

    def _locked_out(self) -> bool:
        lock: SessionLock = self._state()["lock"]
        return lock.is_set() and not lock.unlocked

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send(204, b"", "text/plain")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        if path == "/health":
            self._json({"ok": True, "bind": "127.0.0.1", "version": __version__})
            return
        if path in {"/", "/index.html"}:
            self._spa()
            return
        if path == "/manifest.webmanifest":
            self._static("manifest.webmanifest")
            return
        if path.startswith("/static/"):
            self._static(path[len("/static/") :])
            return
        # SPA routes — never 500 a tools/nav page.
        if path in {
            "/home",
            "/log",
            "/incident",
            "/forensics",
            "/journal",
            "/file",
            "/filing",
            "/guide",
            "/tools",
            "/verify",
            "/lock",
            "/receipts",
            "/import",
            "/export",
            "/io",
            "/demo",
            "/doctor",
        }:
            self._spa()
            return

        if path.startswith("/api/"):
            if path not in {"/api/lock", "/api/meta"} and self._locked_out():
                self._json({"error": "locked", "unlocked": False}, 401)
                return
            try:
                self._api_get(path, qs)
            except PlainError as exc:
                self._plain_error(exc, 400)
            except Exception as exc:  # noqa: BLE001
                debug_log(f"GET {path} {type(exc).__name__}: {exc}")
                self._plain_error(exc, 400)
            return

        self._spa()

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            self._json({"error": "not found"}, 404)
            return
        if path not in {"/api/lock/unlock", "/api/lock/set"} and self._locked_out():
            self._json({"error": "locked", "unlocked": False}, 401)
            return
        try:
            body = self._read_json()
            self._api_post(path, body)
        except PlainError as exc:
            self._plain_error(exc, 400)
        except Exception as exc:  # noqa: BLE001
            debug_log(f"POST {path} {type(exc).__name__}: {exc}")
            self._plain_error(exc, 400)

    def _api_get(self, path: str, qs: dict[str, list[str]]) -> None:
        state = self._state()
        store: ForgeStore = state["store"]
        store.reload()
        lock: SessionLock = state["lock"]

        if path == "/api/meta":
            settings = load_settings(self.data_dir)
            selected = get_jurisdiction(settings.get("jurisdiction"))
            self._json(
                {
                    "name": "ForgeReceipts",
                    "version": __version__,
                    "author": "Aziel Eliab",
                    "motto": "Child's Best Interests First. Integrity Over Narrative. Local Control. Always.",
                    "disclaimer": NOT_LEGAL_PROOF,
                    "legal_disclaimer": NOT_LEGAL_ADVICE,
                    "bind": "127.0.0.1",
                    "local_only": True,
                    "telemetry": False,
                    "accounts": False,
                    "not_legal_advice": True,
                    "not_legal_proof": True,
                    "debug": debug_enabled(),
                    "max_file_bytes": MAX_FILE_BYTES,
                    "download": "https://forgereceipts-download-tracker.vibelock.workers.dev/",
                    "one_counter": True,
                    "lock": lock.status(),
                    "tools": tools_availability(),
                    "jurisdiction": selected["id"],
                    "jurisdiction_name": selected["name"],
                    "settings": settings,
                    "nav": [
                        "log",
                        "journal",
                        "forensics",
                        "file",
                        "guide",
                        "verify",
                        "io",
                    ],
                }
            )
            return
        if path == "/api/settings":
            self._json(load_settings(self.data_dir))
            return
        if path == "/api/jurisdictions":
            self._json(legal_catalog())
            return
        if path == "/api/lock":
            self._json(lock.status())
            return
        if path == "/api/receipts":
            kind = (qs.get("kind") or [None])[0]
            rows = store.records_of(kind) if kind else store.records()
            self._json({"receipts": rows, "length": len(store), "verify": _verify_dict(store)})
            return
        if path.startswith("/api/receipts/"):
            digest = path.rsplit("/", 1)[-1]
            row = store.get_by_hash(digest)
            if row is None:
                self._json({"error": "No receipt with that hash on this computer.", "plain": True}, 404)
                return
            self._json({"receipt": row, "plain": _plain_for(row), "disclaimer": NOT_LEGAL_PROOF})
            return
        if path == "/api/doctor":
            from forgereceipts.doctor import run_doctor

            self._json(run_doctor(self.data_dir))
            return
        if path == "/api/demo":
            self._json(
                {
                    "name": SAMPLE_NAME,
                    "sha256": sample_sha256(),
                    "plain": "Tap Try a sample to save a practice receipt.",
                    "disclaimer": NOT_LEGAL_PROOF,
                }
            )
            return
        if path == "/api/score":
            self._json(pattern_strength(store.records()))
            return
        if path == "/api/legal":
            settings = load_settings(self.data_dir)
            jid = (qs.get("jurisdiction") or [settings.get("jurisdiction") or DEFAULT_JURISDICTION])[0]
            self._json(legal_reference(jid))
            return
        if path == "/api/guide":
            settings = load_settings(self.data_dir)
            jid = (qs.get("jurisdiction") or [settings.get("jurisdiction") or DEFAULT_JURISDICTION])[0]
            self._json(topics_for(jid))
            return
        if path == "/api/filing":
            settings = load_settings(self.data_dir)
            jid = (qs.get("jurisdiction") or [settings.get("jurisdiction") or DEFAULT_JURISDICTION])[0]
            self._json(filing_templates(jid))
            return
        if path == "/api/tools":
            self._json({"available": tools_availability(), "panels": list(tools_availability())})
            return
        if path == "/api/chain.jsonl":
            p = store.path
            text = p.read_text(encoding="utf-8") if p.is_file() else ""
            self._send(200, text.encode("utf-8"), "application/x-ndjson; charset=utf-8")
            return
        self._json({"error": "not found"}, 404)

    def _api_post(self, path: str, body: dict[str, Any]) -> None:
        state = self._state()
        store: ForgeStore = state["store"]
        store.reload()
        lock: SessionLock = state["lock"]

        if path == "/api/settings":
            saved = save_settings(self.data_dir, **body)
            selected = get_jurisdiction(saved.get("jurisdiction"))
            self._json(
                {
                    **saved,
                    "jurisdiction_name": selected["name"],
                    "legal": legal_reference(selected["id"]),
                    "disclaimer": NOT_LEGAL_PROOF,
                }
            )
            return
        if path == "/api/lock/set":
            lock.set_passphrase(str(body.get("passphrase") or ""))
            self._json(lock.status())
            return
        if path == "/api/lock/unlock":
            ok = lock.unlock(str(body.get("passphrase") or ""))
            self._json({**lock.status(), "ok": ok}, 200 if ok else 401)
            return
        if path == "/api/lock/clear":
            lock.clear(str(body.get("passphrase") or ""))
            self._json(lock.status())
            return
        if path == "/api/incident":
            row = store.append_incident(
                summary=str(body.get("summary") or ""),
                evidence=str(body.get("evidence") or ""),
                child_impact=str(body.get("child_impact") or ""),
                confidence=float(body.get("confidence") if body.get("confidence") is not None else 1.0),
                timestamp=body.get("timestamp"),
                file_sha256=body.get("file_sha256"),
                file_name=body.get("file_name"),
            )
            self._json({"receipt": row, "verify": _verify_dict(store)})
            return
        if path == "/api/journal":
            row = store.append_journal(
                summary=str(body.get("summary") or ""),
                evidence=str(body.get("evidence") or ""),
                child_impact=str(body.get("child_impact") or ""),
                confidence=float(body.get("confidence") if body.get("confidence") is not None else 1.0),
                timestamp=body.get("timestamp"),
                file_sha256=body.get("file_sha256"),
                file_name=body.get("file_name"),
                private_note=body.get("private_note"),
            )
            self._json({"receipt": row, "verify": _verify_dict(store)})
            return
        if path == "/api/forensics/hash":
            digest, name = _hash_from_body(body)
            impact = str(body.get("child_impact") or "Hash of a local file retained for later re-verification.")
            row = store.append_forensics(
                summary=str(body.get("summary") or f"SHA-256 {name}"),
                file_sha256=digest,
                file_name=name,
                child_impact=impact,
            )
            self._json(
                {
                    "sha256": digest,
                    "file_name": name,
                    "receipt": row,
                    "plain": SAVED_PLAIN,
                    "hash": row.get("hash"),
                    "disclaimer": NOT_LEGAL_PROOF,
                    "not_legal_proof": True,
                }
            )
            return
        if path == "/api/forensics/verify":
            expected = str(body.get("expected") or body.get("file_sha256") or "")
            if body.get("content_b64"):
                data = base64.b64decode(body["content_b64"])
                result = reverify_bytes(data, expected)
            elif body.get("path"):
                result = reverify_path(body["path"], expected)
            else:
                raise ValueError("content_b64 or path required")
            self._json(result)
            return
        if path == "/api/verify":
            text = str(body.get("jsonl") or "")
            if not text and store.path.is_file():
                text = store.path.read_text(encoding="utf-8")
            self._json(verify_jsonl(text))
            return
        if path == "/api/filing/export":
            fmt = str(body.get("format") or "txt").lower()
            if not body.get("jurisdiction") and not body.get("jurisdiction_id"):
                body = dict(body)
                body["jurisdiction"] = load_settings(self.data_dir).get("jurisdiction")
            content = render_html(body) if fmt == "html" else render_txt(body)
            export_dir = self.data_dir / "exports"
            export_dir.mkdir(parents=True, exist_ok=True)
            ext = "html" if fmt == "html" else "txt"
            dest = export_dir / f"filing-export.{ext}"
            dest.write_text(content, encoding="utf-8")
            self._json({"path": str(dest), "format": ext, "content": content, "disclaimer": NOT_LEGAL_ADVICE})
            return
        if path == "/api/receipt/export":
            digest = str(body.get("hash") or body.get("id") or "").strip()
            if digest:
                row = store.get_by_hash(digest)
                if row is None:
                    raise PlainError("No receipt with that hash on this computer.")
                text_out = dump_receipt(row)
                dest = self.data_dir / "exports"
                dest.mkdir(parents=True, exist_ok=True)
                out = dest / f"{row['hash']}.json"
                out.write_text(text_out, encoding="utf-8")
                self._json(
                    {
                        "path": str(out),
                        "filename": out.name,
                        "content": text_out,
                        "receipt": row,
                        "plain": "Copied this receipt into a file you can keep.",
                        "disclaimer": NOT_LEGAL_PROOF,
                    }
                )
                return
            rows = store.records()
            if not rows:
                raise PlainError("There is no receipt to export yet. Add a file or try a sample first.")
            text_out = dump_bundle(rows) if len(rows) > 1 else dump_receipt(rows[-1])
            dest = self.data_dir / "exports"
            dest.mkdir(parents=True, exist_ok=True)
            name = "receipts.json" if len(rows) > 1 else f"{rows[-1]['hash']}.json"
            out = dest / name
            out.write_text(text_out, encoding="utf-8")
            self._json(
                {
                    "path": str(out),
                    "filename": name,
                    "content": text_out,
                    "count": len(rows),
                    "plain": "Copied your receipt(s) into a file you can keep.",
                    "disclaimer": NOT_LEGAL_PROOF,
                }
            )
            return
        if path == "/api/receipt/import":
            raw_text = str(body.get("json") or body.get("text") or "")
            if not raw_text.strip():
                raise PlainError("Paste a receipt file to import.")
            payload = parse_payload(raw_text)
            checked = verify_payload(payload)
            if not checked.get("ok"):
                self._json({**checked, "imported": False}, 400)
                return
            imported = []
            for rec in payload["receipts"]:
                row = store.append_import(rec)
                imported.append(row)
            last = imported[-1]
            self._json(
                {
                    "ok": True,
                    "verdict": "PASS",
                    "plain": "Imported a receipt. The hash matches. A receipt is not legal proof.",
                    "disclaimer": NOT_LEGAL_PROOF,
                    "receipt": last,
                    "imported": imported,
                    "count": len(imported),
                    "verify": checked,
                }
            )
            return
        if path == "/api/demo":
            sample_path = write_sample(self.data_dir)
            digest = sample_sha256()
            row = store.append_forensics(
                summary="sample demo file",
                file_sha256=digest,
                file_name=SAMPLE_NAME,
                child_impact="Sample only so you can see a receipt. A receipt is not legal proof.",
            )
            self._json(
                {
                    "sha256": digest,
                    "file_name": SAMPLE_NAME,
                    "path": str(sample_path),
                    "receipt": row,
                    "plain": SAVED_PLAIN,
                    "hash": row.get("hash"),
                    "disclaimer": NOT_LEGAL_PROOF,
                    "not_legal_proof": True,
                    "sample": True,
                }
            )
            return
        if path.startswith("/api/tools/"):
            name = path.rsplit("/", 1)[-1]
            self._json(tools_run(name, body))
            return
        self._json({"error": "not found"}, 404)


def _hash_from_body(body: dict[str, Any]) -> tuple[str, str]:
    if body.get("content_b64"):
        try:
            data = base64.b64decode(body["content_b64"], validate=False)
        except Exception as exc:  # noqa: BLE001
            raise PlainError("That file could not be read. Try another file.") from exc
        if len(data) > MAX_FILE_BYTES:
            raise PlainError(TOO_BIG)
        name = str(body.get("file_name") or "upload.bin")
        return sha256_bytes(data), name
    if body.get("path"):
        path = str(body["path"])
        p = Path(path)
        if p.is_file() and p.stat().st_size > MAX_FILE_BYTES:
            raise PlainError(TOO_BIG)
        return sha256_path(path), os.path.basename(path)
    raise PlainError("Pick a file first.")


def _plain_for(row: dict[str, Any]) -> str:
    name = row.get("file_name")
    if name:
        return f"{SAVED_PLAIN} ({name})"
    return SAVED_PLAIN


def _verify_dict(store: ForgeStore) -> dict[str, Any]:
    if store.path.is_file():
        text = store.path.read_text(encoding="utf-8")
    else:
        text = ""
    return verify_jsonl(text)


def make_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_dir: str | Path | None = None,
) -> ThreadingHTTPServer:
    if host not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("ForgeReceipts binds 127.0.0.1 only")
    directory = resolve_data_dir(data_dir)
    httpd = ThreadingHTTPServer((host, port), ForgeHandler)
    httpd.forge_data_dir = directory  # type: ignore[attr-defined]
    return httpd


def serve(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    data_dir: str | Path | None = None,
    *,
    fallback: bool = False,
) -> None:
    requested_port = port
    httpd, _bound = bind_with_fallback(
        lambda h, p: make_server(h, p, data_dir), host, port, fallback
    )
    bound_host, bound_port = httpd.server_address[:2]
    if int(bound_port) != int(requested_port):
        print(
            f"Port {requested_port} is already in use (by ForgeReceipts or another local app); "
            f"using port {bound_port} instead.",
            flush=True,
        )
    print(f"Open http://{bound_host}:{bound_port}/", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()
