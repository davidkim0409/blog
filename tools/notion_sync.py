#!/usr/bin/env python3
"""Publish posts from the Notion "Blog Posts" database to this Jekyll (Chirpy) site.

Pages whose Status is "Ready" are converted to Markdown and written to _posts/,
with their images downloaded to assets/img/posts/<slug>/ (Notion's own image
links expire after about an hour, so they cannot be linked directly).

Two commands, run by .github/workflows/notion-sync.yml:

    python3 tools/notion_sync.py sync             # write posts, list synced page ids
    python3 tools/notion_sync.py mark-published   # after the push: Status -> Published

Marking happens only after the commit is pushed, so a failed push never leaves a
page marked Published without its post on the site.

Environment:
    NOTION_TOKEN           the integration secret (a GitHub Actions secret)
    NOTION_DATA_SOURCE_ID  the Blog Posts data source id
    SYNC_STATE_FILE        where the synced page ids are kept between the two steps

Standard library only, so the workflow needs no installs.
"""

import datetime as dt
import json
import mimetypes
import os
import re
import shutil
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2025-09-03"

ROOT = Path(__file__).resolve().parent.parent
POSTS_DIR = ROOT / "_posts"
IMG_DIR = ROOT / "assets" / "img" / "posts"
IMG_URL = "/assets/img/posts"  # Chirpy adds the site's baseurl (/blog) itself

KST = dt.timezone(dt.timedelta(hours=9))

# Notion database property names
P_TITLE, P_STATUS, P_DATE = "Title", "Status", "Date"
P_CATEGORY, P_SUBCATEGORY, P_TAGS = "Category", "Subcategory", "Tags"
P_SLUG, P_DESCRIPTION = "Slug", "Description"
READY, PUBLISHED = "Ready", "Published"


# --------------------------------------------------------------------------- API


def api(method, path, body=None):
    """Call the Notion API, retrying on rate limits and transient errors."""
    token = os.environ["NOTION_TOKEN"]
    data = json.dumps(body).encode() if body is not None else None
    for attempt in range(6):
        req = urllib.request.Request(
            NOTION_API + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 5:
                time.sleep(float(e.headers.get("Retry-After") or 2 ** attempt))
                continue
            detail = e.read().decode(errors="replace")
            raise RuntimeError(f"Notion API {method} {path} failed ({e.code}): {detail}") from None
        except urllib.error.URLError:
            if attempt < 5:
                time.sleep(2 ** attempt)
                continue
            raise


def paginate(method, path, body=None):
    cursor = None
    while True:
        paging = {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}
        if method == "GET":
            res = api("GET", f"{path}?{urllib.parse.urlencode(paging)}")
        else:
            res = api(method, path, {**(body or {}), **paging})
        yield from res["results"]
        if not res.get("has_more"):
            return
        cursor = res["next_cursor"]


def ready_pages(data_source_id):
    return list(paginate(
        "POST",
        f"/data_sources/{data_source_id}/query",
        {"filter": {"property": P_STATUS, "select": {"equals": READY}}},
    ))


# Block types whose children belong to another page and must not be inlined.
NO_DESCEND = {"child_page", "child_database"}


def block_tree(block_id):
    blocks = list(paginate("GET", f"/blocks/{block_id}/children"))
    for b in blocks:
        b["_children"] = block_tree(b["id"]) if b.get("has_children") and b["type"] not in NO_DESCEND else []
    return blocks


def download(url, dest_stem):
    """Download url to dest_stem + a suitable extension; return the file's Path."""
    req = urllib.request.Request(url, headers={"User-Agent": "notion-blog-sync"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
        ctype = resp.headers.get_content_type()
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext or ""):
        ext = mimetypes.guess_extension(ctype) or ".bin"
    if ext == ".jpe":
        ext = ".jpg"
    path = dest_stem.with_suffix(ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


# --------------------------------------------------------------- rich text → md

_ESCAPE = re.compile(r"([\\`*_\[\]<>|$])")


def escape(text):
    return _ESCAPE.sub(r"\\\1", text)


def _wrap(text, marker):
    """Wrap text in marker, keeping edge whitespace outside (`** a**` is invalid)."""
    stripped = text.strip()
    if not stripped:
        return text
    lead = text[: len(text) - len(text.lstrip())]
    trail = text[len(text.rstrip()):]
    return f"{lead}{marker}{stripped}{marker}{trail}"


def _style_key(rt):
    a = rt.get("annotations", {})
    href = rt.get("href")
    return (rt["type"], a.get("bold"), a.get("italic"), a.get("strikethrough"), a.get("code"), href)


def rich_text(items, ctx=None, plain=False):
    if plain:
        return "".join(rt.get("plain_text", "") for rt in items)

    # Merge neighbouring runs with the same style: Notion often splits them,
    # and `**a****b**` would not render.
    merged = []
    for rt in items:
        if merged and rt["type"] == "text" and _style_key(rt) == _style_key(merged[-1]):
            merged[-1] = {**merged[-1], "plain_text": merged[-1]["plain_text"] + rt["plain_text"]}
        else:
            merged.append(dict(rt))

    out = []
    for rt in merged:
        if rt["type"] == "equation":
            if ctx is not None:
                ctx["math"] = True
            out.append(f"$${rt['equation']['expression'].strip()}$$")
            continue

        a = rt.get("annotations", {})
        text = rt.get("plain_text", "")
        if a.get("code"):
            ticks = "`" * (max((len(m) for m in re.findall(r"`+", text)), default=0) + 1)
            pad = " " if text.startswith("`") or text.endswith("`") else ""
            s = f"{ticks}{pad}{text}{pad}{ticks}"
        else:
            s = escape(text).replace("\n", "  \n")
            if a.get("strikethrough"):
                s = _wrap(s, "~~")
            if a.get("italic"):
                s = _wrap(s, "*")
            if a.get("bold"):
                s = _wrap(s, "**")
        href = rt.get("href")
        if href and s.strip():
            if href.startswith("/"):
                href = "https://www.notion.so" + href
            s = f"[{s}]({href})"
        out.append(s)
    return "".join(out)


def guard_line_start(md):
    """Stop paragraph text that happens to look like Markdown syntax from becoming it."""
    md = re.sub(r"^(\s*)([#>+-])", r"\1\\\2", md)
    md = re.sub(r"^(\s*\d+)\.(\s)", r"\1\\.\2", md)
    return md


# ----------------------------------------------------------------- blocks → md

CODE_LANGS = {
    "plain text": "text", "c++": "cpp", "c#": "csharp", "f#": "fsharp",
    "objective-c": "objectivec", "shell": "shell", "bash": "bash",
    "java/c/c++/c#": "java", "markup": "html", "vb.net": "vbnet",
}

LIST_TYPES = {"bulleted_list_item", "numbered_list_item", "to_do"}


def callout_prompt(block):
    """Chirpy prompt box (tip/info/warning/danger) for a Notion callout."""
    icon = (block.get("icon") or {}).get("emoji", "")
    color = block.get("color", "")
    if icon in ("⚠️", "⚠"):
        return "warning"
    if icon in ("❗", "‼️", "🚨", "⛔", "❌"):
        return "danger"
    if icon in ("ℹ️", "ℹ", "📌", "📝"):
        return "info"
    if icon in ("💡",):
        return "tip"
    if color.startswith("red"):
        return "danger"
    if color.startswith(("yellow", "orange")):
        return "warning"
    if color.startswith(("blue", "purple")):
        return "info"
    return "tip"


def indent(md, n):
    pad = " " * n
    return "\n".join(pad + line if line.strip() else "" for line in md.split("\n"))


def blockquote(md):
    return "\n".join("> " + line if line.strip() else ">" for line in md.split("\n"))


def file_url(obj):
    kind = obj.get("type")
    if kind in ("file", "external", "file_upload"):
        inner = obj.get(kind) or {}
        return inner.get("url"), kind != "external"
    return None, False


def save_media(obj, ctx, default_label):
    """Download a Notion-hosted file into the post's media folder; return its site path."""
    url, hosted = file_url(obj)
    if not url:
        return None
    if not hosted:
        return url
    ctx["media_count"] += 1
    stem = ctx["media_dir"] / f"{ctx['media_count']:02d}"
    path = download(url, stem)
    return f"{IMG_URL}/{ctx['slug']}/{path.name}"


def render_blocks(blocks, ctx):
    parts = []
    prev_type = None
    for b in blocks:
        md = render_block(b, ctx)
        if md is None or md == "":
            prev_type = b["type"]
            continue
        if parts and prev_type in LIST_TYPES and b["type"] == prev_type:
            parts.append("\n" + md)  # keep list items together (tight list)
        else:
            parts.append(("\n\n" if parts else "") + md)
        prev_type = b["type"]
    return "".join(parts)


def render_children(b, ctx):
    return render_blocks(b.get("_children", []), ctx)


def render_block(b, ctx):
    t = b["type"]
    v = b.get(t, {})
    rt = lambda: rich_text(v.get("rich_text", []), ctx)  # noqa: E731

    if t == "paragraph":
        text = guard_line_start(rt())
        kids = render_children(b, ctx)
        return "\n\n".join(x for x in (text, kids) if x)

    if t in ("heading_1", "heading_2", "heading_3", "heading_4"):
        # The post title is the page's h1, so Notion headings shift down one level.
        level = min(int(t[-1]) + 1, 6)
        head = "#" * level + " " + rt()
        kids = render_children(b, ctx)  # toggleable heading
        return "\n\n".join(x for x in (head, kids) if x)

    if t in LIST_TYPES:
        if t == "bulleted_list_item":
            marker = "- "
        elif t == "numbered_list_item":
            marker = "1. "
        else:
            marker = "- [x] " if v.get("checked") else "- [ ] "
        width = 3 if t == "numbered_list_item" else 2
        line = marker + (rt() or "&nbsp;")
        kids = render_children(b, ctx)
        if not kids:
            return line
        first_kid = b["_children"][0]["type"] if b.get("_children") else None
        sep = "\n" if first_kid in LIST_TYPES else "\n\n"
        return line + sep + indent(kids, width)

    if t == "quote":
        body = "\n\n".join(x for x in (guard_line_start(rt()), render_children(b, ctx)) if x)
        return blockquote(body)

    if t == "callout":
        body = "\n\n".join(x for x in (guard_line_start(rt()), render_children(b, ctx)) if x)
        return blockquote(body) + "\n{: .prompt-" + callout_prompt(v) + " }"

    if t == "code":
        code = rich_text(v.get("rich_text", []), plain=True)
        lang = (v.get("language") or "text").lower()
        lang = CODE_LANGS.get(lang, re.sub(r"[^a-z0-9_+-]", "", lang) or "text")
        fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", code)), default=0) + 1)
        caption = rich_text(v.get("caption", []), plain=True).replace("\n", " ").strip()
        out = f"{fence}{lang}\n{code}\n{fence}"
        return out + (f"\n\n*{escape(caption)}*" if caption else "")

    if t == "equation":
        ctx["math"] = True
        return "$$\n" + v.get("expression", "").strip() + "\n$$"

    if t == "divider":
        return "---"

    if t == "image":
        src = save_media(v, ctx, "image")
        if not src:
            return None
        caption = rich_text(v.get("caption", []), plain=True).replace("\n", " ").strip()
        out = f"![{escape(caption) or 'image'}]({src})"
        return out + (f"\n*{escape(caption)}*" if caption else "")  # Chirpy shows this as the caption

    if t in ("video", "pdf", "file", "audio"):
        src = save_media(v, ctx, t)
        if not src:
            return None
        label = rich_text(v.get("caption", []), plain=True) or v.get("name") or t.upper()
        return f"[{escape(label)}]({src})"

    if t in ("bookmark", "embed", "link_preview"):
        url = v.get("url")
        if not url:
            return None
        label = rich_text(v.get("caption", []), plain=True) or url
        return f"[{escape(label)}]({url})"

    if t == "table":
        rows = [r for r in b.get("_children", []) if r["type"] == "table_row"]
        if not rows:
            return None
        def cells(r):
            return [rich_text(c, ctx).replace("\n", " ") or " " for c in r["table_row"]["cells"]]
        width = v.get("table_width") or len(rows[0]["table_row"]["cells"])
        lines = []
        if v.get("has_column_header"):
            header, body = cells(rows[0]), rows[1:]
        else:
            header, body = [" "] * width, rows
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * width)
        for r in body:
            lines.append("| " + " | ".join(cells(r)) + " |")
        return "\n".join(lines)

    if t == "toggle":
        summary = rich_text(v.get("rich_text", []), plain=True)
        summary = summary.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        kids = render_children(b, ctx)
        return f'<details markdown="1">\n<summary>{summary}</summary>\n\n{kids}\n\n</details>'

    if t in ("column_list", "column", "synced_block", "template"):
        return render_children(b, ctx)

    # table_of_contents (Chirpy has its own), breadcrumb, child_page,
    # child_database, unsupported, ...: nothing to show on the blog.
    if t not in ("table_of_contents", "breadcrumb", "child_page", "child_database", "unsupported"):
        print(f"    note: skipped unsupported block type '{t}'")
    return None


# --------------------------------------------------------------------- posts


def prop(page, name):
    return page["properties"].get(name) or {}


def prop_text(page, name):
    p = prop(page, name)
    return rich_text(p.get(p.get("type"), []) or [], plain=True).strip() if p else ""


def prop_select(page, name):
    sel = prop(page, name).get("select")
    return sel["name"] if sel else None


def slugify(text):
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def post_date(page):
    """The Date property in KST; now if it is empty or in the future.

    Jekyll leaves out posts dated in the future, so such a post would not appear
    until some later build. Clamping to now publishes it right away.
    """
    now = dt.datetime.now(KST).replace(microsecond=0)
    d = (prop(page, P_DATE).get("date") or {}).get("start")
    if not d:
        return now
    if "T" not in d:
        parsed = dt.datetime.fromisoformat(d).replace(tzinfo=KST)
    else:
        parsed = dt.datetime.fromisoformat(d.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
    return min(parsed.astimezone(KST), now)


def existing_posts():
    """Map notion page id -> post file, for posts this script wrote before."""
    found = {}
    for f in POSTS_DIR.glob("*.md"):
        m = re.search(r"^notion_id:\s*([0-9a-zA-Z-]+)", f.read_text(encoding="utf-8"), re.M)
        if m:
            found[m.group(1)] = f
    return found


def slug_of(post_file):
    return post_file.stem[11:]  # strip "YYYY-MM-DD-"


def yaml_str(s):
    return json.dumps(s, ensure_ascii=False)  # a JSON string is a valid YAML string


def build_post(page, old_files):
    page_id = page["id"]
    title = prop_text(page, P_TITLE) or "Untitled"
    slug = slugify(prop_text(page, P_SLUG)) or slugify(title) or page_id.replace("-", "")[:8]
    date = post_date(page)

    # Re-syncing replaces the old file and images, even if the slug or date changed.
    old = old_files.get(page_id)
    if old:
        shutil.rmtree(IMG_DIR / slug_of(old), ignore_errors=True)
        old.unlink()
    clash = [f for f in POSTS_DIR.glob(f"*-{slug}.md") if slug_of(f) == slug]
    if clash:
        raise RuntimeError(f"slug '{slug}' is already used by {clash[0].name}; set a different Slug in Notion")

    media_dir = IMG_DIR / slug
    shutil.rmtree(media_dir, ignore_errors=True)
    ctx = {"math": False, "slug": slug, "media_dir": media_dir, "media_count": 0}
    body = render_blocks(block_tree(page_id), ctx)

    categories = [c for c in (prop_select(page, P_CATEGORY), prop_select(page, P_SUBCATEGORY)) if c]
    tags = [t["name"] for t in prop(page, P_TAGS).get("multi_select", [])]
    description = prop_text(page, P_DESCRIPTION)

    fm = [
        "---",
        f"title: {yaml_str(title)}",
        f"date: {date.strftime('%Y-%m-%d %H:%M:%S %z')}",
        f"categories: [{', '.join(yaml_str(c) for c in categories)}]",
        f"tags: [{', '.join(yaml_str(t.lower()) for t in tags)}]",
    ]
    if description:
        fm.append(f"description: {yaml_str(description)}")
    if ctx["math"]:
        fm.append("math: true")
    fm += [
        "render_with_liquid: false  # text like {{ }} in posts is shown as is",
        f"notion_id: {page_id}  # written by tools/notion_sync.py; edit the post in Notion",
        "---",
    ]

    path = POSTS_DIR / f"{date.strftime('%Y-%m-%d')}-{slug}.md"
    path.write_text("\n".join(fm) + "\n\n" + body.rstrip() + "\n", encoding="utf-8")
    return path


def cmd_sync(state_file):
    data_source = os.environ["NOTION_DATA_SOURCE_ID"]
    pages = ready_pages(data_source)
    print(f"{len(pages)} page(s) marked {READY} in Notion")
    old_files = existing_posts()
    done, failed = [], []
    for page in pages:
        title = prop_text(page, P_TITLE) or page["id"]
        try:
            path = build_post(page, old_files)
            print(f"  ✓ {title} -> {path.relative_to(ROOT)}")
            done.append(page["id"])
        except Exception as e:  # keep going; report at the end
            print(f"  ✗ {title}: {e}")
            failed.append(title)
    Path(state_file).write_text(json.dumps(done))
    if failed:
        print(f"{len(failed)} page(s) failed; they stay {READY} in Notion.")
        return 1
    return 0


def cmd_mark_published(state_file):
    ids = json.loads(Path(state_file).read_text()) if Path(state_file).exists() else []
    for page_id in ids:
        api("PATCH", f"/pages/{page_id}", {"properties": {P_STATUS: {"select": {"name": PUBLISHED}}}})
    print(f"Marked {len(ids)} page(s) {PUBLISHED} in Notion")
    return 0


def main(argv):
    state_file = os.environ.get("SYNC_STATE_FILE", "notion-sync-state.json")
    if argv[1:] == ["sync"]:
        return cmd_sync(state_file)
    if argv[1:] == ["mark-published"]:
        return cmd_mark_published(state_file)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
