"""Browser fixture: run from the repository root after building the frontend."""
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
import json
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backend.main import initial_document

site = {"appearance": {"title": "Animation test", "kicker": "ACM", "description": ""}, "sections": [
    {"title": str(section), "visibility": "public", "width": 2, "columns": 1, "items": [
        {"name": f"Card {index}", "type": "info" if index == 2 else "link", "url": "" if index == 2 else "https://example.com",
         "content": "```cpp\nint a;\n\n  int b;\n```", "description": "Details", "icon": "link.svg"}
        for index in range(3)]} for section in range(2)]}
data = {"site": site, "revision": "1", "build": "fixture", "visit_count": 0, "stale": False}
class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory="frontend/dist", **kwargs)
    def do_GET(self):
        if self.path == "/":
            body = initial_document(Path("frontend/dist/index.html").read_text(encoding="utf-8"), data)
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        elif self.path == "/api/events":
            body = "data: " + json.dumps(data) + "\n\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
        else:
            return super().do_GET()
        self.end_headers()
        self.wfile.write(body.encode())
    def log_message(self, *args):
        pass
if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 18922), Handler).serve_forever()
