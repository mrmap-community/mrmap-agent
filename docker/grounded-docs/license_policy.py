"""License-driven excerpt hardening and publication gate for the standards corpus.

Restricted publishers (W3C, OGC) do not allow mirroring their documents or storing
derivative full-text copies in a redistributable index. Hardening rewrites each
source page to attributed short excerpts (or schema element signatures) before
scraping; the gate re-validates an exported index against the pristine sources.
"""
import argparse
import html.parser
import json
import pathlib
import re
import sqlite3
import sys
import tarfile
import tempfile
import unicodedata

MARKER = "Excerpt only under publisher redistribution policy"
HERE = pathlib.Path(__file__).resolve().parent
MIN_WINDOW = 200  # normalized alphanumeric characters considered a substantial copy
MAX_SENTENCE = 180
MAX_FILE = 3000

POLICY = {
    "jsonapi": {"kind": "full", "publisher": "JSON:API", "license": "CC0-1.0"},
    "geojson": {"kind": "full", "publisher": "IETF", "license": "IETF Trust License"},
    "http-semantics": {"kind": "full", "publisher": "IETF", "license": "IETF Trust License"},
    "atom": {"kind": "full", "publisher": "IETF", "license": "IETF Trust License"},
    "openapi": {"kind": "attribution", "publisher": "OpenAPI Initiative", "license": "CC-BY-4.0"},
    "dcat-ap": {"kind": "attribution", "publisher": "European Commission (SemiCEU)", "license": "CC-BY-4.0"},
    "dcat": {"kind": "excerpt", "publisher": "W3C", "license": "W3C Document License",
             "status": "W3C Recommendation 22 August 2024"},
    "xml-schema": {"kind": "excerpt", "publisher": "W3C", "license": "W3C Document License",
                   "status": "W3C Recommendation 05 April 2012"},
    "xml-namespaces": {"kind": "excerpt", "publisher": "W3C", "license": "W3C Document License",
                       "status": "W3C Recommendation 08 December 2009"},
    "ogc-wms": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-wfs": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-csw": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-filter": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-api-features": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-api-records": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-ows-context": {"kind": "excerpt", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-wfs-schema": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-wms-schema": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-filter-schema": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-gml-schema": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "ogc-ows-schema": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "dcat-ap-de": {"kind": "attribution", "publisher": "Informationstechnikzentrum Bund (BIS)", "license": "CC-BY-4.0"},
    "geodcat-ap": {"kind": "attribution", "publisher": "European Commission (SEMICeu)", "license": "CC-BY-4.0"},
    "iso-19139-citation": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
    "iso-19139-identification": {"kind": "signatures", "publisher": "Open Geospatial Consortium", "license": "OGC document license"},
}


class Stripper(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head"}
    BLOCK = {"p", "div", "li", "tr", "br", "section", "article", "table", "ul", "ol", "pre"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip = 0
        self.heading = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.heading = int(tag[1])
            self.parts.append("\n" + "#" * int(tag[1]) + " ")

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self.heading = 0
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(" " * self.heading + data)


def html_to_text(raw):
    stripper = Stripper()
    stripper.feed(raw)
    lines = []
    for line in "".join(stripper.parts).splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n\n".join(lines)


def plain(text, suffix=""):
    if suffix in (".html", ".htm"):
        return html_to_text(text)
    return text


def normalize(text):
    text = unicodedata.normalize("NFKC", text).lower()
    return "".join(character for character in text if character.isalnum())


def windows(normalized, size=MIN_WINDOW, step=25):
    for start in range(0, max(0, len(normalized) - size + 1), step):
        yield normalized[start:start + size]


def header(entry, name, version, url):
    lines = [f"# {name} {version} — short excerpts, not the complete document"
             if entry["kind"] in ("excerpt", "signatures")
             else f"# {name} {version}",
             f"Publisher: {entry['publisher']} | License: {entry['license']}"]
    if entry.get("status"):
        lines.append(f"Document status: {entry['status']}")
    lines.append(f"Source: {url}")
    if entry["kind"] in ("excerpt", "signatures"):
        lines.append(f"{MARKER} — complete document at: {url}")
    return "\n".join(lines)


def clip(sentence):
    return sentence[:MAX_SENTENCE].rstrip() + ("…" if len(sentence) > MAX_SENTENCE else "")


def sentence_spans(text):
    spans = []
    for match in re.finditer(r"[^.!?;\n]+(?:[.!?;][^.!?;\n]*)*", text):
        segment = match.group(0).strip()
        if segment:
            spans.append([match.start(), match.end(), segment])
    return spans


def excerpt_text(text, terms):
    spans = sentence_spans(text)
    headings = [i for i, (_, _, segment) in enumerate(spans) if segment.startswith("#")][:40]
    selected = set(headings)
    for term in terms:
        pattern = re.compile(re.escape(term), re.I)
        hits = [i for i, (_, _, segment) in enumerate(spans) if pattern.search(segment) and i not in headings][:3]
        selected.update(hits)
    if len(selected - set(headings)) < 8:
        selected.update(range(min(12, len(spans))))
    # Truncate each excerpt and re-anchor its end offset; a truncated span only covers its prefix.
    items = []
    for i in sorted(selected):
        start, end, segment = spans[i]
        body = (clip(segment[:110], ) if i in set(headings) else clip(segment))
        items.append([start, start + len(body), body])
    # Adjacent verbatim fragments would merge (punctuation and whitespace are invisible
    # when normalized), so insert a visible marker between them to break any run.
    lines, total, previous_end = [], 0, None
    for start, _, body in items:
        entry = body
        if previous_end is not None and normalize(text[previous_end:start]) == "":
            entry = "[excerpt] " + entry
        if total + len(entry) > MAX_FILE:
            break
        lines.append(entry)
        total += len(entry)
        previous_end = start + len(body)
    return "\n\n".join(lines)


def signature_text(raw):
    # XML namespace URIs, not lexical prefixes or attribute quoting, identify XSD.
    import xml.etree.ElementTree as ET

    root = ET.fromstring(raw)
    namespace = "{http://www.w3.org/2001/XMLSchema}"
    entries, seen = [], set()
    for node in root.iter():
        if not node.tag.startswith(namespace):
            continue
        tag = node.tag[len(namespace):]
        if tag not in ("element", "complexType", "simpleType", "attribute"):
            continue
        name = node.get("name") or node.get("ref")
        if not name or (tag, name) in seen:
            continue
        seen.add((tag, name))
        words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
        words = re.sub(r"[_:-]+", " ", words)
        line = f"- {tag} {name}"
        if words != name:
            line += f" ({words})"
        if node.get("type"):
            line += f"; type: {node.get('type')}"
        entries.append(line)
    if not entries:
        raise ValueError("No XSD declarations found")
    return "\n".join(entries)


def terms_for(standards, name, version):
    terms = set()
    for line in pathlib.Path(standards).read_text().splitlines():
        fields = line.split("|")
        if len(fields) >= 5 and fields[0] == name and fields[1] == version:
            for token in re.findall(r"[A-Za-z][A-Za-z0-9:_-]{2,}", fields[3] + " " + fields[4]):
                terms.add(token)
    return sorted(terms)


def harden(dest, name, version, standards, url):
    dest = pathlib.Path(dest)
    standards = pathlib.Path(standards) if standards else HERE / "standards.txt"
    entry = POLICY.get(name)
    if entry is None or entry["kind"] == "full":
        return 0
    terms = terms_for(standards, name, version)
    blocks = [header(entry, name, version, url)]
    if entry["kind"] == "attribution":
        import html

        attribution = f"Publisher: {entry['publisher']} | License: {entry['license']}"
        block = f"{attribution} | Source: {url}"
        changed = 0
        for path in sorted(dest.rglob("*")):
            if not path.is_file():
                continue
            raw = path.read_text(errors="replace")
            if attribution in raw:
                continue
            if path.suffix.lower() in (".html", ".htm"):
                notice = "<p>" + html.escape(block) + "</p>"
                match = re.search(r"<body\b[^>]*>", raw, re.I)
                if not match:
                    raise ValueError(f"Missing HTML body: {path}")
                raw = raw[:match.end()] + notice + raw[match.end():]
            else:
                raw = block + "\n\n" + raw
            path.write_text(raw)
            changed += 1
        return changed
    changed = 0
    for path in sorted(dest.rglob("*")):
        if not path.is_file() or path.name == "provenance.md":
            continue
        raw = path.read_text(errors="replace")
        if entry["kind"] == "signatures":
            body = blocks[0] + "\n\nSchema element signatures (names and short annotations):\n\n" + signature_text(raw)
        else:
            body = blocks[0] + "\n\n" + excerpt_text(plain(raw, path.suffix), terms)
        target = path
        if path.suffix in (".html", ".htm"):
            target = path.with_suffix(".md")
            path.unlink()
        target.write_text(body)
        changed += 1
    return changed


def original_text(standards_dir, name, version):
    companion = pathlib.Path(standards_dir) / f"{name}-{version}.txt"
    if companion.is_file():
        return companion.read_text(errors="replace")
    source = pathlib.Path(standards_dir) / f"{name}-{version}"
    if not source.is_file():
        return None
    return plain(source.read_text(errors="replace"), source.suffix if source.suffix != ".pdf" else "")


def gate(export, standards_dir, standards):
    export = pathlib.Path(export)
    with tempfile.TemporaryDirectory() as tmp:
        root = pathlib.Path(tmp)
        with tarfile.open(export / "index.tar.gz") as archive:
            archive.extractall(root)
        database = next(root.rglob("documents.db"), None)
        if database is None:
            print("Gate failure: documents.db missing from index")
            return 1
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        failures = 0
        names = [row[0] for row in connection.execute("select name from libraries")]
        for name in names:
            entry = POLICY.get(name)
            if entry is None or entry["kind"] == "full":
                continue
            version_row = connection.execute(
                "select v.name, v.source_url from versions v join libraries l on l.id=v.library_id where l.name=?",
                (name,)).fetchone()
            if not version_row:
                continue
            version = version_row[0]
            rows = connection.execute(
                "select p.id, p.url, d.content from documents d join pages p on p.id=d.page_id "
                "join versions v on v.id=p.version_id join libraries l on l.id=v.library_id where l.name=?"
                " order by p.id, d.sort_order", (name,)).fetchall()
            chunks = [row[2] for row in rows]
            if not chunks:
                print(f"Gate failure: no chunks for restricted library {name}")
                failures += 1
                continue
            pages = {}
            for page_id, url, content in rows:
                if url.endswith("/provenance.md"):
                    continue
                pages.setdefault(page_id, (url, False))
                marker = (f"Publisher: {entry['publisher']} | License: {entry['license']}"
                          if entry["kind"] == "attribution" else MARKER)
                if marker in content:
                    pages[page_id] = (url, True)
            missing = [url for url, ok in pages.values() if not ok]
            ok_library = True
            if missing:
                print(f"Gate failure: {name}: {len(missing)}/{len(pages)} pages lack the attribution header, e.g. {missing[:3]}")
                failures += 1
                ok_library = False
            if entry["kind"] in ("excerpt", "signatures"):
                source = original_text(standards_dir, name, version)
                if source is None:
                    print(f"Gate failure: missing pristine source for {name} {version}")
                    failures += 1
                    continue
                needle = set(windows(normalize(source)))
                for chunk in chunks:
                    normalized = normalize(chunk)
                    for window in windows(normalized):
                        if window in needle:
                            print(f"Gate failure: {name}: verbatim span >= {MIN_WINDOW} chars stored: {window[:80]}…")
                            failures += 1
                            ok_library = False
                            break
                    else:
                        continue
                    break
            if ok_library:
                print(f"Gate ok: {name} ({len(chunks)} chunks on {len(pages)} pages, all attributed)")
        connection.close()
    return 1 if failures else 0


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["classify", "harden", "gate"])
    parser.add_argument("rest", nargs="*")
    args = parser.parse_args(argv)
    if args.command == "classify":
        print(json.dumps(POLICY, indent=2))
        return 0
    if args.command == "harden":
        dest, name, version, url = args.rest[:4]
        standards = args.rest[4] if len(args.rest) > 4 else None
        print(f"Hardened {harden(dest, name, version, standards, url)} files for {name} {version}")
        return 0
    export, standards_dir, standards = args.rest
    return gate(export, standards_dir, standards)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
