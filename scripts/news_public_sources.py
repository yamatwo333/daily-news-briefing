"""Collect recent editorial leads and brief, attributable evidence from public pages."""
import concurrent.futures
import html
from html.parser import HTMLParser
from http.client import HTTPException, IncompleteRead
import json
import re
import time
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

# Both the feed and its article hosts are fixed here. Jobs accept no user URLs.
FEEDS = (
    ("NHK", "https://news.web.nhk/n-data/conf/na/rss/cat0.xml", ("www.nhk.or.jp", "news.web.nhk", "news.web.nhk.or.jp", "www3.nhk.or.jp", "newsweb.nhk.jp")),
    ("朝日新聞", "https://www.asahi.com/rss/asahi/newsheadlines.rdf", ("www.asahi.com",)),
    ("Impress Watch", "https://www.watch.impress.co.jp/data/rss/1.0/ipw/feed.rdf", ("www.watch.impress.co.jp",)),
    ("FNN", "https://www.fnn.jp/list/feed/rss", ("www.fnn.jp",)),
    ("nippon.com", "https://www.nippon.com/list/feed/rss_ja", ("www.nippon.com",)),
    ("BBC", "https://feeds.bbci.co.uk/news/world/rss.xml", ("www.bbc.com", "www.bbc.co.uk")),
    ("The Guardian", "https://www.theguardian.com/world/rss", ("www.theguardian.com",)),
    ("Al Jazeera", "https://www.aljazeera.com/xml/rss/all.xml", ("www.aljazeera.com",)),
    ("Ars Technica", "https://feeds.arstechnica.com/arstechnica/index", ("arstechnica.com",)),
    ("ケータイ Watch", "https://k-tai.watch.impress.co.jp/data/rss/1.0/ktw/feed.rdf", ("k-tai.watch.impress.co.jp",)),
)
AGENT = "DailyNewsBriefing/1.0"
NOW = datetime.now(timezone.utc)
SPACE = re.compile(r"\s+")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never follow arbitrary feed/article redirects to a different destination.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def public_url(url, hosts):
    p = urlsplit(url)
    return p.scheme == "https" and p.netloc in hosts and not p.fragment


class Reader:
    def __init__(self):
        self.robots = {}
        self.last = {}
        self.opener = urllib.request.build_opener(NoRedirect())

    def raw(self, url, limit):
        req = urllib.request.Request(url, headers={"User-Agent": AGENT})
        with self.opener.open(req, timeout=8) as response:
            # Bounded reads may return a short body without raising IncompleteRead.
            expected = response.length
            data = response.read(limit + 1)
            if len(data) > limit:
                raise ValueError("size limit")
            if expected is not None and len(data) < expected:
                raise IncompleteRead(data, expected - len(data))
            return data, response.headers.get_content_charset()

    def get(self, url):
        host = urlsplit(url).netloc
        if host not in self.robots:
            rules = urllib.robotparser.RobotFileParser()
            try:
                data, _ = self.raw("https://" + host + "/robots.txt", 512000)
                rules.parse(data.decode("utf-8", "replace").splitlines())
            except urllib.error.HTTPError as exc:
                if exc.code not in (404, 410):
                    raise
                rules.parse([])
            self.robots[host] = rules
        rules = self.robots[host]
        if not rules.can_fetch(AGENT, url):
            raise ValueError("robots restriction")
        delay = max(0.6, rules.crawl_delay(AGENT) or 0)
        if delay > 10:
            raise ValueError("crawl delay too long")
        time.sleep(max(0, self.last.get(host, 0) + delay - time.monotonic()))
        self.last[host] = time.monotonic()
        return self.raw(url, 3200000)


def local(tag):
    return tag.rsplit("}", 1)[-1]


def items(data):
    for item in ET.fromstring(data).iter():
        if local(item.tag) not in ("item", "entry"):
            continue
        fields = {local(e.tag): (e.text or e.get("href") or "").strip() for e in item}
        stamp = fields.get("pubDate") or fields.get("date") or fields.get("published") or fields.get("updated")
        if not stamp:
            continue
        try:
            when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        except ValueError:
            try:
                when = parsedate_to_datetime(stamp)
            except (ValueError, TypeError):
                continue
        if when.tzinfo and NOW - timedelta(hours=48) <= when <= NOW:
            yield fields.get("title", ""), fields.get("link", ""), when.isoformat()


class Paragraphs(HTMLParser):
    def __init__(self, host):
        super().__init__()
        self.host = host
        self.stack = []
        self.parts = []
        self.paragraphs = []
        self.pdepth = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}:
            return
        marker = " ".join(str(v or "") for k, v in attrs if k in {"class", "id", "itemprop", "data-component"})
        article = tag == "article" or re.search(r"article[Bb]ody|article[-_]body|article[-_]text|articleMain|news_txt|article-main|entry-content", marker)
        if self.host == "news.web.nhk" and tag == "p" and "_1i1d7sh2" in marker.split():
            article = True
        self.stack.append((tag, bool(article)))
        if tag == "p" and any(active for _, active in self.stack) and not any(t in {"aside", "nav", "footer", "figure", "header", "script", "style"} for t, _ in self.stack):
            self.parts = []
            self.pdepth = len(self.stack)

    def handle_data(self, data):
        if self.pdepth:
            self.parts.append(data)

    def handle_endtag(self, tag):
        index = next((i for i in range(len(self.stack)-1, -1, -1) if self.stack[i][0] == tag), None)
        if index is None:
            return
        if self.pdepth and index < self.pdepth:
            line = SPACE.sub(" ", "".join(self.parts)).strip()
            if len(line) >= 35:
                self.paragraphs.append(line)
            self.pdepth = 0
        del self.stack[index:]


def evidence(data, charset, host):
    if not charset:
        match = re.search(br'charset\s*=\s*["\']?([a-zA-Z0-9_-]+)', data[:6000], re.I)
        charset = match[1].decode() if match else "utf-8"
    raw = data.decode(charset, "replace")
    if re.search(r'"isAccessibleForFree"\s*:\s*"?(?:false|0)|この記事は有料記事|ここから先は有料', raw, re.I):
        return ""
    parser = Paragraphs(host)
    parser.feed(raw)
    lines = [s for s in parser.paragraphs if not re.search(r"cookies|sign up|subscribe|ログイン|通知を受け|会員登録|メールマガジン", s, re.I)]
    if not lines:
        return ""
    first = lines[0]
    if re.search("[ぁ-ヿ一-鿿]", first):
        return first[:100]
    return " ".join(first.split()[:25])[:220]


def collect(source):
    publisher, feed, hosts = source
    reader = Reader()
    output, seen = [], set()
    failed_hosts = {}
    try:
        data, _ = reader.get(feed)
        for title, url, published in items(data):
            try:
                host = urlsplit(url).hostname
            except ValueError:
                continue
            if not title or not public_url(url, hosts) or url in seen or failed_hosts.get(host, 0) >= 2:
                continue
            seen.add(url)
            row = dict(publisher=publisher, title=html.unescape(title)[:220], url=url, published_at=published)
            try:
                page, charset = reader.get(url)
                row["body_excerpt"] = evidence(page, charset, host)
            except (OSError, HTTPException, ValueError, LookupError) as exc:
                row["unavailable"] = str(exc)[:100]
                denied = getattr(exc, "code", None) in (401, 403, 429)
                failed_hosts[host] = 2 if denied else failed_hosts.get(host, 0) + 1
            output.append(row)
            if len(output) >= 10:
                break
    except (OSError, HTTPException, ValueError, ET.ParseError, LookupError) as exc:
        output.append(dict(publisher=publisher, feed_error=str(exc)[:100]))
    return output


def collect_publishers(feeds):
    # A publisher-specific parser failure must not discard other completed feeds.
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = {pool.submit(collect, feed): feed[0] for feed in feeds}
        groups = []
        for future in concurrent.futures.as_completed(futures):
            try:
                groups.append(future.result())
            except Exception as exc:
                groups.append([dict(publisher=futures[future], feed_error=type(exc).__name__)])
    return groups


def main():
    groups = collect_publishers(FEEDS)
    for group in groups:
        for item in group:
            print("NEWS_SOURCE " + json.dumps(item, ensure_ascii=False))
    verified = [r for group in groups for r in group if r.get("body_excerpt")]
    print("NEWS_SOURCE_TOTAL", len(verified), "articles with article-body evidence")
    if not verified:
        raise SystemExit("No recent verifiable article body")


if __name__ == "__main__":
    main()
