# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "beautifulsoup4", "lxml", "xlsxwriter", "pypdf"]
# ///
"""Turn the material fetched by library_fetch.py into a sorted library without duplicates:

library/Overview.xlsx                        every file and link, to filter by course, topic and keyword
library/<term> - <course>/Course notes.html  pages, plans, announcements, assignment texts
library/<term> - <course>/<type>/<topic> - <title>.<ext>

Names and topics chosen by hand are in library/.cache/names.json, by file fingerprint. Files that are not in it
get a tidied version of their own name, and the topic that the other files in the same place have.

Nothing in out/ is changed. Files are copied as APFS clones, so they take no extra space on a Mac.
"""
import base64, hashlib, html, json, logging, math, mimetypes, os, re, shutil, subprocess, sys, unicodedata, warnings, zipfile
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import requests
from bs4 import BeautifulSoup
import xlsxwriter

warnings.filterwarnings("ignore", message=".*looks more like.*")

ROOT = Path(__file__).resolve().parent
LIB = ROOT / "library"
CACHE = LIB / ".cache"
RAW = CACHE / "raw"
nfc = lambda s: unicodedata.normalize("NFC", s or "")
squash = lambda s: re.sub(r"\s+", " ", nfc(s)).strip()


def load(name, default=None):
    p = RAW / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else default


# ---------------------------------------------------------------- sorting rules

TYPES = INFO, LECT, READ, SEMI, EXAM, CLIP, PAGE, MINE, STUD = (
    "1 Course info", "2 Lectures", "3 Readings", "4 Seminars and exercises", "5 Assignments and exams",
    "6 Linked videos", "7 Saved web pages", "8 My hand-ins", "9 Other students' work")
label = lambda cat: cat.split(" ", 1)[1]
CHOSEN = json.loads((CACHE / "names.json").read_text()) if (CACHE / "names.json").exists() else {"courses": {}, "files": {}}
CHOSEN_TYPE = {"info": INFO, "lecture": LECT, "reading": READ, "seminar": SEMI, "exam": EXAM, "mine": MINE, "student": STUD}

NOT_A_COURSE = re.compile(r"(?i)student ?council|studentråd|endast (för )?kursutvärdering|- evaluation")
ADMIN = [
    ("Course evaluation", r"kursvärdering|kursutvärdering|kursrapport|course evaluation|evaluation report|sammanställning av kvantitativa"),
    ("Schedule", r"schem(a|at)(\b|_|länk)|schemalänk|kursschema|\bschedule\b|time ?edit|kalenderresurs|tidsplan\b|terminsplan"),
    ("Registration or group list", r"registrering|registration|gruppindelning|grupplist|group (list|allocation|division)|studentarbetslag|\bSA\) - översikt|seminariegrupper\b|groups? and topic|arbetsgrupper|grupper, ämnen|handledare (kg|na)|examinator bedömare|groups_and_topic"),
    ("Zoom room", r"zoom[- ]?(rum|room|länk|link|möte|meeting)|e-mötestjänsten zoom"),
    ("Practical information", r"reseinfo|studielokaler|call for (interview )?participants|remote desktop|it-support|helpdesk|eduroam|mall_försättsblad"),
    ("Student welcome events", r"planering inspark"),
    ("Student services page", r"student affairs office|course page \(|course page on web|^the digital tools and services|^digital tools and services|trådlöst nätverk"),
]
ADMIN = [(why, re.compile(f"(?i){rx}")) for why, rx in ADMIN]
ADMIN_HOST = re.compile(r"(?i)kursvardering\.su\.se|vardgivarguiden|google\.\w+/maps/place|schema\.su\.se|1177\.se|timeedit\.net|survey\.su\.se|ladok\.se|serviceportalen|discord\.gg|mailto:|/it-support|blanketter|tillitsniv|assurance-level|eduroam|bokus%3B|antagning\.se|forms\.(gle|office)|doodle|facebook\.com|instagram\.com|linkedin\.com|menti(meter)?\.com")

STUDENT_WORK = re.compile(r"(?i)peer[- ]?review|manus för|manusinlämning|final seminar version|kamratgransk|inlämning (av|manus|utvecklings)|drafts?\b|"
                          r"seminariernas powerpoint|presentationerna|/ presentationer|^texter seminarium|/ texter seminarium|dramainslag|power point presentation (ng|kg)|kompletteringsuppgift|tävling|elevexempel|oral presentations retake|group \d+: introduction|poster uppgift")
RULES = [
    (INFO, r"kursplan|syllabus|studiehandledning|study guide|module description|course description|_description|kursbeskrivning|litteraturlista|reading list|literature list|"
           r"betygskriteri|grading criteria|plagiarism|plagiat|apa[- ]|harvard|oxford|referens(hantering|guide)|style ?sheet|uppsatsmall|välkommen|welcome|kursintro|course intro|momentbeskrivning|kursanvisning|delkursbeskrivning|intro exjobb|studentguide"),
    (EXAM, r"tenta\b|tentam|omtenta|exam\b|exams\b|examination|examen|hemtent|inlämning|assignment|examinationsuppgift|final paper|essay|checklist|submission"),
    (EXAM, r"exempelfrågor|concepts for exam|nationella prov|\bnp åk|delprov|bedö?m\w*anvisning"),
    (SEMI, r"\bws[ -_]?\d?\b|wksp|_ws_|övning|worksheet|instruktion|instruction|rollspel|drama|\bpm\b|sample_paper|template|analys av översiktsplan"),
    (LECT, r"\blect?\b|\bförel\b|introduktion|introduction_|^vf ?\d|quant methods|\bppt\b|föreläsning|lecture|åhörarkopi|\.pptx?$|\.key$|inspelad|recording|\.(mp4|mov|m4v|mp3|m4a)$"),
    (LECT, r"^slides\b|\.wav$"),
    (SEMI, r"\.(py|ipynb|km[lz])$"),
    (READ, r"^(?!filmer|karta|planering|kurs|geo|schema|grupp|vt|ht|lektion|exempel)[A-ZÅÄÖ][\w&,. \-]{2,45}?[ _(]+\(?(19|20)\d\d\b|läsanvisning|ordlista|\bchs?\b|excerpt|hardin|\bsna[ _]|compendium"),
    (READ, r"litteratur|literature|artikl|article|reading|kurslitt|texter|\btext\b|\(\d{4}\)|chapter|kapitel|poem|novel|short stor"),
    (SEMI, r"seminar|övning|workshop|exercise|worksheet|laboration|\blab\b|fält|field|uppgift|task|gruppuppg|excursion|exkursion|discussion|tutorial|gis"),
    (INFO, r"kursinformation|information om kursen|general (course )?(module )?(material|information)|om delkursen|allmän information|essential|organisation|overview|stödsystem"),
]
RULES = [(cat, re.compile(f"(?i){rx}")) for cat, rx in RULES]


def left_out(course, title, path, url=""):
    if NOT_A_COURSE.search(course):
        return "Student council or evaluation-only room"
    where = " / ".join([*path, title])
    for why, rx in ADMIN:
        if why == "Schedule" and re.search(r"(?i)reading|exercise|läsanvisning", title):
            continue
        if rx.search(title) or (why == "Course evaluation" and rx.search(where)) or (why == "Student welcome events" and rx.search(where)):
            return why
    if url:
        if re.search(r"zoom\.us/", url) and "/rec/" not in url:
            return "Zoom room"
        if ADMIN_HOST.search(url):
            return "Course administration link"


def category(title, path):
    where = " / ".join(path)
    if STUDENT_WORK.search(where):
        return STUD
    for text in (title, *reversed(path)):  # the closest description wins
        for cat, rx in RULES:
            if rx.search(text):
                return cat
    return READ


def course_folder(title):
    if title in chosen_course:
        return chosen_course[title]
    t = squash(title)
    m = re.search(r"-?\s*\b([HV]T)(\d\d)\s*$", t)
    term = f"20{m[2]} {m[1]}" if m else "No term"
    name = re.sub(r"-?\s*\b[HV]T\d\d\s*$", "", t)
    name = re.sub(r"^[HV]T\d\d\s+", "", name)
    name = re.sub(r"\((English [I12]+|period CD|ENGEL2)\)|^OM |^(Period AB )|\s*-\s*17576$", "", name)
    return f"{term} - {safe(name.strip(' -'))}"


def safe(name, limit=130):
    name = re.sub(r"\s*[:|]\s+", " - ", squash(name))
    name = squash(re.sub(r'[?"“”*<>#%\x00-\x1f]', "", re.sub(r"[:/\\\\|]", "-", name))).strip(". -")
    stem, ext = os.path.splitext(name)
    if len(ext) > 6 or " " in ext:
        stem, ext = name, ""
    if len(stem) > limit:
        stem = stem[:limit].rsplit(" ", 1)[0].strip(" ,-(")
    return (stem.strip() + ext.lower()) or "Untitled"


def cleaned(name):
    """A file's own name without underscores, copy numbers, inner extensions and version noise."""
    name = re.sub(r"\.\w{2,5}$", "", name) if re.search(r"(?i)\.(pdf|docx?|pptx?|xlsx?|odt|jpe?g|png|mp4|key|pages|rtf|txt|zip|html?)$", name) else name
    name = re.sub(r"(?i)\.(pdf|docx?|pptx?)\b", "", unquote(name))
    name = re.sub(r"[_+]+", " ", name)
    name = re.sub(r"\s*\((\d|kopia( \d)?|copy)\)|\b(kopia|slutversion|final version|latest)\b", "", name)
    name = squash(name).strip(" -–.,;")
    return name[:1].upper() + name[1:]

# ---------------------------------------------------------------- collecting

files, links, notes, dropped, all_links = [], [], defaultdict(list), [], []
me = load("me", {})
MY_NAME = re.compile(re.escape(nfc(me["LastName"])), re.I) if me.get("LastName") else re.compile(r"(?!)")
courses = {c["CourseId"]: squash(c["Title"]) for c in load("courses", [])}
chosen_course = {courses[int(i)]: n for i, n in CHOSEN["courses"].items() if int(i) in courses}
rows = load("catalog", []) + load("catalog-plans", [])
titles = {x["res"]["ElementId"]: x["res"]["Title"] for x in rows}
seen_plan = defaultdict(list)  # element id -> plans that mention it
for cid in courses:
    for p in load(f"plans-{cid}", []) or []:
        for e in p["elements"]:
            seen_plan[e["id"]].append(p)


def text_of(markup, sep=" "):
    return squash(BeautifulSoup(markup or "", "lxml").get_text(sep))


def plan_context(eid):
    out = []
    for p in seen_plan.get(eid, [])[:2]:
        d = text_of(p.get("description"))
        out.append(f"Plan “{squash(p['title'])}”" + (f": {d[:300]}" if d else ""))
    return " | ".join(out)


def drop(course, title, path, why, kind, url=""):
    dropped.append({"course": course, "title": squash(title), "path": path, "why": why, "kind": kind, "url": url})


def add_file(cid, title, path, saved, context="", mine=False, date="", cat=None):
    if not saved:
        return
    src = ROOT / saved["out"] if "out" in saved else CACHE / saved["path"]
    title = squash(title)
    why = None if cat else left_out(courses[cid], title, path)
    if why:
        return drop(courses[cid], title, path, why, "File")
    if not src.exists() or src.stat().st_size == 0:
        return drop(courses[cid], title, path, "Empty file on Athena", "File")
    if title.lower().endswith(".url") and (m := re.search(r"URL=(\S+)", src.read_text(errors="replace"))):
        return add_link(cid, title[:-4], m[1], path, context or title, "Link item", date)
    name, given = title, nfc(saved.get("name"))
    ext = os.path.splitext(given)[1] or real_ext(src)
    if ext and len(ext) <= 6 and not name.lower().endswith(ext.lower()):
        name += ext.lower()
    files.append({"course": cid, "title": title, "name": safe(name, 200), "path": path, "src": src, "context": context,
                  "cat": cat if cat else MINE if mine or MY_NAME.search(name) else category(name, path), "date": date})
    return files[-1]


def real_ext(p):
    head = p.open("rb").read(8)
    for sig, ext in ((b"%PDF", ".pdf"), (b"\x89PNG", ".png"), (b"\xff\xd8", ".jpg"), (b"GIF8", ".gif")):
        if head.startswith(sig):
            return ext
    if head.startswith(b"PK"):
        names = zipfile.ZipFile(p).namelist()
        return next((e for k, e in (("word/", ".docx"), ("ppt/", ".pptx"), ("xl/", ".xlsx")) if any(n.startswith(k) for n in names)), ".zip")
    return ""


def clean_url(u):
    u = (u or "").split("</")[0]
    u = re.sub(r"[\x00-\x20\x7f-\x9f\ufffe\uffff]", "", html.unescape(u or "")).rstrip(".,;)")
    try:
        q = parse_qs(urlparse(u).query)
    except ValueError:  # broken address in a document, e.g. an unmatched [
        return ""
    if "oembeditslearning.com" in u:
        u = q.get("Url", [u])[0]
    if "facebook.com/l.php" in u or "google.com/url" in u:
        u = (q.get("u") or q.get("q") or q.get("url") or [u])[0]
    if u.startswith("www."):
        u = "https://" + u
    u = re.sub(r"[?&](utm_\w+|fbclid|usp|si|feature)=[^&#]*", lambda m: "?" if m[0][0] == "?" else "", u).replace("?&", "?").rstrip("?")
    return re.sub(r"youtube(-nocookie)?\.com/embed/([\w-]{11}).*", r"youtube.com/watch?v=\2", u)


VIDEO = re.compile(r"(?i)youtu\.?be|vimeo|screen9|urplay|svtplay|filmarkivet|video\.su\.se|play\.|/rec/|ted\.com/talks|\.mp4|LtiDeepLinking|kaltura|filmriket|streamio")


def link_type(u):
    if VIDEO.search(u):
        return "Video"
    if re.search(r"(?i)poddar|podcast|sverigesradio|soundcloud|spotify", u):
        return "Audio"
    if re.search(r"(?i)\.(pdf|docx?|pptx?|xlsx?)($|\?)", u):
        return "Document"
    if re.search(r"(?i)doi\.org|jstor|tandfonline|wiley|sagepub|springer|sciencedirect|proquest|ezp\.sub|diva-portal|libris|urn\.kb|taylorfrancis|cambridge\.org/core|oxford", u):
        return "Article or book"
    return "Web page"


def add_link(cid, title, url, path, context, source, date=""):
    url = clean_url(url)
    if not re.match(r"https?://[^/\s]+\.[^/\s]+", url):
        return
    title = squash(title)
    if re.match(r"(?i)(https?://|www\.).*$|\W*(website|web ?page|link|länk\w*|here|här|this|klicka här|click here|book|books|pdf|\.?se|\d+)\W*$", title) or not title:
        title = ""
    why = left_out(courses[cid], title, path if source == "Link item" else [], url)
    if why:
        return drop(courses[cid], title or url, path, why, "Link", url)
    if urlparse(url).netloc.endswith("itslearning.com") and "LtiDeep" not in url and "/data/" not in url:
        return
    links.append({"course": cid, "title": title, "url": url, "path": path, "context": squash(context)[:600],
                  "source": source, "type": link_type(url), "date": date})


def links_in(markup, cid, path, source, date="", heading=""):
    """Every link in a piece of HTML, with the sentence or list item it stands in."""
    soup = BeautifulSoup(markup or "", "lxml")
    for t in soup.find_all(["a", "iframe"]):
        url = t.get("href") or t.get("src") or ""
        block = t.find_parent(["li", "p", "td", "div"]) or t
        around = squash(block.get_text(" "))
        if len(around) < 40:
            prev = block.find_previous(["p", "li", "h1", "h2", "h3", "h4"])
            around = squash(f"{prev.get_text(' ') if prev else ''} {around}")
        add_link(cid, t.get_text(" ", strip=True) or (heading if t.name == "iframe" else ""), url, path,
                 around or heading, source, date)


def links_in_text(text, cid, path, source, date=""):
    for m in re.finditer(r"(?:https?://|www\.)[^\s<>\"“”]+", text or ""):
        around = text[max(0, m.start() - 220):m.end() + 160]
        before = text[:m.start()].rstrip().split("\n")[-1].strip(" :-–")
        add_link(cid, before[-90:] if 3 < len(before) <= 90 else "", m[0], path, around, source, date)


def discussion_posts(d):
    out = []
    for pages in (d.get("threads") or {}).values() if isinstance(d.get("threads"), dict) else []:
        for p in pages:
            for e in BeautifulSoup(p, "lxml").select(".h-userinput, .itsl-discussion-post-text, .userinput"):
                if squash(e.get_text()):
                    out.append(str(e))
    return list(dict.fromkeys(out))


def quiz_page(eid, d, title):
    """A quiz that has been taken, as one page with every question and the answers Athena shows."""
    out = []
    for attempt in load(f"quiz-{eid}") or []:
        for page in attempt:
            q = BeautifulSoup(page, "lxml").select_one(".qti-assessmentitem")
            if not q:
                continue
            for t in q.select("tr"):
                own, right = t.find("input"), t.select_one(".correctwrong")
                if own:
                    own.replace_with("☑" if own.has_attr("checked") else "☐")
                if right:
                    right.string = "✔ right answer" if right.select_one(".correct") else ""
            out.append(tidy(str(q)))
    m = re.search(r"window\['question_with_answer_settings__[^']*'\]\s*=\s*", d.get("html") or "")
    for q in json.JSONDecoder().raw_decode(d["html"][m.end():])[0]["questions"] if m else []:
        full = q["score"] == q["scoreMax"]
        verdict = "right" if full else "wrong; Athena does not show the right one" if not q["score"] else "partly right"
        out.append(f"<h2>Question {q['orderNumber']}</h2>{tidy(q['questionText'])}<ul>" + "".join(
            f"<li>{'☑' if a['isSelected'] else '☐'} {html.escape(a['text'] or '')}{f' <b>(my answer: {verdict})</b>' if a['isSelected'] else ''}</li>"
            for a in q["interactionResults"]) + "</ul>")
    if not out:
        return None
    (CACHE / "made").mkdir(exist_ok=True)
    p = CACHE / "made" / f"quiz-{eid}.html"
    p.write_text(f'<!DOCTYPE html><html><meta charset="utf-8"><title>{html.escape(title)}</title><style>{CSS}</style><h1>{html.escape(title)}</h1>{"".join(out)}</html>')
    return {"path": f"made/{p.name}", "name": p.name}


def collect():
    for x in rows:
        r, cid = x["res"], x["course"]
        if r["ElementType"] == "Folder":
            continue
        eid, title = r["ElementId"], squash(r["Title"])
        path = [squash(p) for p in x["path"]]
        d, tool, ctx = load(f"el-{eid}"), r["LearningToolId"], plan_context(eid)
        if d is None:
            drop(courses[cid], title, path, "Could not be fetched", "Item")
        elif isinstance(d.get("file"), dict):
            add_file(cid, title, path, d["file"], ctx)
        elif quiz := quiz_page(eid, d, title):
            add_file(cid, f"Quiz - {re.sub('(?i)^quiz ?', '', title) or 'Multiple choice'} (questions and answers)", path, quiz, ctx, cat=EXAM)
        elif r["ElementType"] == "WebLink":
            add_link(cid, title, d["url"], path, ctx or " / ".join(path), "Link item")
        elif tool == 5010:
            soup = BeautifulSoup(d["html"], "lxml")
            o, a = soup.find("oembed"), soup.select_one(".file-link-link a[href]")
            url = o.get_text(strip=True) if o else a["href"] if a else ""
            body = squash(" ".join(e.get_text(" ") for e in soup.select(".h-userinput, .file-link-description")))
            add_link(cid, title, url, path, " | ".join(filter(None, [body, ctx])) or " / ".join(path), "Link item")
            if not url:
                drop(courses[cid], title, path, "Link without an address", "Link")
        elif tool == 5022:
            add_link(cid, title, d.get("google"), path, ctx or " / ".join(path), "Link item")
        elif tool == 5:
            why = left_out(courses[cid], title, path)
            body = ""
            for b in d["contentBlocks"]:
                markup = b.get("processedText") or ""
                head = " – ".join(filter(None, [title, squash(b.get("title"))]))
                if not why:
                    links_in(markup, cid, path + [title], "Page", heading=head)
                for f in b.get("files") or []:
                    add_file(cid, f["fileName"], path + [title], f.get("saved"), squash(b.get("title")))
                body += (f"<h4>{html.escape(b['title'])}</h4>" if b.get("title") else "") + tidy(markup, b.get("images"), eid)
            if why:
                drop(courses[cid], title, path, why, "Page")
            elif text_of(body) or "<img" in body:
                notes[cid].append(("Pages", title, path, body, ""))
        elif tool == 5006:
            soup = BeautifulSoup(d["html"], "lxml")
            intro = soup.find(id="ctl00_Content_IntroductionSectionContent")
            markup = str(intro) if intro else ""
            for f in d.get("files", []):
                add_file(cid, f["name"], path + [title], f.get("file"), title, mine=f["own"])
            feedback = next((s.parent.parent for s in soup.find_all(string=re.compile(r"^\s*Feedback\s*$"))), None)
            links_in(markup, cid, path + [title], "Assignment")
            if len(text_of(markup)) > 60 and not left_out(courses[cid], title, path):
                notes[cid].append(("Assignments", title, path, tidy(markup), ""))
            else:
                drop(courses[cid], title, path, "Hand-in box without instructions", "Hand-in box")
            fb = text_of(str(feedback)) if feedback else ""
            if len(fb) > 30 and any(f["own"] for f in d.get("files", [])):
                notes[cid].append(("Feedback I received", title, path, f"<p>{html.escape(fb)}</p>", ""))
        elif r["ElementType"] == "Discussion":
            posts = discussion_posts(d)
            why = left_out(courses[cid], title, path) or (None if posts else "Empty discussion")
            if why:
                drop(courses[cid], title, path, why, "Discussion")
                continue
            for p in posts:
                links_in(p, cid, path + [title], "Discussion")
                links_in_text(text_of(p), cid, path + [title], "Discussion")
            notes[cid].append(("Discussions", title, path, "<hr>".join(tidy(p) for p in posts), ""))
        else:
            soup = BeautifulSoup(d.get("html", ""), "lxml")
            for t in soup(["script", "style", "input", "button", "nav"]):
                t.extract()
            body = soup.get_text("\n", strip=True)
            why = left_out(courses[cid], title, path) or {4: "Registration or group list", 5050: "Survey", 11642: "Zoom room"}.get(tool)
            if why or len(body) < 120:
                drop(courses[cid], title, path, why or "Nothing but a title", "Activity")
            else:
                notes[cid].append(("Quizzes and activities", title, path, "<p>" + html.escape(body).replace("\n", "<br>") + "</p>", ""))

    known = {x["res"]["ElementId"] for x in rows}
    for cid in courses:
        attached = defaultdict(list)
        for a in load(f"attached-{cid}", []) or []:
            attached[a["bulletin"]].append(a)
        for b in sorted(load(f"bulletins-{cid}", []) or [], key=lambda b: b["ActiveFromDate"]):
            date, text = b["ActiveFromDate"][:10], nfc(b["Text"])
            before = len(links)
            links_in_text(text, cid, ["Announcements"], "Announcement", date)
            if b.get("EmbedUrl"):
                add_link(cid, "", b["EmbedUrl"], ["Announcements"], text, "Announcement", date)
            for a in attached[b["LightBulletinId"]]:
                if a.get("file"):
                    add_file(cid, a["title"] or a["file"]["name"], ["Announcements"], a["file"], text[:400], date=date)
            if len(links) > before or any(a.get("file") for a in attached[b["LightBulletinId"]]):
                body = html.escape(text).replace("\n", "<br>")
                body = re.sub(r"(https?://[^\s<]+)", r'<a href="\1">\1</a>', body)
                if b.get("EmbedUrl"):
                    body += f'<br><a href="{html.escape(b["EmbedUrl"])}">{html.escape(b["EmbedUrl"])}</a>'
                notes[cid].append(("Announcements with links or files", date, [], f"<p>{body}</p>", date))
        for p in load(f"plans-{cid}", []) or []:
            if NOT_A_COURSE.search(courses[cid]):
                break
            markup = p.get("description") or ""
            links_in(markup, cid, ["Plans", squash(p["title"])], "Plan")
            if p.get("isDescriptionPlainText"):
                links_in_text(nfc(markup), cid, ["Plans", squash(p["title"])], "Plan")
                markup = "<p>" + html.escape(markup).replace("\n", "<br>") + "</p>"
            used = [e for e in p["elements"] if not left_out(courses[cid], squash(e["title"]), [])]
            if text_of(markup) or used:
                notes[cid].append(("Plans", squash(p["title"]), [], tidy(markup) + ("<ul>" + "".join(
                    f'<li data-el="{e["id"]}">{html.escape(squash(e["title"]))}</li>' for e in used) + "</ul>" if used else ""), ""))
    return known


def tidy(markup, images=None, eid=None):
    """Readable HTML that works offline: no scripts, pictures stored inside the page."""
    soup = BeautifulSoup(markup or "", "lxml")
    for t in soup(["script", "style", "input", "button", "form"]):
        t.unwrap() if t.name == "form" else t.extract()
    for t in soup.find_all("iframe"):
        url = clean_url(t.get("src"))
        a = soup.new_tag("a", href=url)
        if "LtiDeep" in url:
            a["href"], a.string = f"https://athena.itslearning.com/elements/{eid}", "▶ Video on this Athena page (login needed)"
        else:
            a.string = f"▶ {url}"
        t.replace_with(a)
    for t in soup.find_all("img"):
        saved = (images or {}).get(t.get("src"))
        if saved and (p := CACHE / saved["path"]).exists() and p.stat().st_size < 8_000_000:
            kind = saved["type"].split(";")[0]
            kind = kind if kind.startswith("image/") else mimetypes.guess_type("x" + real_ext(p))[0] or "image/png"
            t.attrs = {"src": f"data:{kind};base64,{base64.b64encode(p.read_bytes()).decode()}", "alt": t.get("alt", "")}
        elif "itslearning" in (t.get("src") or "itslearning"):
            t.extract()
    for t in soup.find_all(True):
        t.attrs = {k: v for k, v in t.attrs.items() if k in ("href", "src", "alt", "colspan", "rowspan")}
    return "".join(str(c) for c in soup.body.children) if soup.body else ""


# ---------------------------------------------------------------- duplicates and copying

def digest(p):
    with open(p, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def words(f):
    """Fingerprint of a document's text, to spot the same document saved twice."""
    p, sha = f["src"], f["sha"]
    c = CACHE / "text" / sha
    if not c.exists():
        text, ext = "", os.path.splitext(f["name"])[1].lower()
        try:
            if ext == ".pdf":
                text = subprocess.run(["pdftotext", "-q", p, "-"], capture_output=True, timeout=60).stdout.decode("utf8", "replace")
            elif ext in (".docx", ".pptx"):
                z = zipfile.ZipFile(p)
                for n in sorted(z.namelist()):
                    if re.fullmatch(r"word/document\.xml|ppt/slides/slide\d+\.xml", n):
                        text += re.sub(r' w:rsid\w*="\w*"| w14:\w+="\w*"', "", z.read(n).decode("utf8", "replace"))
        except Exception:
            pass
        # Word and PowerPoint keep their markup: answer keys may differ only in bold or colour
        text = re.sub(r"\W+", "", nfc(text)).lower()
        c.write_text(hashlib.sha1(text.encode()).hexdigest() if len(text) > 300 else "")
    return c.read_text()


def nearly_equal(a, b):
    """Same bytes apart from a small stamp, such as the ID a PDF gets each time it is saved."""
    sa, sb = a.stat().st_size, b.stat().st_size
    if abs(sa - sb) > 64 or sa < 200_000:
        return False
    same = 0
    with open(a, "rb") as x, open(b, "rb") as y:
        for i in range(40):
            pos = (sa - 8192) * i // 40
            x.seek(pos), y.seek(pos)
            block = x.read(4096)
            hit = block == y.read(4096)
            if not hit:
                y.seek(max(0, pos + sb - sa))
                hit = block == y.read(4096)
            same += hit
    return same >= 36


MAP_DATA = re.compile(r"(?i)\.(shp|gdbtable|adf|hdr|enp)$")
OWN_FILE = re.compile(r"(?i)\.(pdf|docx?|pptx?|pptm|xlsx?|url|html?|mp4|mov|m4a|mp3|wav|zip|7z|py|ipynb|r|jpe?g|png|km[lz])$")


def bundle_map_data():
    """Zip the map data of each exercise: shapefiles and geodatabases only open with all their parts and original names."""
    folders = defaultdict(list)
    for f in files:
        if f["cat"] not in (MINE, STUD):
            folders[f["course"], tuple(f["path"])].append(f)
    has_text = {k for k, fs in folders.items() if any(re.search(r"(?i)\.(pdf|docx?|pptx?)$", f["src"].name) for f in fs)}
    sets = defaultdict(list)
    for (cid, path), fs in folders.items():
        n = next((n for n in range(len(path), 0, -1) if (cid, path[:n]) in has_text), len(path))
        sets[cid, path[:n]] += [f for f in fs if not OWN_FILE.search(f["src"].name)]
    for (cid, path), fs in sets.items():
        if not any(MAP_DATA.search(f["src"].name) for f in fs):
            continue
        # the downloader adds .bin to files without an extension; geodatabases need the bare names back
        parts = {re.sub(r"(\.gdb/(gdb|timestamps))\.bin$", r"\1", "/".join([*f["path"][len(path):], f["src"].name])): f["src"] for f in fs}
        key = hashlib.sha256(repr(sorted((n, p.stat().st_size) for n, p in parts.items())).encode()).hexdigest()[:16]
        (CACHE / "made").mkdir(exist_ok=True)
        made = CACHE / "made" / f"data-{key}.zip"
        if not made.exists():
            tmp = made.with_suffix(".tmp")
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1, strict_timestamps=False) as z:
                for n, p in sorted(parts.items()):
                    z.write(p, n)
            tmp.rename(made)
        gone = {id(f) for f in fs}
        files[:] = [f for f in files if id(f) not in gone]
        title = f"{cleaned(path[-1])} (map data)"
        add_file(cid, title, list(path), {"path": str(made.relative_to(CACHE)), "name": title + ".zip"}, f"{len(parts)} files. Unzip before opening in a GIS program.", cat=SEMI)


def is_key(f):
    return bool(re.search(r"(?i)facit|\bkey\b|_key|answer|lösning", " / ".join([*f["path"], f["name"]])))


def merge_similar():
    """Give re-saved copies of one document the same fingerprint, so only one is kept."""
    with ThreadPoolExecutor(8) as pool:
        texts = list(pool.map(words, files))
    first, n = {}, 0
    for f, w in zip(files, texts):
        size, ext = f["src"].stat().st_size, os.path.splitext(f["name"])[1].lower()
        for g in first.setdefault((ext, w) if w else (ext, size // 1000), []) if w else [g for d in (-1, 0, 1) for g in first.get((ext, size // 1000 + d), [])]:
            gs = g["src"].stat().st_size
            if g["sha"] != f["sha"] and is_key(g) == is_key(f) and ((w and abs(gs - size) <= 0.1 * max(gs, size)) or (not w and nearly_equal(g["src"], f["src"]))):
                f["sha"], n = g["sha"], n + 1
                break
        else:
            first.setdefault((ext, w) if w else (ext, size // 1000), []).append(f)
    print(f"{n} re-saved copies merged", flush=True)


GENERAL = re.compile(r"(?i)^((essential )?general\b.*|communication, .*|schedule|saved from links|om (del)?kurs\w*|kontakt\b.*|additional sources|portalsida.*|call for .*|kursinfo\w*|stödsystem.*)$")
GENERIC = re.compile(r"(?i)^(plans|announcements|inlämning\w*|kompletteringsuppgifter|examinationsuppgifter och inlämningsmappar|grupp \d.*|seminariegrupp(er)? \d.*|plan(ering)?|posters|seminar \d|seminarier|seminarium \d|thesis essay)$")


def name_files():
    """Set type, topic and name: the hand-made choice first, otherwise from the file's own name and place."""
    votes = defaultdict(Counter)
    for f in list(files):
        c = CHOSEN["files"].get(f["sha"][:8]) or CHOSEN["files"].get(f["own_sha"][:8])
        f["original"] = f["name"]
        if not c:
            continue
        if c["type"] == "drop":
            files.remove(f)
            drop(courses[f["course"]], f["title"], f["path"], c.get("why", "Registration or group list"), "File")
            continue
        f["cat"], f["topic"], f["name"] = CHOSEN_TYPE.get(c["type"], f["cat"]), c["topic"], safe(" - ".join(filter(None, [c["topic"], c["name"]]))) + ext_of(f)
        if c["type"] != "student":
            for n in range(1, len(f["path"]) + 1):
                votes[f["course"], *f["path"][:n]][c["topic"]] += 1
    for x in [*files, *all_links]:
        if "topic" in x:
            continue
        if x.get("cat") == STUD:
            place = next((p for p in reversed(x["path"]) if not GENERIC.match(p)), "Hand-in")
            x["topic"] = re.sub(r"(?i)^(inlämning av|group \d+:|power point) ", "", place).strip()[:60]
            x["topic"] = x["topic"][:1].upper() + x["topic"][1:]
        else:
            x["topic"] = topic_of(x, votes)
        x["topic"] = "" if GENERAL.match(x["topic"]) else CHOSEN.get("topics", {}).get(x["topic"], x["topic"])
        if "name" in x:
            title = cleaned(x["name"].removesuffix(ext_of(x)))
            topic = "" if x["topic"].lower() in title.lower() else x["topic"]
            x["name"] = safe(" - ".join(filter(None, [topic, title]))) + ext_of(x)


def topic_of(x, votes):
    if x.get("parent"):
        return x["parent"].get("topic", "")
    for n in range(len(x["path"]), 0, -1):
        if (v := votes.get((x["course"], *x["path"][:n]))) and x["path"][:n] not in (["Plans"], ["Announcements"]):
            topic, count = v.most_common(1)[0]
            if topic and count * 2 >= v.total():
                return topic
    folder = next((p for p in x["path"] if p not in ("Plans", "Announcements") and len(p) < 45 and not re.match(r"(?i)kurs|course|litt|föreläs|lecture|semin|material|resurs|länkar|film|video|\d", p)), "")
    return cleaned(folder)


def place():
    """Keep one copy of each distinct file and give it its place in the library."""
    with ThreadPoolExecutor(8) as pool:
        for f, h in zip(files, pool.map(lambda f: digest(f["src"]), files)):
            f["sha"] = f["own_sha"] = h
    merge_similar()
    name_files()
    order = {c: i for i, c in enumerate([INFO, LECT, READ, SEMI, EXAM, CLIP, PAGE, MINE, STUD])}
    groups = defaultdict(list)
    for f in files:
        groups[f["sha"]].append(f)
    used = set()
    for g in groups.values():
        g.sort(key=lambda f: (f["cat"] == STUD, f["path"][:1] in (["Plans"], ["Announcements"]), course_folder(courses[f["course"]]), order[f["cat"]], len(f["path"])))
    for g in sorted(groups.values(), key=lambda g: (g[0]["course"], g[0]["path"], g[0]["name"])):
        f = g[0]
        folder = Path(course_folder(courses[f["course"]])) / f["cat"]
        stem, ext = os.path.splitext(f["name"])
        name, n = f["name"], 2
        while str(folder / name).lower() in used:
            name, n = f"{stem} ({n}){ext}", n + 1
        used.add(str(folder / name).lower())
        for other in g:
            other["dest"], other["keeper"] = folder / name, other is f
    return groups


def copy(groups):
    want = {}
    for g in groups.values():
        want[g[0]["dest"]] = g[0]["src"]
    for d in LIB.iterdir():  # rebuild from scratch; only this script's own output lives here
        if d.name != ".cache":
            shutil.rmtree(d) if d.is_dir() else d.unlink()

    def one(item):
        dest = LIB / item[0]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if subprocess.run(["cp", "-c", item[1], dest], capture_output=True).returncode:
            shutil.copy2(item[1], dest)
        dest.chmod(0o644)

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(one, want.items()))


# ---------------------------------------------------------------- links inside documents

def document_links(job):
    """(url, page or slide, text around it) for each link in a PDF, Word or PowerPoint file."""
    p, ext, sha = job
    c, out = CACHE / "doclinks" / f"{sha}.json", {}
    if c.exists():
        return json.loads(c.read_text())
    logging.disable(logging.CRITICAL)
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            for i, page in enumerate(PdfReader(p).pages[:400], 1):
                for a in page.get("/Annots") or []:
                    u = ((a.get_object() or {}).get("/A") or {}).get_object().get("/URI") if (a.get_object() or {}).get("/A") else None
                    if u:
                        out.setdefault(str(u), [f"p. {i}", ""])
            text = subprocess.run(["pdftotext", "-q", "-l", "400", p, "-"], capture_output=True, timeout=60).stdout.decode("utf8", "replace")
            for i, t in enumerate(text.split("\f"), 1):
                for m in re.finditer(r"(?:https?://|www\.)[^\s<>\"“”]+", t):
                    out.setdefault(m[0], [f"p. {i}", ""])
                    out[m[0]][1] = squash(t[max(0, m.start() - 160):m.end() + 60])
        elif ext in (".docx", ".pptx"):
            z = zipfile.ZipFile(p)
            for n in z.namelist():
                m = re.fullmatch(r"(word|ppt/slides)/_rels/(document|slide(\d+))\.xml\.rels", n)
                if not m:
                    continue
                body = z.read(f"{m[1]}/{m[2]}.xml").decode("utf8", "replace")
                paras = re.split(r"</(?:w|a):p>", body)
                for rid, target in re.findall(r'<Relationship (?=[^>]*hyperlink)(?=[^>]*Id="([^"]+)")(?=[^>]*Target="(http[^"]+)")', z.read(n).decode()):
                    t = next((x for x in paras if f'"{rid}"' in x), "")
                    t = squash(html.unescape(" ".join(re.findall(r"<(?:w|a):t[^>]*>([^<]*)<", t))))
                    out.setdefault(html.unescape(target), [f"slide {m[3]}" if m[3] else "", t[:300]])
    except Exception:
        pass
    out = [(u, *v) for u, v in out.items()]
    c.write_text(json.dumps(out, ensure_ascii=False))
    return out


def ext_of(f):
    return os.path.splitext(f["name"])[1].lower()


def inside_documents(merged):
    """Links in teachers' files, once per course, leaving out those already listed on Athena."""
    docs, out = {f["sha"]: f for f in reversed(files) if f["cat"] != STUD and ext_of(f) in (".pdf", ".docx", ".pptx")}, {}
    known = {clean_url(l["url"]).rstrip("/") for l in merged}
    with ProcessPoolExecutor() as pool:
        for f, found in zip(docs.values(), pool.map(document_links, [(f["src"], ext_of(f), f["sha"]) for f in docs.values()], chunksize=8)):
            for u, where, around in found:
                u = clean_url(u)
                if not re.match(r"https?://[^/\s]+\.[a-z]{2,}", u) or ADMIN_HOST.search(u) or "zoom.us/j" in u or u.rstrip("/") in known:
                    continue
                v = re.search(r"(?:youtu\.be/|youtube\.com/watch\?(?:.*&)?v=)([\w-]{11})", u)
                u = f"https://www.youtube.com/watch?v={v[1]}" if v else u
                out.setdefault((f["course"], u.rstrip("/")), {"file": f, "course": f["course"], "page": where, "context": around, "url": u, "type": link_type(u), "of": len(found)})
    return list(out.values())


DIRECT_FILE = re.compile(r"(?i)\.(pdf|docx?|pptx?|xlsx?|mp4)($|[?#])|docs\.google\.com/(doc|pres|spr)|drive\.google|box\.com/s|FULLTEXT|/smash/get")


def worth_saving(l):
    """Videos and files that a teacher points to; not the reference lists of articles, reports and style guides."""
    f = l["file"]
    return (l["of"] <= 40 and f["cat"] not in (READ, STUD, MINE) and (l["type"] == "Video" or DIRECT_FILE.search(l["url"]))
            and not re.search(r"(?i)harvard|\bapa\b|apa[-_]|referens|plagi|riskhanteringsplan|ess7|fulltext|avhandling", f["name"]))


def linked(l):
    """What library_links.py saved for a link."""
    p = CACHE / "linked" / hashlib.sha1(l["url"].encode()).hexdigest()[:16] / "done.json"
    if not p.exists():
        return []
    d = json.loads(p.read_text())
    if d["files"]:
        l["status"] = "Saved" + (" (archived copy)" if d["files"][0].get("archived") else "")
    elif l["type"] == "Video" or l.get("status", "").startswith(("Gone", "Uncertain")):
        l["status"] = f"Not saved: {d['error']}"
    return d["files"]


def want_links(merged, inside):
    out = {}
    for l in merged:
        if not l["pdf"]:
            out.setdefault(l["url"], {"url": l["url"], "video": l["type"] == "Video", "year": course_folder(courses[l["course"]])[:4].replace("No t", "2024")})
    for l in filter(worth_saving, inside):
        out.setdefault(l["url"], {"url": l["url"], "video": l["type"] == "Video", "files_only": True, "year": course_folder(courses[l["course"]])[:4].replace("No t", "2024")})
    (CACHE / "links-to-save.json").write_text(json.dumps(list(out.values()), ensure_ascii=False))


# ---------------------------------------------------------------- checking links

def check(url):
    """(status, saved pdf) for a link; the answer is cached so a rebuild is quick."""
    if "LtiDeep" in url:
        return "Login needed", None
    key = hashlib.sha1(url.encode()).hexdigest()[:16]
    p = CACHE / "links" / f"{key}.json"
    if p.exists():
        return json.loads(p.read_text())
    pdf = None
    try:
        with requests.get(url, timeout=(8, 20), stream=True, headers={
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/143 Safari/537.36",
                "Accept-Language": "sv,en"}) as r:
            code, kind = r.status_code, r.headers.get("Content-Type", "")
            login = re.search(r"(?i)idp\.|login|signin|/auth|shibboleth", r.url) and r.url != url
            status = ("Login needed" if login or code in (401, 403) else "Works" if code < 400 else
                      "Gone" if code in (404, 410) else f"Uncertain (error {code})")
            if code in (403, 429, 503):
                status = "Blocks automatic checks, try it"
            if status == "Works" and "application/pdf" in kind:
                data = b""
                for chunk in r.iter_content(1 << 20):
                    data += chunk
                    if len(data) > 80_000_000:
                        break
                if data.startswith(b"%PDF") and b"%%EOF" in data[-2048:]:
                    f = CACHE / "links" / f"{key}.pdf"
                    f.write_bytes(data)
                    pdf = f.name
    except requests.exceptions.SSLError:
        status = "Uncertain (certificate problem)"
    except requests.exceptions.ConnectionError:
        status = "Gone"
    except Exception:
        status = "Uncertain (no answer)"
    p.write_text(json.dumps([status, pdf]))
    return status, pdf


def merge_links():
    """One row per address and course; other places it was found are added to the context."""
    merged = {}
    rank = {"Link item": 0, "Page": 1, "Plan": 2, "Assignment": 3, "Announcement": 4, "Discussion": 5}
    for l in sorted(links, key=lambda l: (rank[l["source"]], not l["title"])):
        k = (l["course"], re.sub(r"^https?://(www\.)?", "", l["url"]).rstrip("/").lower())
        if "LtiDeep" in l["url"]:
            k = (l["course"], l["path"][-1], l["context"])
        if k not in merged:
            merged[k] = {**l, "also": []}
            continue
        m = merged[k]
        m["title"] = m["title"] or l["title"]
        place = " / ".join(l["path"])
        if place != " / ".join(m["path"]) and place not in m["also"]:
            m["also"].append(place)
        if l["context"] and l["context"][:60] not in m["context"] and len(m["context"]) < 500:
            m["context"] = f"{m['context']} | {l['context']}"[:900]
    return list(merged.values())


# ---------------------------------------------------------------- output

CSS = """body{font:16px/1.55 -apple-system,system-ui,sans-serif;max-width:820px;margin:40px auto;padding:0 20px;color:#1d1d1f;background:#fff}
h1{font-size:28px}h2{margin-top:44px;border-bottom:1px solid #ccc;padding-bottom:6px}details{border:1px solid #ddd;border-radius:8px;margin:10px 0;padding:10px 14px}
summary{cursor:pointer;font-weight:600}.w{color:#666;font-weight:400;font-size:14px}img{max-width:100%;height:auto}a{color:#0059b3;overflow-wrap:anywhere}nav a{margin-right:14px}
table{border-collapse:collapse}td,th{border:1px solid #ccc;padding:4px 8px}
@media(prefers-color-scheme:dark){body{background:#1c1c1e;color:#eee}details,h2,td,th{border-color:#444}a{color:#6cb2ff}.w{color:#aaa}}"""


def write_notes(merged):
    by_el = {}
    for f in files:
        by_el.setdefault((f["course"], f["title"]), f)
    url_of = {(l["course"], l["title"]): l["url"] for l in merged if l["title"]}
    for cid, items in notes.items():
        if NOT_A_COURSE.search(courses[cid]):
            continue
        folder = course_folder(courses[cid])
        (LIB / folder).mkdir(exist_ok=True)
        groups = defaultdict(list)
        for sec, *rest in items:
            if rest not in groups[sec]:
                groups[sec].append(rest)
        out, nav = [], []
        for sec in ("Plans", "Pages", "Assignments", "Feedback I received", "Quizzes and activities", "Discussions", "Announcements with links or files"):
            if not groups[sec]:
                continue
            sid = sec.split()[0].lower()
            nav.append(f'<a href="#{sid}">{sec} ({len(groups[sec])})</a>')
            out.append(f'<h2 id="{sid}">{sec}</h2>')
            seen = set()
            for title, path, body, date in groups[sec]:
                if (title, body) in seen:
                    continue
                seen.add((title, body))

                def resolve(m):
                    name = squash(html.unescape(m[2]))
                    f, u = by_el.get((cid, name)), url_of.get((cid, name))
                    if f:
                        return f'<li><a href="{quote(os.path.relpath(f["dest"], folder))}">{m[2]}</a></li>'
                    return f'<li><a href="{html.escape(u)}">{m[2]}</a></li>' if u else f"<li>{m[2]}</li>"

                body = re.sub(r'<li data-el="(\d+)">(.*?)</li>', resolve, body)
                where = html.escape(" / ".join(path))
                out.append(f'<details><summary>{html.escape(title)} <span class="w">{where}</span></summary>{body}</details>')
        name = html.escape(folder)
        (LIB / folder / "Course notes.html").write_text(
            f'<!DOCTYPE html><html lang="sv"><meta charset="utf-8"><meta name="viewport" content="width=device-width"><title>{name}</title>'
            f"<style>{CSS}</style><h1>{name}</h1><nav>{''.join(nav)}</nav>{''.join(out)}</html>")


XL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def sheet(wb, title, columns, data):
    """One sheet with filter buttons. The first column links to the row's target; the links are formulas, so they follow when rows are sorted."""
    ws = wb.add_worksheet(title)
    look = lambda **k: wb.add_format({"valign": "top", "text_wrap": True, **k})
    plain, link, head = look(), look(font_color="#0059B3", underline=1), look(bold=True, font_color="white", bg_color="#1F3A5F", valign="vcenter")
    for c, (name, width) in enumerate(columns):
        ws.set_column(c, c, width)
        ws.write_string(0, c, name, head)
    for r, (row, target) in enumerate(data, 1):
        ws.set_row(r, 32)  # two lines; long texts are cut off in view but there when the cell is selected
        for c, v in enumerate(row):
            if isinstance(v, str):
                v = XL.sub("", v)[:32000]
            if c == 0 and target and v:
                target = XL.sub("", target)
                if len(target) <= 250 and len(v) <= 250:
                    ws.write_formula(r, c, '=HYPERLINK("{}","{}")'.format(target.replace('"', "%22"), v.replace('"', '""')), link, v)
                    continue
                if len(target) < 2000:
                    ws.write_url(r, c, target, link, v[:250])
                    continue
            if v is None or v == "":
                ws.write_blank(r, c, None, plain)
            elif isinstance(v, str):
                ws.write_string(r, c, v, plain)
            else:
                ws.write_number(r, c, v, plain)
    ws.set_row(0, 32)
    ws.freeze_panes(1, 1)
    ws.autofilter(0, 0, max(len(data), 1), len(columns) - 1)
    return ws


# ---------------------------------------------------------------- subjects and keywords

SUBJECTS = {name: re.compile(f"(?i){rx}") for name, rx in {
    "Climate and weather": r"klimat|climate|väder|weather|växthus|global uppvärmning|global warming",
    "Water and floods": r"vatten|water|hydrolog|översvämning|flood|avrinning|torka|drought|\bhav(et)?\b|marine",
    "Geology and landforms": r"geolog|berggrund|bergart|mineral|glacial|periglacial|landform|jordart|vittring|karst|geomorf|kvartär|permafrost|endogena|exogena|esker",
    "Soils and farming": r"jordmån|\bsoils?\b|jordbruk|agricultur|marklära|farming|lantbruk",
    "Forests, nature and conservation": r"skogsbruk|forest|naturskydd|nationalpark|national park|allemansrätt|biodivers|biologisk mångfald|ekosystem|ecosystem|biogeogra|conservation",
    "Natural resources": r"naturresurs|natural resource|resurshushåll|commons\b|bergsbruk|mining|fiske|fishing",
    "Sustainability": r"hållbar|sustainab|resilien|planetary bound|agenda 2030",
    "Risk and vulnerability": r"sårbarhet|vulnerab|risk(analys|hantering|bedömning)|naturkatastrof|naturolyck|krisberedskap|hazard",
    "Maps and cartography": r"\bkart(a|an|or|projekt|graf|läsning|layout)|cartograph|\bmaps?\b|geodesi|projektion",
    "GIS and remote sensing": r"\bgis\b|qgis|fjärranalys|remote sensing|satellit|flygbild|geografisk\w* informationssystem",
    "Urban geography": r"urban|\bstad(en|s)?\b|städer|\bcit(y|ies)\b|gentrifi",
    "Rural geography": r"rural|landsbygd",
    "Spatial planning": r"samhällsplanering|översiktsplan|spatial planning|urban planning|planning theory|infrastru[ck]tur",
    "Migration and population": r"migration|migrant|befolkning|population|demogra",
    "Globalisation and economy": r"globaliser|globaliz|globalis|ekonomisk geogra|economic geogra|\bgig\b|neoliberal|nyliberal|världshandel",
    "Regions and place": r"regionalgeogra|regional geograph|\bregion(en|er)?\b|\bplats(en)? och|sense of place|landskap",
    "Geographical thought": r"geografiskt tänk|geographical think|think(ing)? geographically|geografins hist|humanistisk geografi|relationellt tänk|idéhistor",
    "Gender and equality": r"\bgenus|gender|femini|jämställd|intersektion|intersection|normkritik|hbtq",
    "Teaching geography": r"geografididakti|geografiundervis|geography through enquiry|geoliteracy|skolämnet geografi|geography teach|exkursion|fältstudi",
    "Teaching methods and planning": r"didakti|lektionsplan|lesson plan|undervisning|teaching|pedagog",
    "Assessment and grading": r"bedömning|betyg|assessment|grading|nationella prov|återkoppling|feedback",
    "Learning theory": r"teorier om lärande|lärandeteori|learning theor|sociokultur|kognitiv|konstruktivis|behavioris|beteendepsyk|neurovet|piaget|vygotsk",
    "Special education and inclusion": r"specialped|särskilt stöd|extra anpassning|inkluder|inclusi(ve|on)|\bnpf\b|neuropsyk|funktionsned|tillgänglig lärmiljö|special education",
    "Leadership and relations in school": r"ledarskap|relationer i skolan|kränkande|mobbning|likabehandling|barnperspektiv|samtycke|värdegrund|barns rätt",
    "School history and policy": r"skolans hist|utbildningens hist|utbildningshist|folkskol|parallellskol|skolkommission|enhetsskol|marknadisering|marknadsanpass|skolreform|läroplan|lärarprofession|education policy|skolpolit",
    "School development": r"utvecklingsarbete|skolutveckling|lesson study|learning study|aktionsforskning|kollegialt lärande",
    "Law and ethics": r"juridi|skollag|\blagen\b|yttrandefrihet|offentlighet|\betik|\bethic|moral",
    "Rhetoric and presentation": r"retori|rhetor|oral presentation|muntlig framställning|elocutio|intellectio|\bactio\b|body language",
    "Theory of science": r"vetenskapsteori|vetenskapsfilosof|vetenskaplighet|hypotes|falsifi|objektivitet|\bargument(ation|s)?\b|kunskapsteori|philosophy of science|hermeneu",
    "Quantitative methods": r"kvantitativ|quantitative|statisti|enkät|regression|survey data",
    "Qualitative methods": r"kvalitativ|qualitative|intervju|interview|etnograf|ethnograph|fokusgrupp",
    "Academic writing and references": r"akademiskt skriv|academic writ|referenshanter|\bapa\b|harvard|oxfordsystem|chicago style|plagiat|plagiar|thesis statement|uppsatsskriv|uppsatsmall|annotated bibliography|works cited",
    "Phonetics and phonology": r"phonet|phonolog|syllab(le|ific)|consonant|vowel|phoneme",
    "Grammar and syntax": r"syntax|grammar|noun phrase|verb phrase|subordinat|clause|construction grammar",
    "Morphology and vocabulary": r"morpholog|vocabular|morpheme|word formation|neologism",
    "Semantics and pragmatics": r"semantic|pragmatic|politeness|speech act|presupposition|metaphor|prototype theor",
    "Sociolinguistics and discourse": r"sociolinguist|discourse analysis|language policy|language attitude|conversation analysis|narrative analysis",
    "Teaching English": r"language teaching|\besl\b|\befl\b|second language|communicative|teaching (vocab|listen|speak|read|writ|liter|pronun)",
    "Poetry and drama": r"poetry|\bpoems?\b|sonnet|\bdrama\b|theatre|shakespeare|othello|pinter|death of a salesman",
    "Novels and short stories": r"novel|short stor|fiction\b|narrator|barnes|winterson",
    "Literary history": r"victorian|romanticis|renaissance|middle ages|medieval|enlightenment|modernis[mt]|postmodern|postcolonial|beowulf|chaucer",
}.items()}

STOP = set("""och att det som en ett på är av för med till den har de inte om ett men var jag sig från vi så kan man när år under också efter eller nu sin där vid mot ska skulle kommer ut få
finns vara hade alla andra mycket än här då sedan över bara in blir upp även vad får vilken vilka vilket detta denna dessa dig din ditt dina er ert era ni du hur samt utan inom genom mellan
mer många några någon något olika bland enligt exempel därför eftersom bör måste gör göra använda används fram både dock helt sätt del dels samma själv hela egen egna finnas såsom ofta ännu kunna
the and that for are was were with this from have has had not but they their there which will would can could should been being its his her our your you who what when where how than then them these
those into about more most some such only other also may one two three first second new used use using between within through each both many any all out over between because while during after before
per see she him himself upon very own same well make made way even like just does did done get way might must shall let us non via vs much good still however therefore thus often
university stockholm stockholms universitet department institutionen issn isbn doi http https www com org html pdf page pages sida sidor vol journal press published publisher author authors article
copyright rights reserved download downloaded access terms conditions email mail tel fax college student students studenter studenterna kurs kursen course lecture föreläsning seminarium seminar
uppgift uppgiften figure table fig tab chapter kap kapitel hp vt ht januari februari mars april maj juni juli augusti september oktober november december monday tuesday wednesday thursday friday
page number id st dr prof et al eds edn ibid text texten tex dvs osv mm mfl etc bl se su edu slide grupp group fråga frågor question questions svar answer name namn date datum google cookies kakor visibilitystyle attribution
lorem ipsum dolor amet nulla donec scelerisque announcements plans inspelade inspelning filmen videos video film youtube vimeo studenten föreläsningar delkurs delkursen kursträff kursplan kursplanen kursmaterial
kursinformation frivilligt attendance essential general final module seminariegrupp seminarier seminars poäng underkänd godkänd frånvaro kontaktas webbsidor bloggar forum slides athena exam examination examinationsuppgift
tentamen examinator studiehandledning studiehandledningen kursansvarig lärandemål obligatorisk obligatoriskt närvaro klicka click default inlämning inlämningsuppgift presentationerna saved handout workshop worksheet
exercise exercises övning övningar instruktion instruktioner översikt introduktion introduction overview information material important viktigt gärna lite just alltså ibland istället ungefär respektive därmed däremot
people things thing something really going want know think look help work works working need needs different example examples part parts possible several always never around another här dem oss kunde varit blivit blev
låta låter går kom komma tar tas ger ges ser sett säga säger vill ville behöver behövs skall fick göras gjort allt inget ingen vårt våra vår xlsx docx pptx forskningsområde path""".split())
WORD = re.compile(r"[a-zåäöéüæø][a-zåäöéüæø\-]{3,30}")


def full_text(f):
    c, ext = CACHE / "fulltext" / f["own_sha"], ext_of(f)
    if not c.exists():
        text = ""
        try:
            if ext == ".pdf":
                text = subprocess.run(["pdftotext", "-q", "-l", "40", f["src"], "-"], capture_output=True, timeout=90).stdout.decode("utf8", "replace")
            elif ext in (".docx", ".pptx", ".odt"):
                z = zipfile.ZipFile(f["src"])
                for n in sorted(z.namelist()):
                    if re.fullmatch(r"word/document\.xml|ppt/slides/slide\d+\.xml|content\.xml", n):
                        text += re.sub(r"<[^>]+>", "", re.sub(r"</(w|a|text):(p|h)>", " ", z.read(n).decode("utf8", "replace"))) + " "
                text = html.unescape(text)
            elif ext == ".html":
                text = text_of(f["src"].read_text(errors="replace"))
        except Exception:
            pass
        c.write_text(re.sub(r"(\w)-\n(\w)", r"\1\2", nfc(text))[:120_000], errors="ignore")
    return c.read_text()


def describe(items):
    """Subjects, keywords and language for files and links, from their name, place, context and text."""
    with ThreadPoolExecutor(8) as pool:
        texts = list(pool.map(lambda x: full_text(x) if "src" in x else "", items))
    counts, df = [], Counter()
    for x, text in zip(items, texts):
        x["head"] = " ".join([x.get("name") or x["title"], x.get("topic", ""), "" if x.get("cat") == STUD else " ".join(x["path"])])
        x["own"] = f"{x.get('name') or x['title']} {x.get('topic', '')}".lower()
        words = [w.strip("-") for w in WORD.findall(f"{x['own']} {x['context']} {text}".lower())]
        n = Counter(w for w in words if w not in STOP and "--" not in w and len(w) > 3)
        counts.append(n)
        df.update(n.keys())
    for x, text, n in zip(items, texts, counts):
        total, body = len(items), f"{x['context']} {text[:20_000]}"
        hits = {s: 5 * bool(rx.search(x["head"])) + min(len(rx.findall(body)), 12) * 0.8 for s, rx in SUBJECTS.items()}
        x["subjects"] = [s for s, h in sorted(hits.items(), key=lambda i: -i[1]) if h >= 4][:4]
        score = {w: (1 + math.log(k)) * math.log(total / df[w]) * (2 if w in x["own"] else 1) for w, k in n.items() if 5 <= df[w] <= total / 6 and (k > 1 or len(n) < 40 or w in x["own"])}
        best, picked = sorted(score, key=score.get, reverse=True), []
        for w in best:
            if not any(w[:6] == p[:6] for p in picked):
                picked.append(w)
            if len(picked) == 8:
                break
        x["keywords"] = picked
        sample = f" {x['head']} {x['context']} {text[:20_000]} ".lower()
        sv, en = (len(re.findall(rf"\b({rx})\b", sample)) for rx in ("och|att|är|för|som|av|på|det", "the|and|of|to|is|in|for|that"))
        x["language"] = "Swedish" if sv > en else "English" if en else ""


def length(f):
    m = f.get("seconds")
    return f"{int(m // 3600)}:{int(m % 3600 // 60):02}:{int(m % 60):02}" if m else ""


def main():
    for d in ("links", "text", "doclinks", "fulltext"):
        (CACHE / d).mkdir(exist_ok=True)
    collect()
    bundle_map_data()
    merged = merge_links()
    print(f"{len(files)} files, {len(merged)} links; checking links…", flush=True)
    with ThreadPoolExecutor(24) as pool:
        for l, (status, pdf) in zip(merged, pool.map(lambda l: check(l["url"]), merged)):
            l["status"], l["pdf"], l["saved"] = status, pdf, []
    for l in merged:  # keep a copy of PDFs that the links lead to, since links die
        if l["pdf"]:
            name = l["title"] or unquote(urlparse(l["url"]).path.split("/")[-1]) or "document"
            f = add_file(l["course"], re.sub(r"(?i)\.pdf$", "", name), [*l["path"][:2], "Saved from links"],
                         {"path": f"links/{l['pdf']}", "name": "x.pdf"}, f"Saved from {l['url']}. {l['context']}")
            if f:
                l["saved"].append(f)
    with ThreadPoolExecutor(8) as pool:
        for f, sha in zip(files, pool.map(lambda f: digest(f["src"]), files)):
            f["sha"] = sha
    inside = inside_documents(merged)
    want_links(merged, inside)
    if "--links" in sys.argv:
        return print("Links listed; run library_links.py")
    for l in merged + inside:  # what library_links.py saved
        parent = l.get("file")
        l.setdefault("saved", [])
        l.setdefault("title", "")
        for v in linked(l) if not parent or worth_saving(l) else []:
            cat = LECT if v["lecture"] else CLIP if l["type"] == "Video" else PAGE if v.get("kind") == "page" else READ if parent else None
            context = f"Linked from “{parent['title']}” {l['page']}. {l['context']}" if parent else l["context"]
            f = add_file(l["course"], v["title"] or l["title"] or "Video", parent["path"] if parent else l["path"], {"path": v["path"], "name": v["path"]}, context, cat=cat)
            if f:
                f.update(online=l["url"], seconds=v["seconds"], **({"parent": parent} if parent else {}))
                l["saved"].append(f)
    all_links.extend(merged)
    groups = place()
    for l in merged + inside:
        kept = [f for f in l["saved"] if "dest" in f]
        if l["saved"] and not kept:
            l["status"] = "Works"
        l["saved"] = kept
    for l in inside:
        l["topic"] = l["file"].get("topic", "")
    copy(groups)
    keepers = [g[0] for g in groups.values()]
    print(f"{len(keepers)} unique files; subjects and keywords…", flush=True)
    write_notes(merged)

    course_name = lambda cid: course_folder(courses[cid])
    by_course = lambda x: (course_name(x["course"]), x.get("cat", "~"), x.get("topic", ""), x.get("name") or x["title"])
    shown = []
    for sha, g in groups.items():  # a file used in several courses gets a row in each; repeats inside a course are folded
        for cid in dict.fromkeys(f["course"] for f in g):
            shown.append(next(f for f in g if f["course"] == cid))
    online = [l for l in merged if not l["saved"]]
    for l in online:
        slug = cleaned(re.sub(r"\.\w{2,5}$", "", unquote(urlparse(l["url"]).path.rstrip("/").split("/")[-1])).replace("-", " "))
        site = urlparse(l["url"]).netloc.removeprefix("www.")
        about = re.sub(r"(https?://|www\.)\S+", "", l["context"]).strip(" |:-–")
        l["title"] = l["title"] or (f"{slug} ({site})" if re.search(r"[a-zåäö]{4}", slug) and len(slug) < 90 else f"{about[:80].rsplit(' ', 1)[0]}… ({site})" if len(about) > 15 else site)
        l["title"] = l["title"][:1].upper() + l["title"][1:]
    describe(shown + online)

    wb = xlsxwriter.Workbook(LIB / "Overview.xlsx", {"strings_to_urls": False})
    wb.set_size(2400, 1500)
    term = lambda x: course_name(x["course"]).split(" - ")[0]
    course = lambda x: course_name(x["course"]).split(" - ", 1)[1]
    where = lambda x: " / ".join(p for p in x["path"] if p != "Saved from links")
    material, words = [], []
    for x in sorted(shown + online, key=by_course):
        is_file = "src" in x
        kind = label(x["cat"]) if is_file else {"Video": "Online video", "Audio": "Online audio"}.get(x["type"], "Online page or article")
        name = x["dest"].stem if is_file else x["title"]
        target = str(x["dest"]) if is_file else athena_address(x)
        others = sorted({f"{course_name(g['course'])}" for g in groups[x["sha"]] if g["course"] != x["course"]}) if is_file else []
        material.append(([name, course(x), kind, x["topic"] or "General", ", ".join(x["subjects"]), ", ".join(x["keywords"]), term(x), x["context"][:500],
                          x["dest"].suffix[1:].lower() if is_file else "link", x["language"], round(x["src"].stat().st_size / 1e6, 2) if is_file else None, length(x),
                          "" if is_file else x["status"], where(x), x["original"] if is_file else "", str(x["dest"]) if is_file else "",
                          athena_address({**x, "url": x["online"]}) if x.get("online") else "" if is_file else target, "\n".join(others)], target))
        for w, sort in [*((s, "Subject") for s in x["subjects"]), *((k, "Word") for k in x["keywords"])]:
            words.append(([name, w, sort, course(x), kind, x["topic"] or "General", term(x)], target))
    sheet(wb, "Material", [("Name (click to open)", 58), ("Course", 34), ("Type", 19), ("Topic", 26), ("Subjects", 28), ("Keywords", 38), ("Term", 9), ("Context", 50), ("Format", 8),
                           ("Language", 10), ("MB", 7), ("Length", 9), ("Link status", 16), ("Where on Athena", 40), ("Original name", 34), ("Place in library", 50), ("Web address", 40), ("Also used in", 30)], material)
    sheet(wb, "Keywords", [("Name (click to open)", 62), ("Keyword", 32), ("Kind", 10), ("Course", 40), ("Type", 24), ("Topic", 32), ("Term", 10)], sorted(words, key=lambda w: (w[0][2] != "Subject", w[0][1], w[0][3], w[0][0])))

    stats, kinds = [], [c for c in TYPES if any(f["cat"] == c for f in shown)]
    for cid in sorted(courses, key=course_name):
        n = Counter(f["cat"] for f in shown if f["course"] == cid)
        nl = [l for l in online if l["course"] == cid]
        has_notes = (LIB / course_name(cid) / "Course notes.html").exists()
        if NOT_A_COURSE.search(courses[cid]) or not (n or nl or has_notes):
            continue
        folder = course_name(cid) if (LIB / course_name(cid)).exists() else None
        stats.append(([course_name(cid), sum(n.values()), *(n[c] or None for c in kinds), len(nl) or None, "Yes" if has_notes else "", courses[cid]], folder))
    sheet(wb, "Courses", [("Course (click to open folder)", 62), ("Files", 8), *((label(c), 13) for c in kinds), ("Links only online", 11), ("Notes page", 8), ("Name on Athena", 60)], stats)

    data = [([l["title"] or urlparse(l["url"]).netloc.removeprefix("www."), course(l), l["type"], l["topic"] or "General", l["context"], l["status"],
              "\n".join(str(f["dest"]) for f in l["saved"]), l["source"], l["date"], where(l), "\n".join(l["also"][:6]), athena_address(l), term(l),
              f"https://web.archive.org/web/{term(l)[:4] if term(l)[:4].isdigit() else '2024'}/{l['url']}" if l["status"].startswith(("Gone", "Uncertain", "Not saved: The link")) else ""], athena_address(l))
            for l in sorted(merged, key=by_course)]
    sheet(wb, "Links on Athena", [("Link (click to open)", 46), ("Course", 34), ("Type", 14), ("Topic", 26), ("Context around it", 70), ("Checked", 22), ("Saved copy", 46), ("Found in", 14), ("Date", 11),
                                  ("Where on Athena", 40), ("Also mentioned in", 36), ("Address", 50), ("Term", 9), ("Archived copy to try", 40)], data)

    inside = [l for l in inside if "dest" in l["file"]]
    data = [([l["url"], course(l), l["file"]["dest"].name, l["page"], l["context"], l["type"], l["topic"] or "General", "\n".join(str(f["dest"]) for f in l["saved"]), str(l["file"]["dest"])], l["url"])
            for l in sorted(inside, key=lambda l: (course_name(l["course"]), str(l["file"]["dest"]), l["page"]))]
    sheet(wb, "Links inside documents", [("Address (click to open)", 60), ("Course", 34), ("Document", 48), ("Page", 9), ("Context around it", 80), ("Type", 14), ("Topic", 26), ("Saved copy", 46), ("Document's place in library", 50)], data)

    data = [([d["title"], d["course"], d["why"], d["kind"], " / ".join(d["path"]), "" if "LtiDeep" in d["url"] else d["url"]], None) for d in sorted(dropped, key=lambda d: (d["why"], d["course"], d["title"]))]
    sheet(wb, "Left out", [("Item", 55), ("Course", 45), ("Why", 34), ("Kind", 14), ("Where it was on Athena", 50), ("Address", 60)], data)
    wb.close()

    print(json.dumps({"files found": len(files), "unique files": len(keepers), "GB": round(sum(f["src"].stat().st_size for f in keepers) / 1e9, 1), "rows": len(material),
                      "types": Counter(f["cat"] for f in keepers), "links": len(merged), "links in documents": len(inside), "left out": len(dropped),
                      "link status": Counter(l["status"] for l in merged)}, indent=1, ensure_ascii=False))


def athena_address(l):
    """Videos embedded in an Athena page have no address of their own, so point to the page."""
    if "LtiDeep" not in l["url"]:
        return l["url"]
    page = next((x for x in rows if x["course"] == l["course"] and squash(x["res"]["Title"]) == l["path"][-1] and x["res"]["LearningToolId"] == 5), None)
    return f"https://athena.itslearning.com/elements/{page['res']['ElementId']}" if page else "https://athena.itslearning.com"


if __name__ == "__main__":
    main()
