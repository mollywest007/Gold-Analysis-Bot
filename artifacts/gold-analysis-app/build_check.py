from html.parser import HTMLParser
from pathlib import Path


ROOT = Path(__file__).resolve().parent
HTML_PATH = ROOT / "public" / "index.html"


class PageCheck(HTMLParser):
    title = ""
    has_heading = False
    has_telegram_link = False
    in_title = False

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "title":
            self.in_title = True
        elif tag == "h1":
            self.has_heading = True
        elif tag == "a" and attributes.get("href") == "https://web.telegram.org/":
            self.has_telegram_link = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data.strip()


def main() -> None:
    html = HTML_PATH.read_text(encoding="utf-8")
    page = PageCheck()
    page.feed(html)
    compile(
        (ROOT / "preview_server.py").read_text(encoding="utf-8"),
        str(ROOT / "preview_server.py"),
        "exec",
    )
    if not page.title or not page.has_heading or not page.has_telegram_link:
        raise SystemExit("Static app page is missing its title, heading, or Telegram link.")
    print("Static app page and Python preview server passed build checks.")


if __name__ == "__main__":
    main()
