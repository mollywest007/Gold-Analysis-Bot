from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path


PUBLIC_DIR = Path(__file__).resolve().parent / "public"


def main() -> None:
    port = int(os.environ.get("PORT", "5173"))
    handler = partial(SimpleHTTPRequestHandler, directory=str(PUBLIC_DIR))
    with ThreadingHTTPServer(("0.0.0.0", port), handler) as server:
        print(f"Informational preview listening on port {port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
