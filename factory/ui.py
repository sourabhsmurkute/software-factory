"""Optional local web UI (stdlib only): live status, gates, tasks, answer questions, submit change requests."""
import html
import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="refresh" content="5">
<title>Software factory</title><style>body{{font:14px system-ui;max-width:900px;margin:2em auto;padding:0 1em}}
pre{{background:#f4f4f4;padding:1em;overflow:auto}}textarea{{width:100%;height:5em}}td{{padding:2px 8px}}</style></head>
<body><h1>Software factory</h1><p><b>{stage}</b> &middot; {status} &middot; branch <code>{branch}</code></p>
<p>{detail}</p><p>LLM: {llm}</p>{questions}<h2>Tasks</h2><table>{tasks}</table><h2>Gates</h2><pre>{gates}</pre>
<h2>Change request</h2><form method="post" action="/cr"><textarea name="text"></textarea><button>Submit</button></form>
</body></html>"""
QUESTIONS = """<h2>Questions for you</h2><ol>{items}</ol><form method="post" action="/answer">
<textarea name="text" placeholder="Your answers"></textarea><button>Send answers</button></form>"""


def start(port: int, inbox: Path, get_status) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            s, e = get_status(), html.escape
            qs = QUESTIONS.format(items="".join(f"<li>{e(q)}</li>" for q in s["questions"])) if s["questions"] else ""
            rows = "".join("<tr>" + "".join(f"<td>{e(str(c))}</td>" for c in t) + "</tr>" for t in s["tasks"])
            body = PAGE.format(stage=e(s["stage"]), status=e(s["status"]), branch=e(s["branch"]), detail=e(str(s["detail"])),
                               llm=e(json.dumps(s["llm"])), questions=qs, tasks=rows, gates=e(s["gates"]))
            self._reply(200, body.encode())

        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            text = form.get("text", [""])[0].strip()
            if text and self.path == "/cr":
                (inbox / f"cr-ui-{datetime.now():%H%M%S}.md").write_text(text, encoding="utf-8")
            elif text and self.path == "/answer":
                (inbox / "answers.txt").write_text(text, encoding="utf-8")
            self.send_response(303)
            self.send_header("Location", "/")
            self.end_headers()

        def _reply(self, code, body):
            self.send_response(code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"UI: http://127.0.0.1:{port}")
