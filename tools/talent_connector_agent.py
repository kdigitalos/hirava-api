"""Hirava talent connector agent — runs inside the client's network, next to their résumé store.

Hirava's "REST API" talent source talks to this agent, so the client never opens their file share or database to
Hirava directly and never uploads their résumé collection. The agent:
  * answers   GET /candidates?skills=React,TypeScript&limit=200   with the résumés that mention any of the skills
  * serves    GET /candidates/<id>/document                       one résumé file, on demand
  * requires  the X-API-Key header on every request (constant-time comparison)
  * reads only PDF, Word (.docx) and text files under the folder it was started with; it never writes anything

Run (Python 3.10+; pypdf and python-docx are optional and add PDF/Word text extraction):

    set HIRAVA_AGENT_KEY=<a long random key>          (Windows)   export HIRAVA_AGENT_KEY=...   (Linux/macOS)
    python talent_connector_agent.py --folder D:\\Resumes --port 8443 --cert agent.crt --key agent.key

Expose it to Hirava over HTTPS only (the certificate options above, or behind the client's reverse proxy / API
gateway with an IP allow-list for Hirava). In Hirava: Talent sources → Connect a source → "Any ATS or API" →
choose the "Hirava connector agent" preset, enter the agent's https address and the same key.
"""
import argparse
import hmac
import json
import os
import re
import ssl
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

DOC_TYPES = (".pdf", ".docx", ".txt")
MAX_BYTES = 10 * 1024 * 1024
MAX_TEXT = 20000


def text_of(path: Path) -> str:
    data = path.read_bytes()[:MAX_BYTES]
    lower = path.name.lower()
    try:
        if lower.endswith(".txt"):
            return data.decode("utf-8", errors="ignore")[:MAX_TEXT]
        if lower.endswith(".pdf"):
            from pypdf import PdfReader
            reader = PdfReader(BytesIO(data))
            return "" if reader.is_encrypted else "\n".join((p.extract_text() or "") for p in reader.pages[:30])[:MAX_TEXT]
        if lower.endswith(".docx"):
            from docx import Document
            return "\n".join(p.text for p in Document(BytesIO(data)).paragraphs)[:MAX_TEXT]
    except Exception:
        return ""
    return ""


class FolderStore:
    """Résumé files under one folder. IDs are paths relative to that folder; nothing outside it can be read."""

    def __init__(self, folder: str, max_files: int = 5000):
        self.root = Path(folder).resolve()
        if not self.root.is_dir():
            raise SystemExit(f"Folder not found: {self.root}")
        self.max_files = max_files

    def files(self):
        count = 0
        for path in self.root.rglob("*"):
            if path.is_file() and path.suffix.lower() in DOC_TYPES and path.stat().st_size <= MAX_BYTES:
                yield path
                count += 1
                if count >= self.max_files:
                    return

    def search(self, skills, limit):
        patterns = [re.compile(r"(?<![A-Za-z0-9])" + re.escape(s) + r"(?![A-Za-z0-9])", re.I) for s in skills if s]
        out = []
        for path in self.files():
            text = text_of(path)
            if patterns and not any(p.search(text) for p in patterns):
                continue
            stamp = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
            out.append({"id": path.relative_to(self.root).as_posix(), "file_name": path.name, "resume_text": text, "updated_at": stamp})
            if len(out) >= limit:
                break
        return out

    def document(self, ref):
        path = (self.root / ref).resolve()
        if self.root not in path.parents or not path.is_file() or path.suffix.lower() not in DOC_TYPES:
            raise KeyError(ref)
        return path.read_bytes()[:MAX_BYTES], path.name


def authorized(headers, key):
    given = headers.get("X-API-Key") or headers.get("x-api-key") or ""
    return bool(key) and hmac.compare_digest(given.encode(), key.encode())


def handler(store, key):
    types = {".pdf": "application/pdf", ".txt": "text/plain",
             ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}

    class Handler(BaseHTTPRequestHandler):
        server_version = "HiravaAgent/1.0"

        def send(self, status, body=b"", kind="application/json", extra=None):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (extra or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 (http.server naming)
            if not authorized(self.headers, key):
                return self.send(401, b'{"error":"unauthorized"}')
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path == "/candidates":
                skills = [s.strip() for s in (query.get("skills", [""])[0]).split(",") if s.strip()][:20]
                try:
                    limit = max(1, min(int(query.get("limit", ["200"])[0]), 1000))
                except ValueError:
                    limit = 200
                return self.send(200, json.dumps({"candidates": store.search(skills, limit)}).encode())
            match = re.fullmatch(r"/candidates/(.+)/document", url.path)
            if match:
                try:
                    content, name = store.document(unquote(match[1]))
                except KeyError:
                    return self.send(404, b'{"error":"not found"}')
                safe = re.sub(r"[^\w.-]", "_", name)[:150]
                return self.send(200, content, types.get(Path(name).suffix.lower(), "application/octet-stream"),
                                 {"Content-Disposition": f'attachment; filename="{safe}"'})
            return self.send(404, b'{"error":"not found"}')

        def log_message(self, fmt, *args):  # access log without query strings (skills are not personal data, but keep it short)
            print(f"{self.address_string()} {self.command} {urlsplit(self.path).path} -> {args[1] if len(args) > 1 else ''}")

    return Handler


def main():
    parser = argparse.ArgumentParser(description="Hirava talent connector agent")
    parser.add_argument("--folder", required=True, help="Folder holding the résumé files (read-only)")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--cert", help="TLS certificate (PEM). Required unless --insecure-http is given for local testing")
    parser.add_argument("--key", help="TLS private key (PEM)")
    parser.add_argument("--insecure-http", action="store_true", help="Serve plain HTTP (testing on one machine only)")
    args = parser.parse_args()
    api_key = os.environ.get("HIRAVA_AGENT_KEY", "")
    if len(api_key) < 24:
        raise SystemExit("Set HIRAVA_AGENT_KEY to a random key of at least 24 characters.")
    server = ThreadingHTTPServer((args.host, args.port), handler(FolderStore(args.folder), api_key))
    if not args.insecure_http:
        if not (args.cert and args.key):
            raise SystemExit("Give --cert and --key to serve HTTPS (Hirava only connects over HTTPS).")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(args.cert, args.key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    print(f"Hirava connector agent serving {args.folder} on {'http' if args.insecure_http else 'https'}://{args.host}:{args.port}")
    server.serve_forever()


if __name__ == "__main__":
    main()
