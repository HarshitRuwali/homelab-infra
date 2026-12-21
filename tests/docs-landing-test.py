#!/usr/bin/env python3
"""Checks for the public docs landing page (docs-landing/index.html).

Run from anywhere: python3 -I tests/docs-landing-test.py
Prints one "ok:" line on success, or every problem found and exits 1.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "docs-landing" / "index.html"
WORKFLOW = ROOT / ".github" / "workflows" / "deploy-docs.yml"
STATUSES = ["shipped", "in-progress", "next", "later"]

problems = []


def bad(msg):
    problems.append(msg)


def site_dir(url):
    """Return <dir> for a relative '<dir>/' docs URL, else None."""
    m = re.fullmatch(r"([A-Za-z0-9._-]+)/", url)
    return m.group(1) if m else None


def check_model(html):
    blocks = re.findall(
        r'<script\s+type="application/json"\s+id="homelab-model"\s*>(.*?)</script>', html, re.S
    )
    if len(blocks) != 1:
        bad(f"expected exactly one homelab-model JSON block, found {len(blocks)}")
        return None
    try:
        return json.loads(blocks[0])
    except ValueError as e:
        bad(f"homelab-model is not valid JSON: {e}")
        return None


def check_integrity(model):
    modules = model.get("modules", {})
    nodes = model.get("nodes", [])
    ids = [n.get("id") for n in nodes]
    for i in sorted({i for i in ids if ids.count(i) > 1}):
        bad(f"duplicate node id: {i}")
    idset = set(ids)
    parent = {n["id"]: n.get("parent") for n in nodes if "id" in n}
    for n in nodes:
        p = n.get("parent")
        if p is not None and p not in idset:
            bad(f"node {n.get('id')}: parent {p!r} is not a node id")
        if n.get("module") is not None and n["module"] not in modules:
            bad(f"node {n.get('id')}: module {n['module']!r} is not in modules")
    for start in parent:
        seen, cur = set(), start
        while cur is not None and cur in parent:
            if cur in seen:
                bad(f"parent cycle through node {start}")
                break
            seen.add(cur)
            cur = parent[cur]
    flow_types = model.get("flowTypes", {})
    for t, ft in flow_types.items():
        if ft.get("module") is not None and ft["module"] not in modules:
            bad(f"flowType {t}: module {ft['module']!r} is not in modules")
    for f in model.get("flows", []):
        desc = f"flow {f.get('from')} -> {f.get('to')}"
        for end in ("from", "to"):
            if f.get(end) not in idset:
                bad(f"{desc}: {end} {f.get(end)!r} is not a node id")
        if f.get("type") not in flow_types:
            bad(f"{desc}: type {f.get('type')!r} is not in flowTypes")
    seen_status = set()
    for r in model.get("roadmap", []):
        if r.get("status") not in STATUSES:
            bad(f"roadmap {r.get('title')!r}: status {r.get('status')!r} not in {STATUSES}")
        seen_status.add(r.get("status"))
        if r.get("module") is not None and r["module"] not in modules:
            bad(f"roadmap {r.get('title')!r}: module {r['module']!r} is not in modules")
    for s in STATUSES:
        if s not in seen_status:
            bad(f"roadmap has no item with status {s!r}")


def built_dirs():
    """Docs sites that deploy-docs.yml builds: -f <dir>/mkdocs.yml in mkdocs build lines."""
    text = WORKFLOW.read_text()
    found = set()
    for line in text.splitlines():
        if "mkdocs build" in line:
            found.update(re.findall(r"-f\s+([A-Za-z0-9._-]+)/mkdocs\.yml", line))
    return found


def check_links(model, html):
    for key, url in model.get("modules", {}).items():
        d = site_dir(url)
        if d is None:
            bad(f"modules.{key}: {url!r} is not of the form '<dir>/'")
        elif not (ROOT / d / "mkdocs.yml").is_file():
            bad(f"modules.{key}: {d}/mkdocs.yml does not exist")
    card_dirs = set()
    for href in re.findall(r'<a\s+class="card"\s+href="([^"]*)"', html):
        d = site_dir(href)
        if d is None:
            bad(f"module card href {href!r} is not of the form '<dir>/'")
            continue
        card_dirs.add(d)
        if not (ROOT / d / "mkdocs.yml").is_file():
            bad(f"module card {href!r}: {d}/mkdocs.yml does not exist")
    if not card_dirs:
        bad("no a.card module cards found")
    built = {d for d in built_dirs() if (ROOT / d / "mkdocs.yml").is_file()}
    for d in sorted(built - card_dirs):
        bad(f"docs site {d}/ is built by deploy-docs.yml but has no module card")
    for d in sorted(card_dirs - built):
        bad(f"module card {d}/ is not built by deploy-docs.yml")
    if not built_dirs():
        bad("found no 'mkdocs build ... -f <dir>/mkdocs.yml' lines in deploy-docs.yml")


def check_public_safety(html):
    for m in re.finditer(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", html):
        bad(f"IPv4 address in page: {m.group(0)}")
    if "ts.net" in html:
        bad("tailnet domain (ts.net) in page")
    for m in re.finditer(r"\b[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}\b", html):
        bad(f"MAC address in page: {m.group(0)}")
    if "\u2014" in html:
        bad("em dash character in page")
    if "&" "mdash;" in html:
        bad("em dash HTML entity in page")


def check_self_contained(html):
    if re.search(r"<script\b[^>]*\bsrc\s*=", html, re.I):
        bad("<script src=...> found: the page must be self-contained")
    if re.search(r"<link\b[^>]*\brel\s*=\s*[\"']?stylesheet", html, re.I):
        bad('<link rel="stylesheet"> found: the page must be self-contained')
    for m in re.finditer(r"\bsrc\s*=\s*[\"']?\s*https?://[^\s\"'>]*", html, re.I):
        bad(f"external URL in a src attribute: {m.group(0)}")
    if re.search(r"@import", html):
        bad("@import found in CSS")


def check_ids(html):
    # A duplicate id makes getElementById return the wrong element: the map
    # once measured its section heading instead of the <svg> and drew at 5%.
    ids = re.findall(r"\bid\s*=\s*\"([^\"]+)\"", html)
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        bad(f'id "{dup}" is used {ids.count(dup)} times')
    for name in sorted(set(re.findall(r"(?:\$|getElementById)\(\s*'([^']+)'\s*\)", html))):
        if name not in ids:
            bad(f'script looks up id "{name}", which no element has')


def main():
    if not PAGE.is_file():
        print(f"FAIL: {PAGE} does not exist")
        return 1
    html = PAGE.read_text(encoding="utf-8")
    model = check_model(html)
    if model is not None:
        check_integrity(model)
        check_links(model, html)
    check_public_safety(html)
    check_self_contained(html)
    check_ids(html)
    if problems:
        print(f"FAIL: {len(problems)} problem(s) in docs-landing/index.html")
        for p in problems:
            print(f"  - {p}")
        return 1
    print(
        f"ok: docs landing page model, links, public safety and self-containment "
        f"({len(model['nodes'])} nodes, {len(model['flows'])} flows, "
        f"{len(model['roadmap'])} roadmap items)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
