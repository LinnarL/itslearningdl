# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "beautifulsoup4", "lxml"]
# ///
"""Fetch everything the Go downloader can't save: links, pages, plans, announcements,
assignments, quizzes, discussions and Google Drive files.

Uses the login saved by `./itslearningdl -sso`. Raw answers are cached in library/.cache,
so an interrupted run continues where it stopped. library_build.py turns them into the library.
"""
import html, json, re, sys, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urljoin

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / "library/.cache"
RAW, FILES = CACHE / "raw", CACHE / "files"
TOKEN = ROOT / ".itslearning-token.json"
UA = "com.itslearning.itslearningintapp 3.7.1 (HONOR BLN-L21 / Android 9)"
DOWNLOAD = "https://resource.itslearning.com/Proxy/DownloadRedirect.ashx"
errors = []


class Client:
    def __init__(self):
        self.saved = json.loads(TOKEN.read_text())
        self.base = self.saved["instance"]
        self.lock = threading.Lock()
        self.expires = 0
        self.web = requests.Session()
        self.web.headers["User-Agent"] = UA
        self.web.mount("https://", requests.adapters.HTTPAdapter(pool_maxsize=16, max_retries=3))
        self.web.get(self.sso(self.base + "/main.aspx"), timeout=60)

    def token(self):
        with self.lock:
            if time.time() > self.expires:
                r = requests.post(self.base + "/restapi/oauth2/token", timeout=60, headers={"User-Agent": UA}, data={
                    "grant_type": "refresh_token", "refresh_token": self.saved["refresh_token"],
                    "client_id": "10ae9d30-1853-48ff-81cb-47b58a325685"})
                t = r.json()
                if "access_token" not in t:
                    sys.exit("Saved login expired. Run ./itslearningdl -sso once, then try again.")
                self.saved["refresh_token"] = t.get("refresh_token") or self.saved["refresh_token"]
                TOKEN.write_text(json.dumps(self.saved))
                self.access, self.expires = t["access_token"], time.time() + t.get("expires_in", 600) * 0.7
            return self.access

    def sso(self, url):
        return self.api("/restapi/personal/sso/url/v1", url=url)["Url"]

    def api(self, path, **params):
        r = requests.get(self.base + path, params={"access_token": self.token(), **params},
                         headers={"User-Agent": UA}, timeout=90)
        r.raise_for_status()
        return r.json()

    def get(self, url, **kw):
        r = self.web.get(urljoin(self.base, url), timeout=90, **kw)
        r.raise_for_status()
        return r


def cached(name, fn):
    """Return the cached JSON for name, or compute it with up to three attempts."""
    p = RAW / f"{name}.json"
    if p.exists():
        return json.loads(p.read_text())
    for attempt in range(3):
        try:
            data = fn()
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False))
            tmp.rename(p)
            return data
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:160]}"
            time.sleep(2 * attempt)
    errors.append((name, re.sub(r"(?i)((?:token|session|ticket)[^=]*)=[^&\s]*", r"\1=…", err)))


def paged(c, path, **params):
    out, page = [], 0
    while True:
        try:
            d = c.api(path, PageIndex=page, PageSize=100, **params)
        except requests.HTTPError as e:
            if e.response.status_code == 403:  # the course has this section switched off
                return out
            raise
        d = {k.lower(): v for k, v in d.items()}
        out += d["entityarray"]
        page += 1
        if not d["entityarray"] or len(out) >= d.get("total", 0):
            return out


def save(name, r):
    """Stream a response to the file cache and return where it went."""
    r.raise_for_status()
    cd = r.headers.get("Content-Disposition", "")
    m = re.search(r"filename\*=UTF-8''([^;]+)", cd)
    if m:
        fname = requests.utils.unquote(m[1])
    else:
        m = re.search(r'filename="?([^";]+)', cd)
        fname = m[1].encode("latin1", "replace").decode("utf8", "replace") if m else ""
    p = FILES / name
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    n = 0
    with open(tmp, "wb") as f:
        for chunk in r.iter_content(1 << 20):
            f.write(chunk)
            n += len(chunk)
    want = r.headers.get("Content-Length")
    if want and not r.headers.get("Content-Encoding") and int(want) != n:
        raise IOError(f"incomplete: {n} of {want} bytes")
    tmp.rename(p)
    return {"path": str(p.relative_to(CACHE)), "name": fname, "type": r.headers.get("Content-Type", ""), "size": n}


def catalog(c):
    rows = []

    def walk(course, path, items):
        for r in items:
            rows.append({"course": course, "path": path, "res": r})
            if r["ElementType"] == "Folder":
                sub = c.api(f"/restapi/personal/courses/{course}/folders/{r['ElementId']}/resources/v1", pageIndex=0, pageSize=9999)
                walk(course, path + [r["Title"]], sub["Resources"]["EntityArray"])

    for co in cached("courses", lambda: c.api("/restapi/personal/courses/v2", pageIndex=0, pageSize=9999, filter=0)["EntityArray"]):
        top = c.api(f"/restapi/personal/courses/{co['CourseId']}/resources/v1", pageIndex=0, pageSize=9999)
        walk(co["CourseId"], [], top["Resources"]["EntityArray"])
    return rows


def plan_only(c, rows):
    """Items teachers attached to a plan without putting them in a resource folder."""
    seen, out = {x["res"]["ElementId"] for x in rows}, []

    def add(course, path, r):
        if r["ElementId"] in seen:
            return
        seen.add(r["ElementId"])
        out.append({"course": course, "path": path, "res": r, "plan_only": True})
        if r["ElementType"] == "Folder":
            sub = c.api(f"/restapi/personal/courses/{course}/folders/{r['ElementId']}/resources/v1", pageIndex=0, pageSize=9999)
            for s in sub["Resources"]["EntityArray"]:
                add(course, path + [r["Title"]], s)

    for co in cached("courses", list):
        for p in cached(f"plans-{co['CourseId']}", list) or []:
            for e in p["elements"]:
                add(co["CourseId"], ["Plans", p["title"]], {
                    "Title": e["title"], "ElementId": e["id"], "ElementType": e["type"],
                    "LearningToolId": e["learningToolId"] or 0, "ContentUrl": c.base + e["url"]})
    return out


def google_file(url):
    """Download a link-shared Google file; private ones answer with a login page."""
    m = re.search(r"docs\.google\.com/(document|presentation|spreadsheets)/d/([\w-]+)", url)
    if m:
        fmt = {"document": "docx", "presentation": "pptx", "spreadsheets": "xlsx"}[m[1]]
        tail = f"export/{fmt}" if m[1] == "presentation" else f"export?format={fmt}"
        return f"https://docs.google.com/{m[1]}/d/{m[2]}/{tail}"
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?.*id=)([\w-]+)", url)
    return m and f"https://drive.usercontent.google.com/download?id={m[1]}&export=download&confirm=t"


def fetch_google(name, url):
    r = requests.get(google_file(url), stream=True, timeout=120)
    if "text/html" in r.headers.get("Content-Type", ""):
        return None
    return save(name, r)


def fetch_tool(c, r):
    """A learning tool: open its page, then the iframe holding the real content."""
    page = c.get(r["ContentUrl"])
    m = re.search(r'<iframe[^>]*\bsrc="([^"]+)"', page.text)
    if not m:
        return {"html": page.text, "url": page.url}
    inner = c.get(html.unescape(m[1]))
    d = {"html": inner.text, "url": inner.url}
    eid = r["ElementId"]
    ids = {k: re.search(rf"[?&]{k}=(\d+)", inner.url) for k in ("LearningObjectId", "LearningObjectInstanceId")}
    ids = {k: v[1] for k, v in ids.items() if v}
    if r["LearningToolId"] in (5009, 5015, 5016, 5017):
        d["html"] = ""
        d["file"] = save(f"{eid}", c.get(DOWNLOAD, params=ids, stream=True))
    elif r["LearningToolId"] == 5022:
        soup = BeautifulSoup(inner.text, "lxml")
        frame = soup.find("iframe")
        g = requests.get(urljoin(inner.url, frame["src"]), timeout=90, allow_redirects=False) if frame else None
        target = (g.headers.get("Location") if g is not None else None) or ""
        if not google_file(target) and frame:
            target = c.get(urljoin(inner.url, frame["src"])).url
        d["google"] = target
        if google_file(target):
            d["file"] = fetch_google(f"{eid}", target)
    elif r["LearningToolId"] == 5006:
        # Attached instructions and the student's own hand-ins
        d["files"] = []
        dec = json.JSONDecoder()
        for i, m in enumerate(re.finditer(r"\.initialize\((?=\[\{\"Name\")", inner.text)):
            template = re.findall(r'"DownloadEndpointUrl":"([^"]+)"', inner.text[:m.start()])[-1].replace("\\u0026", "&")
            for k, f in enumerate(dec.raw_decode(inner.text[m.end():])[0]):
                item = {"name": f["Name"], "own": "AnswerId=0&" not in template}
                try:
                    u = template.replace("{fileRepoId}", quote(f["Metadata"]["signedFileRepoId"], safe=""))
                    item["file"] = save(f"{eid}-{i}-{k}", c.get(urljoin(inner.url, u), stream=True))
                except Exception as e:
                    item["error"] = type(e).__name__
                    errors.append((f"{eid} {f['Name']}", item["error"]))
                d["files"].append(item)
    return d


def fetch_page(c, r):
    d = c.get(f"/restapi/personal/pages/{r['ElementId']}/v1").json()
    for b in d["contentBlocks"]:
        for i, img in enumerate(BeautifulSoup(b.get("processedText") or "", "lxml").select('img[src*="itslearning.com"]')):
            b.setdefault("images", {})[img["src"]] = save(f"img-{b['contentBlockId']}-{i}", c.get(img["src"], stream=True))
        for f in b.get("files") or []:
            f["saved"] = save(f"{r['ElementId']}-{f['fileId']}", c.get(f["url"], stream=True))
    return d


def fetch_weblink(c, r):
    t = c.get(r["ContentUrl"]).text
    i = t.index("window.ViewWebLinkViewModel")
    d = json.JSONDecoder().raw_decode(t[t.index("{", i):])[0]
    out = {"url": d["launchUrl"]}
    if re.search(r"//[^/]*itslearning\.com/data/", out["url"]):
        out["file"] = save(str(r["ElementId"]), c.get(out["url"], stream=True))
    return out


def quiz_answers(c, eid):
    """Questions and answers of attempts that are already handed in. Never starts a new attempt."""
    seen = cached(f"el-{eid}", dict).get("html", "")
    urls = dict.fromkeys(html.unescape(u) for u in re.findall(r'href="([^"]*ViewTestResults\.aspx[^"]*)"', seen))
    out = []
    for u in urls:
        questions = re.findall(r'href="([^"]*PreviewQuestion\.aspx[^"]*)"', c.get(u).text)
        out.append([c.get(html.unescape(q)).text for q in dict.fromkeys(questions)])
    return out


def fetch_discussion(c, r):
    t = c.get(r["ContentUrl"])
    urls = {html.unescape(u) for u in re.findall(r'href="([^"]*main_frame_disc\.aspx\?[^"]*)"', t.text)}
    threads = {}
    for u in urls:
        post = re.search(r"PostID=(\d+)", u)[1]
        if post not in threads:
            page = c.get(u)
            frames = [html.unescape(f) for f in re.findall(r'<i?frame[^>]*src="([^"]+)"', page.text)]
            threads[post] = [page.text] + [c.get(urljoin(page.url, f)).text for f in frames if "discussion" in f.lower() or "read" in f.lower() or "thread" in f.lower()]
    return {"html": t.text, "url": t.url, "threads": threads}


def bulletin_attachments(c, course):
    """Files and items attached to announcements; only the course page shows them."""
    bulletins = cached(f"bulletins-{course}", list) or []
    if not any(b["HasResources"] or b["AttachedImages"] for b in bulletins):
        return []
    out, seen = [], set()
    text = c.get(f"/Course/Course.aspx?CourseId={course}").text
    m = re.search(r'"InitialPageData":(\{[^}]*\})', text)
    nxt = json.loads(m[1]) if m else {}
    while True:
        for li in BeautifulSoup(text, "lxml").select("[data-bulletin-id]"):
            bid = int(li["data-bulletin-id"])
            for a in li.select('a[href*="RedirectToFile"], a[href*="ElementID="], a[href*="ElementId="]'):
                item = {"bulletin": bid, "url": urljoin(c.base, a["href"]), "title": a.get_text(" ", strip=True)}
                if (bid, item["url"]) in seen:
                    continue
                seen.add((bid, item["url"]))
                m = re.search(r"lightBulletinFileId=(\d+)", item["url"])
                if m:
                    item["file"] = save(f"bulletin-{m[1]}", c.get(item["url"], stream=True))
                out.append(item)
        if not nxt.get("NeedToShowMore"):
            return out
        text = c.get("/Bulletins/Page", headers={"X-Requested-With": "XMLHttpRequest"}, params={
            "courseId": course, "displayMode": 0, "boundaryLightBulletinId": nxt["BoundaryLightBulletinId"],
            "boundaryLightBulletinActiveFromTicks": nxt["BoundaryLightBulletinActiveFromTicks"]}).text
        m = re.search(r'data-pagedata="([^"]*)"', text)
        nxt = json.loads(html.unescape(m[1])) if m else {}


def existing(row, titles):
    """The file the Go downloader saved for this item, if the name can't be mistaken for another's."""
    clean = lambda s: re.sub(r'[<>:"/\\|?*]', "_", re.sub(r"^\s*?/\s*", "", s))
    folder = ROOT / "out" / "/".join(clean(p) for p in row["path"])
    name = clean(row["path"] and row["res"]["Title"] or row["res"]["Title"])
    if sum(t == name or t.startswith(name + ".") for t in titles) != 1:
        return None
    if not folder.is_dir():
        return None
    hits = [p for p in folder.iterdir() if p.is_file() and (p.name == name or p.name.startswith(name + "."))]
    return hits[0] if len(hits) == 1 else None


def main():
    RAW.mkdir(parents=True, exist_ok=True)
    FILES.mkdir(parents=True, exist_ok=True)
    c = Client()
    rows = cached("catalog", lambda: catalog(c))
    courses = {x["CourseId"]: x["Title"] for x in cached("courses", list)}
    with ThreadPoolExecutor(6) as pool:
        list(pool.map(lambda co: cached(f"plans-{co}", lambda: paged(c, f"/restapi/personal/course/{co}/plans/all/v1")), courses))
    rows = rows + (cached("catalog-plans", lambda: plan_only(c, rows)) or [])
    clean = lambda s: re.sub(r'[<>:"/\\|?*]', "_", re.sub(r"^\s*?/\s*", "", s))
    siblings = {}
    for x in rows:
        siblings.setdefault((x["course"], tuple(map(clean, x["path"]))), []).append(clean(x["res"]["Title"]))

    cached("me", lambda: {k: v for k, v in c.api("/restapi/personal/person/v1").items() if k in ("FirstName", "LastName")})

    jobs = []
    for co in courses:
        jobs.append((f"bulletins-{co}", lambda co=co: paged(c, f"/restapi/personal/courses/{co}/bulletins/v1")))
        jobs.append((f"attached-{co}", lambda co=co: bulletin_attachments(c, co)))
    for x in rows:
        r, tool = x["res"], x["res"]["LearningToolId"]
        name = f"el-{r['ElementId']}"
        if r["ElementType"] == "Folder":
            continue
        if tool in (5009, 5015, 5016, 5017) and not x.get("plan_only"):
            key = (x["course"], tuple(map(clean, x["path"])))
            have = existing({"path": [courses[x["course"]], *x["path"]], "res": r}, siblings[key])
            if have:
                cached(name, lambda: {"file": {"out": str(have.relative_to(ROOT)), "name": have.name, "size": have.stat().st_size}})
                continue
        fn = {"WebLink": fetch_weblink, "Discussion": fetch_discussion}.get(r["ElementType"])
        if not fn:
            fn = fetch_page if tool == 5 else fetch_tool
        jobs.append((name, lambda fn=fn, r=r: fn(c, r)))

    for x in rows:
        if x["res"]["ElementType"] == "Test":
            eid = x["res"]["ElementId"]
            jobs.append((f"quiz-{eid}", lambda eid=eid: quiz_answers(c, eid)))
    todo = [j for j in jobs if not (RAW / f"{j[0]}.json").exists()]
    print(f"{len(rows)} catalogue entries, {len(todo)} to fetch")
    with ThreadPoolExecutor(6) as pool:
        for i, _ in enumerate(pool.map(lambda j: cached(*j), todo), 1):
            if i % 50 == 0:
                print(f"  {i}/{len(todo)}", flush=True)
    print(f"Done, {len(errors)} failed (run again to retry)")
    for e in errors:
        print("  FAILED", *e)
    (CACHE / "errors.json").write_text(json.dumps(errors, ensure_ascii=False))


if __name__ == "__main__":
    main()
