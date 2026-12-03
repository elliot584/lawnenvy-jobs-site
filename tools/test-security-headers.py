#!/usr/bin/env python3
"""The site's security headers (vercel.json), and that no page needs anything they forbid.

    $PY tools/test-security-headers.py             run the checks (the browser part needs Playwright; every outside host is blocked)
    $PY tools/test-security-headers.py --selftest  also break a temp copy six ways and confirm each is caught

Why: on 3 December 2026 the live site sent one security header (Strict-Transport-Security, which the host adds) where the app sends six. These are the ones
that cannot break a page as the site is built today:

  X-Content-Type-Options   a file is only ever read as the type the server says it is
  Referrer-Policy          another site is told the address of the site, not of the page
  X-Frame-Options          the site cannot be put inside a frame on someone else's page (older browsers)
  Permissions-Policy       no page may ask for location, camera or microphone (none does)
  Content-Security-Policy  frame-ancestors (the same as X-Frame-Options, for current browsers), base-uri, object-src and form-action only

What is NOT here, on purpose: a script-src or style-src rule. Every page has a script written into it (the menu, the forms, the calculators), so a rule that
allows only script files would stop the site working. That needs each of those scripts moved into a file of its own first.

The checks: the five headers are on every path with exactly these values; no page has a <base>, <object>, <embed>, <iframe> or a form that posts anywhere but
the site or the app; no script asks for location, camera or microphone; and, in a real browser with the headers sent, every page loads with no page error and
nothing refused by the policy, the same as without them.
"""
import functools, http.server, json, os, pathlib, re, shutil, socketserver, subprocess, sys, tempfile, threading

ROOT = pathlib.Path(os.environ.get("KEPT_HEADERS_ROOT") or pathlib.Path(__file__).resolve().parent.parent)
WANT = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "geolocation=(), camera=(), microphone=()",
    "Content-Security-Policy": "frame-ancestors 'none'; base-uri 'self'; object-src 'none'; form-action 'self' https://app.keptsoftware.com.au",
}
FORM_OK = ("", "/", "https://app.keptsoftware.com.au", "https://www.keptsoftware.com.au")


def pages(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.html") if p.relative_to(root).parts[0] not in ("tools", ".git", "node_modules"))


def scripts(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*.js") if p.relative_to(root).parts[0] not in ("tools", ".git", "node_modules"))


def site_headers(root):
    cfg = json.loads((root / "vercel.json").read_text(encoding="utf-8"))
    for block in cfg.get("headers", []):
        if block.get("source") == "/(.*)":
            return {h["key"]: h["value"] for h in block.get("headers", [])}
    return {}


def static_problems(root):
    out = []
    got = site_headers(root)
    for key, value in WANT.items():
        if got.get(key) != value:
            out.append("vercel.json: %s on every path is %r, not %r" % (key, got.get(key), value))
    for rel in pages(root):
        html = (root / rel).read_text(encoding="utf-8")
        for tag in ("base", "object", "embed", "iframe"):
            if re.search(r"<%s\b" % tag, html, re.I):
                out.append("%s: has a <%s>, which the policy forbids or was written without" % (rel, tag))
        for m in re.finditer(r"<form\b([^>]*)>", html, re.I):
            action = re.search(r"""action\s*=\s*["']([^"']*)""", m.group(1), re.I)
            target = action.group(1) if action else ""
            if not (target in FORM_OK or target.startswith("/") and not target.startswith("//") or target.startswith(FORM_OK[2] + "/") or target.startswith(FORM_OK[3] + "/")):
                out.append("%s: a form posts to %s, which form-action refuses" % (rel, target))
    for rel in pages(root) + scripts(root):
        text = (root / rel).read_text(encoding="utf-8")
        for api in ("navigator.geolocation", "getUserMedia", "mediaDevices"):
            if api in text:
                out.append("%s: uses %s, which Permissions-Policy turns off" % (rel, api))
    return out


class Handler(http.server.SimpleHTTPRequestHandler):
    extra = {}

    def end_headers(self):
        for key, value in self.extra.items():
            self.send_header(key, value)
        super().end_headers()

    def log_message(self, *a, **k):
        pass


def serve(root, extra):
    cls = type("H", (Handler,), {"extra": dict(extra)})
    httpd = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(cls, directory=str(root)))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, "http://127.0.0.1:%d/" % httpd.server_address[1]


def browse(root, extra, engines=("chromium", "webkit")):
    """Every page, in each engine: {page: [what went wrong]} with the headers in `extra` sent. Nothing leaves this computer."""
    from playwright.sync_api import sync_playwright
    httpd, base = serve(root, extra)
    found, seen = {}, 0
    with sync_playwright() as p:
        for name in engines:
            browser = getattr(p, name).launch()
            ctx = browser.new_context(viewport={"width": 390, "height": 800})
            ctx.add_init_script("window.__refused=[]; document.addEventListener('securitypolicyviolation', e => window.__refused.push(e.violatedDirective + ' ' + e.blockedURI));")
            page = ctx.new_page()
            page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base) else r.abort())
            errors = []
            page.on("pageerror", lambda e: errors.append("page error: " + str(e)[:160]))
            page.on("console", lambda m: errors.append("console: " + m.text[:160]) if m.type == "error" and ("Content Security Policy" in m.text or "Refused" in m.text or "Permissions" in m.text) else None)
            for rel in pages(root):
                del errors[:]
                page.goto(base + rel, wait_until="load")
                page.wait_for_timeout(150)
                bad = list(errors) + ["refused: " + r for r in page.evaluate("window.__refused || []")]
                seen += 1
                if bad:
                    found.setdefault("%s (%s)" % (rel, name), []).extend(bad)
            ctx.close()
            browser.close()
    httpd.shutdown()
    return found, seen


def browser_problems(root):
    try:
        import playwright  # noqa: F401
    except Exception:
        return None, 0
    plain, _ = browse(root, {})
    sent, seen = browse(root, site_headers(root))
    out = []
    for where, bad in sorted(sent.items()):
        new = [b for b in bad if b not in plain.get(where, [])]
        if new:
            out.append("%s: with the headers sent: %s" % (where, "; ".join(new[:3])))
    return out, seen


def check(root, quiet=False):
    problems = static_problems(root)
    more, seen = browser_problems(root)
    if more is None:
        if not quiet:
            print("SKIP  the browser part: Playwright is not installed")
    else:
        problems += more
    return problems, seen


BREAKS = [
    ("a header taken out", "vercel.json", '"key": "X-Frame-Options"', '"key": "X-Frame-Optionz"'),
    ("the frame rule loosened", "vercel.json", "frame-ancestors 'none'", "frame-ancestors *"),
    ("the referrer rule loosened", "vercel.json", '"value": "strict-origin-when-cross-origin"', '"value": "unsafe-url"'),
    ("a page that sets a base address elsewhere", "index.html", "<head>", '<head><base href="https://example.com/">'),
    ("a form that posts to another site", "index.html", '<form id="leadForm" class="form-card" novalidate>', '<form id="leadForm" class="form-card" novalidate action="https://example.com/take">'),
    ("a script that asks for location", "nav.js", None, "\nif (false) navigator.geolocation.getCurrentPosition(function () {});\n"),
]


def selftest():
    caught = 0
    for label, rel, old, new in BREAKS:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="kept-headers-"))
        try:
            root = tmp / "site"
            shutil.copytree(ROOT, root, ignore=shutil.ignore_patterns(".git", "videos", "node_modules"))
            target = root / rel
            text = target.read_text(encoding="utf-8")
            if old is None:
                text += new
            else:
                if text.count(old) < 1:
                    print("SELFTEST BROKEN  %s: the text to change is not in %s" % (label, rel))
                    continue
                text = text.replace(old, new, 1)
            target.write_text(text, encoding="utf-8")
            if static_problems(root):
                caught += 1
                print("CAUGHT  " + label)
            else:
                print("MISSED  " + label)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return caught == len(BREAKS)


def main():
    problems, seen = check(ROOT)
    for p in problems:
        print("FAIL  " + p)
    ok = not problems
    print(("OK" if ok else "FAIL") + ": %d pages, %d headers%s" % (len(pages(ROOT)), len(WANT), (", %d page loads in a browser with the headers sent" % seen) if seen else ""))
    if ok and "--selftest" in sys.argv:
        ok = selftest()
        print("SELFTEST " + ("OK" if ok else "FAILED"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
