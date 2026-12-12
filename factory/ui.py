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
<p><b>Now:</b> {now}</p><p>LLM: {llm}</p>{questions}<h2>Tasks</h2><table>{tasks}</table><h2>Gates</h2><pre>{gates}</pre>
<h2>Change request</h2><form method="post" action="/cr"><textarea name="text"></textarea><button>Submit</button></form>
</body></html>"""
QUESTIONS = """<h2>Questions for you</h2><ol>{items}</ol><form method="post" action="/answer">
<textarea name="text" placeholder="Your answers"></textarea><button>Send answers</button></form>"""


def start(port: int, inbox: Path, get_status) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            try:
                self._reply(200, self._page().encode())
            except Exception as ex:  # never let the page break the factory
                self._reply(500, f"<pre>UI error: {html.escape(repr(ex))}</pre>".encode())

        def _page(self) -> str:
            s, e = get_status(), html.escape
            qs = QUESTIONS.format(items="".join(f"<li>{e(q)}</li>" for q in s["questions"])) if s["questions"] else ""
            rows = "".join("<tr>" + "".join(f"<td>{e(str(c))}</td>" for c in t) + "</tr>" for t in s["tasks"])
            body = PAGE.format(stage=e(s["stage"]), status=e(s["status"]), branch=e(s["branch"]), now=e(str(s.get("now", ""))),
                               llm=e(json.dumps(s["llm"])), questions=qs, tasks=rows, gates=e(s["gates"]))
            return body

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

    for p in range(port, port + 20):  # some ports are reserved by Windows: try the next ones
        try:
            server = ThreadingHTTPServer(("127.0.0.1", p), Handler)
            break
        except OSError:
            continue
    else:
        print(f"UI: no free port in {port}-{port + 19}; carrying on without the UI")
        return
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"\n*** UI: http://127.0.0.1:{p} ***\n", flush=True)
