#!/usr/bin/env python3
"""Check SEO configuration locally and the public canonical URLs with GET only.

The Googlebot-UA probe is a synthetic request, NOT a verified Googlebot crawl.
No affiliate links are followed, JavaScript is not run, and no indexing is requested.
"""
import argparse
import concurrent.futures
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

BASE = "https://odekake-navi.sjzyvky96m.workers.dev"
ROOT = pathlib.Path(__file__).resolve().parents[1]
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
AGENTS = {
    "monitor": "OdekakeNaviSEOAudit/1.0",
    "synthetic-googlebot-ua": "Googlebot/2.1 (+http://www.google.com/bot.html)",
}

class Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.canonicals = []
        self.meta = {}
        self.links = []
        self.ids = set()
        self.title = ""
        self.in_title = False
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if attrs.get("id"):
            self.ids.add(attrs["id"])
        if tag == "link" and "canonical" in attrs.get("rel", "").lower().split():
            self.canonicals.append(attrs.get("href", ""))
        if tag == "meta" and attrs.get("name"):
            self.meta.setdefault(attrs["name"].lower(), []).append(attrs.get("content", ""))
        if tag == "a" and attrs.get("href") and "nofollow" not in attrs.get("rel", "").lower().split():
            self.links.append(attrs["href"])
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data

def urls_from_xml(text):
    tree = ET.fromstring(text)
    urls = [n.text.strip() for n in tree.findall("s:url/s:loc", NS) if n.text]
    if not urls or len(urls) != len(set(urls)):
        raise ValueError("Empty sitemap or duplicated loc")
    for url in urls:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "https" or parts.netloc != urllib.parse.urlsplit(BASE).netloc or parts.query or parts.fragment:
            raise ValueError(f"Unexpected sitemap URL: {url}")
    return urls

def noindex(value):
    return bool(re.search(r"\b(?:noindex|none)\b", value, re.I))

def inspect_html(url, doc):
    issues = []
    if doc.canonicals != [url]:
        issues.append(f"canonical={doc.canonicals!r}")
    if not doc.title.strip():
        issues.append("missing title")
    if not any(v.strip() for v in doc.meta.get("description", [])):
        issues.append("missing description")
    if any(noindex(v) for key in ("robots", "googlebot") for v in doc.meta.get(key, [])):
        issues.append("meta robots noindex")
    return issues

def robots_issues(text, urls):
    robot = urllib.robotparser.RobotFileParser()
    robot.parse(text.splitlines())
    issues = []
    if BASE + "/sitemap.xml" not in (robot.site_maps() or []):
        issues.append("robots.txt does not declare canonical sitemap")
    for url in urls:
        if not robot.can_fetch("Googlebot", url):
            issues.append("robots blocks Googlebot: " + url)
    return issues

def local_check():
    urls = urls_from_xml((ROOT / "sitemap.xml").read_text(encoding="utf-8"))
    docs = {}
    errors = robots_issues((ROOT / "robots.txt").read_text(encoding="utf-8"), urls)
    try:
        if (ROOT / "favicon.ico").read_bytes()[:4] != b"\x00\x00\x01\x00":
            errors.append("Invalid favicon.ico file")
    except OSError as exc:
        errors.append(f"Missing favicon.ico: {exc}")
    if "url('./assets/category${" in (ROOT / "index.html").read_text(encoding="utf-8"):
        errors.append("Unresolved template URL in category background; use literal known asset URLs")
    for url in urls:
        path = urllib.parse.urlsplit(url).path
        file = ROOT / ("index.html" if path == "/" else path.lstrip("/") + ".html")
        try:
            doc = Document(file.read_text(encoding="utf-8"))
            docs[url] = doc
            errors.extend(f"{url}: {e}" for e in inspect_html(url, doc))
        except Exception as exc:
            errors.append(f"{url}: {exc}")
    seen = set()
    todo = [BASE + "/"]
    while todo:
        url = todo.pop()
        if url in seen or url not in docs:
            continue
        seen.add(url)
        for href in docs[url].links:
            resolved, _ = urllib.parse.urldefrag(urllib.parse.urljoin(url, href))
            if resolved in docs and resolved not in seen:
                todo.append(resolved)
    for url in sorted(set(urls) - seen):
        errors.append("No crawlable path from homepage: " + url)
    for url, doc in docs.items():
        if "/spot-" in url and "related-spots" not in doc.ids:
            errors.append("Missing related-spots section: " + url)
    print(f"Static: {len(docs)}/{len(urls)} HTML pages, {len(seen)}/{len(urls)} reachable from homepage; {len(errors)} issues")
    for issue in errors:
        print("FAIL", issue)
    return urls, errors

class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith(BASE + "/"):
            raise ValueError(f"Unexpected cross-origin redirect: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def fetch(url, ua):
    request = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    opener = urllib.request.build_opener(SameOriginRedirect())
    with opener.open(request, timeout=12) as response:
        data = response.read(2_000_001)
        if len(data) > 2_000_000:
            raise ValueError("Unexpected response size above 2 MB")
        return (response.status, response.geturl(), response.headers, data.decode("utf-8"))

def live_page(url, label, ua):
    try:
        status, final, headers, body = fetch(url, ua)
        content_type = headers.get("Content-Type", "")
        x_robots = headers.get("X-Robots-Tag", "")
        issues = []
        if status != 200:
            issues.append(f"HTTP {status}")
        if final != url:
            issues.append(f"redirect to {final}")
        if "text/html" not in content_type.lower():
            issues.append(f"Content-Type {content_type}")
        if noindex(x_robots):
            issues.append(f"X-Robots-Tag {x_robots}")
        issues.extend(inspect_html(url, Document(body)))
        return label, url, status, x_robots, issues
    except urllib.error.HTTPError as exc:
        return label, url, exc.code, exc.headers.get("X-Robots-Tag", ""), [f"HTTP {exc.code}"]
    except Exception as exc:
        return label, url, None, "", [f"{type(exc).__name__}: {exc}"]

def live_check(expected):
    errors = []
    for path in ("/robots.txt", "/sitemap.xml"):
        url = BASE + path
        try:
            status, final, headers, body = fetch(url, AGENTS["monitor"])
            if status != 200 or final != url:
                errors.append(f"{path}: HTTP {status}, final {final}")
            if path == "/robots.txt":
                errors.extend(robots_issues(body, expected))
            else:
                actual = urls_from_xml(body)
                if set(actual) != set(expected):
                    errors.append(f"Sitemap differs from repo: expected {len(expected)}, actual {len(actual)}")
                print(f"Live sitemap: {len(actual)} URLs")
        except Exception as exc:
            errors.append(f"{path}: {type(exc).__name__}: {exc}")
    for label, ua in AGENTS.items():
        try:
            icon_url = BASE + "/favicon.ico"
            request = urllib.request.Request(icon_url, headers={"User-Agent": ua, "Accept": "*/*"})
            opener = urllib.request.build_opener(SameOriginRedirect())
            with opener.open(request, timeout=12) as response:
                if response.status != 200 or response.geturl() != icon_url or response.read(4) != b"\x00\x00\x01\x00":
                    errors.append(f"{label}: favicon.ico missing or not a valid ICO response")
                else:
                    print(f"OK {label} favicon.ico HTTP=200")
        except Exception as exc:
            errors.append(f"{label}: favicon.ico: {type(exc).__name__}: {exc}")
    jobs = [(url, label, ua) for label, ua in AGENTS.items() for url in expected]
    count_ok = {label: 0 for label in AGENTS}
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(live_page, *job) for job in jobs]
        for fut in concurrent.futures.as_completed(futures):
            label, url, status, header, issues = fut.result()
            print(f"{'FAIL' if issues else 'OK'} {label} HTTP={status} x-robots={header!r} {url}" + (" :: " + "; ".join(issues) if issues else ""))
            if issues:
                errors.append(f"{label}: {url}: {'; '.join(issues)}")
            else:
                count_ok[label] += 1
    print(f"Live normal: {count_ok['monitor']}/{len(expected)}, synthetic Googlebot UA: {count_ok['synthetic-googlebot-ua']}/{len(expected)}")
    print("Synthetic Googlebot-UA results do not prove actual Googlebot reachability or indexing.")
    for issue in errors:
        print("FAIL", issue)
    return errors

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    urls, errors = local_check()
    if args.live:
        errors += live_check(urls)
    return 1 if errors else 0

if __name__ == "__main__":
    sys.exit(main())
