#!/usr/bin/env python3
"""Verify the EPUB bytes and the bookstore's five Markdown reading projections."""
import argparse
import hashlib
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

BOOK = Path("books/whitepaper")
BASE = "https://securatw.com/books/whitepaper"
EPUB = BOOK / "whitepaper.epub"
PAGES = {
    BOOK / "text" / f"{name}.md": BASE + suffix
    for name, suffix in (
        ("index", "/"),
        ("our-journey", "/our-journey/"),
        ("mark", "/mark/"),
        ("groundwork", "/groundwork/"),
        ("principles", "/principles/"),
    )
}
FILES = set(PAGES) | {EPUB, BOOK / "CHANGELOG.md", BOOK / "ERRATA.md",
                      Path("README.md"), Path("tools/verify_same_version.py")}
BLOCKS = {"h1": "", "h2": "## ", "h3": "### ", "p": "", "li": "- ", "blockquote": ""}
EXCLUDED = {"nav", "script", "style", "details"}
VOID = set("area base br col embed hr img input link meta param source track wbr".split())
OPF = {"c": "urn:oasis:names:tc:opendocument:xmlns:container",
       "opf": "http://www.idpf.org/2007/opf", "dc": "http://purl.org/dc/elements/1.1/"}
MAX_RESPONSE = 16 * 1024 * 1024


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def normalize(text):
    return " ".join(text.split())


@dataclass
class ReadingBlock:
    tag: str
    text: list = field(default_factory=list)


class ReadingPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.containers = 0
        self.blocks = []

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        is_main = tag == "main" and "books-page" in (dict(attrs).get("class") or "").split()
        in_main = is_main or any(item[1] for item in self.stack)
        if is_main:
            self.containers += 1
        excluded = any(item[0] in EXCLUDED for item in self.stack)
        block = ReadingBlock(tag) if in_main and tag in BLOCKS and not excluded else None
        if block is not None:
            self.blocks.append(block)
        self.stack.append((tag, in_main, block))

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index][0] == tag:
                del self.stack[index:]
                return

    def handle_startendtag(self, tag, attrs):
        if tag not in VOID:
            self.handle_starttag(tag, attrs)
            self.handle_endtag(tag)

    def handle_data(self, data):
        # BeautifulSoup get_text() omits script/style string nodes.
        if any(item[0] in {"script", "style"} for item in self.stack):
            return
        if data.strip():
            for _, _, block in self.stack:
                if block is not None:
                    block.text.append(data.strip())


def reading_projection(data):
    page = ReadingPage()
    page.feed(data.decode("utf-8"))
    page.close()
    if page.containers != 1:
        raise ValueError(f"expected one main.books-page, got {page.containers}")
    ordered = [(block.tag, " ".join(block.text)) for block in page.blocks if block.text]
    title = next((content for tag, content in ordered if tag == "h1"), "")
    if not title:
        raise ValueError("missing book page title")
    return [("# ", normalize(title))] + [
        (BLOCKS[tag], normalize(content)) for tag, content in ordered
        if tag != "h1" or content != title
    ]


def markdown_projection(data, url, live_blocks):
    source, separator, body = data.decode("utf-8").partition("\n\n")
    if not separator or source != f"<{url}>":
        raise ValueError("missing or incorrect bookstore URL wrapper")
    lines = [line for line in body.split("\n") if line.strip()]
    if len(lines) != len(live_blocks):
        raise ValueError(f"local block count {len(lines)}, live block count {len(live_blocks)}")
    local_blocks = []
    for position, (line, (prefix, live_text)) in enumerate(zip(lines, live_blocks), 1):
        if not line.startswith(prefix) or normalize(line[len(prefix):]) != live_text:
            raise ValueError(f"ordered text differs at block {position}")
        local_blocks.append(normalize(line[len(prefix):]))
    return local_blocks


def projection_hash(blocks):
    return sha256("\n".join(blocks).encode("utf-8"))


def epub_metadata(data):
    with ZipFile(io.BytesIO(data)) as archive:
        container = ElementTree.fromstring(archive.read("META-INF/container.xml"))
        rootfile = container.find("c:rootfiles/c:rootfile", OPF)
        if rootfile is None or not rootfile.get("full-path"):
            raise ValueError("missing EPUB package path")
        package = ElementTree.fromstring(archive.read(rootfile.attrib["full-path"]))
    modified = package.findtext("opf:metadata/opf:meta[@property='dcterms:modified']", namespaces=OPF)
    title = package.findtext("opf:metadata/dc:title", namespaces=OPF)
    timestamp = datetime.fromisoformat(modified or "")
    if timestamp.tzinfo is None or not title:
        raise ValueError("missing EPUB title or timezone")
    return timestamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), title


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def get_live(url, allowed_types):
    request = Request(url, headers={"Cache-Control": "no-cache", "Accept-Encoding": "identity",
                                    "User-Agent": "BookstoreVersionVerifier/1"})
    with build_opener(NoRedirect()).open(request, timeout=15) as response:
        data = response.read(MAX_RESPONSE + 1)
        content_type = response.headers.get_content_type()
        observed = datetime.now(timezone.utc).isoformat()
        headers = {key: response.headers[key] for key in (
            "Content-Type", "Date", "ETag", "Last-Modified", "Cache-Control",
            "Content-Length", "Age", "Content-Encoding",
        ) if key in response.headers}
        print(f"HTTP {url} {response.status} {observed} sha256={sha256(data)} "
              f"headers={json.dumps(headers, sort_keys=True)}")
        if response.status != 200 or content_type not in allowed_types or len(data) > MAX_RESPONSE:
            raise ValueError("unexpected status, content type or response size")
    return data


def check(root):
    failures = []

    def result(label, condition, detail=""):
        print(f"{'PASS' if condition else 'FAIL'} {label}" + (f" ({detail})" if detail else ""))
        if not condition:
            failures.append(label)

    manifest = json.loads((root / BOOK / "RELEASE.json").read_text(encoding="utf-8"))
    urls = {str(path): url for path, url in PAGES.items()}
    expected_keys = {"id", "title", "version", "preview_identity", "first_published",
                     "this_version_published", "epub_modified_utc", "live_observed_utc",
                     "epub_url", "html_urls", "sha256", "text_sha256"}
    result("manifest fields", set(manifest) == expected_keys)
    result("book ID and bookstore URLs", (
        manifest.get("id"), manifest.get("epub_url"), manifest.get("html_urls")
    ) == ("securatw-books:whitepaper", BASE + ".epub", urls))
    result("unverified publication dates", all(
        key in manifest and manifest[key] is None for key in ("first_published", "this_version_published")
    ))
    observed = datetime.fromisoformat(manifest.get("live_observed_utc", ""))
    result("observation timestamp", observed.tzinfo is not None)
    hashes = manifest["sha256"]
    text_hashes = manifest["text_sha256"]
    result("file hash coverage", set(hashes) == {str(path) for path in FILES})
    result("text hash coverage", set(text_hashes) == set(urls))
    for path in sorted(FILES - {EPUB}):
        digest = sha256((root / path).read_bytes())
        result(f"file SHA-256 {path}", hashes.get(str(path)) == digest, digest)

    live_epub = get_live(BASE + ".epub", {"application/epub+zip", "application/octet-stream"})
    digest = sha256(live_epub)
    local_epub = (root / EPUB).read_bytes()
    result("EPUB SHA-256 live/local/manifest",
           local_epub == live_epub and hashes.get(str(EPUB)) == digest, digest)
    timestamp, title = epub_metadata(live_epub)
    version = timestamp[:10].replace("-", ".") + "-" + digest[:12]
    result("EPUB title, UTC build timestamp and version", (
        manifest.get("title"), manifest.get("epub_modified_utc"), manifest.get("version")
    ) == (title, timestamp, version), version)

    verified_text = {}
    for path, url in PAGES.items():
        try:
            live = reading_projection(get_live(url, {"text/html"}))
            local = markdown_projection((root / path).read_bytes(), url, live)
            text_digest = projection_hash(local)
            verified_text[str(path)] = text_digest
            result(f"reading projection {path}", text_hashes.get(str(path)) == text_digest,
                   f"{len(local)} blocks, sha256={text_digest}")
        except (OSError, ValueError) as error:
            result(f"reading projection {path}", False, str(error))
    identity = sha256(json.dumps({"epub": digest, "text": verified_text}, sort_keys=True).encode("utf-8"))
    result("EPUB and text preview identity", len(verified_text) == len(PAGES)
           and manifest.get("preview_identity") == identity, identity)
    return bool(failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    try:
        return check(args.root)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, BadZipFile, ElementTree.ParseError) as error:
        print(f"FAIL verifier ({error})")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
