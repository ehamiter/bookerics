import os
import re
import shutil
import sys
import tempfile
import aiohttp
import aiofiles
from datetime import datetime, timezone
from importlib.util import find_spec
from typing import Any, Dict, List, Tuple, Optional
import asyncio
import json
import sqlite3
from xml.sax.saxutils import escape
from contextlib import contextmanager
import threading
import encodings.idna  # noqa: F401 - eagerly register the "idna" codec (see below)
import asyncssh

# When asyncssh connects, asyncio resolves the hostname with socket.getaddrinfo,
# which IDNA-encodes str hosts via "hostname".encode("idna"). asyncio runs that
# resolution inside a thread-pool executor, so the first-ever, lazy import of the
# stdlib "idna" codec happens off the main thread and can race with the import
# lock, surfacing as "LookupError: unknown encoding: idna". Importing the codec
# module here (on the main thread, at startup) registers it up front, and the
# warmup call below forces it into the codec registry cache so the threaded
# resolver never has to load it.
"warmup".encode("idna")

from .constants import (
    BOOKMARK_NAME,
    LOCAL_BACKUP_PATH,
    RSS_METADATA,
    FEEDS_DIR,
    BOOKERICS_SERVER,
    BOOKERICS_USERNAME,
    BOOKERICS_PASSWORD,
    BOOKERICS_BASE_URL,
    BOOKERICS_FEEDS_PATH,
    BOOKERICS_INDEX_PATH,
    BOOKERICS_THUMBNAILS_PATH,
)

from .utils import logger
from .cache import cache


Bookmark = Dict[str, Any]


def clean_html(raw_html):
    return re.sub(r"<.*?>", "", raw_html)


def safe_escape(text):
    return escape(clean_html(text), {'"': "&quot;", "'": "&apos;"})


# DB setup
DB_PATH = f"./{BOOKMARK_NAME}s.db"

# Global connection storage per thread
_connection = threading.local()


@contextmanager
def get_db_connection():
    """Get a database connection for the current thread."""
    if not hasattr(_connection, "db"):
        _connection.db = sqlite3.connect(DB_PATH)
        _connection.db.row_factory = sqlite3.Row

    try:
        yield _connection.db
    except Exception as e:
        _connection.db.rollback()
        raise e


async def upload_file_via_sftp(local_path: str, remote_path: str) -> bool:
    """Upload a file to web hosting via SFTP. Returns True when the file landed."""
    if not all([BOOKERICS_SERVER, BOOKERICS_USERNAME, BOOKERICS_PASSWORD]):
        logger.error("💥 Web hosting credentials not configured")
        return False

    if not os.path.exists(local_path):
        logger.error(f"💥 Nothing to upload; {local_path} does not exist")
        return False

    try:
        async with asyncssh.connect(
            BOOKERICS_SERVER,
            username=BOOKERICS_USERNAME,
            password=BOOKERICS_PASSWORD,
            known_hosts=None,
        ) as conn:
            async with conn.start_sftp_client() as sftp:
                await sftp.put(local_path, remote_path)
                logger.info(f"⬆️ Uploaded {local_path} to {remote_path}")
                return True
    except Exception as e:
        logger.error(f"💥 Error uploading {local_path} via SFTP: {e}")
        return False


def _column_exists(table: str, column: str) -> bool:
    """Check if a column exists in a table."""
    with get_db_connection() as conn:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return any(r[1] == column for r in rows)


def migrate_db():
    """Run database migrations."""
    with get_db_connection() as conn:
        if not _column_exists("bookmarks", "archive_url"):
            conn.execute("ALTER TABLE bookmarks ADD COLUMN archive_url TEXT")
            conn.commit()
            logger.info("🧱 Added archive_url column to bookmarks")


def load_db_on_startup():
    logger.info("🔖 Bookerics starting up…")

    # Test the connection
    with get_db_connection() as conn:
        conn.execute("SELECT 1")

    migrate_db()
    logger.info("☑️ Database loaded!")


def execute_query(query: str, params: Tuple = ()) -> Any:
    with get_db_connection() as connection:
        cursor = connection.cursor()

        try:
            cursor.execute(query, params)
            result = cursor.fetchall()
            last_row_id = cursor.lastrowid
            connection.commit()
            return result, last_row_id
        except Exception as e:
            logger.error(
                f"💥 Error executing query: {query}\nParams: {params}\nException: {e}"
            )
            raise


def fetch_data(query: str, params: tuple = ()) -> List[Bookmark]:
    rows, _ = execute_query(query, params)
    bookmarks = []
    for row in rows:
        if len(row) == 9:
            (
                id,
                title,
                url,
                thumbnail_url,
                description,
                tags_json,
                archive_url,
                created_at,
                updated_at,
            ) = row
            try:
                tags = json.loads(tags_json) if tags_json else []
                if tags == [""]:
                    tags = []
            except json.JSONDecodeError:
                tags = []
            bookmarks.append(
                {
                    "id": id,
                    "title": title,
                    "url": url,
                    "thumbnail_url": thumbnail_url,
                    "description": description,
                    "tags": tags,
                    "archive_url": archive_url,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        elif len(row) == 8:
            # Backward compatibility for old queries
            (
                id,
                title,
                url,
                thumbnail_url,
                description,
                tags_json,
                created_at,
                updated_at,
            ) = row
            try:
                tags = json.loads(tags_json) if tags_json else []
                if tags == [""]:
                    tags = []
            except json.JSONDecodeError:
                tags = []
            bookmarks.append(
                {
                    "id": id,
                    "title": title,
                    "url": url,
                    "thumbnail_url": thumbnail_url,
                    "description": description,
                    "tags": tags,
                    "archive_url": None,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            )
        else:
            logger.error(f"💥 Unexpected row format: {row}")
    return bookmarks


def fetch_bookmarks(kind: str, page: int = 1, per_page: int = 25) -> List[Bookmark]:
    bq = "SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at FROM bookmarks "
    offset = (page - 1) * per_page

    queries = {
        "newest": f"{bq} ORDER BY created_at DESC, updated_at DESC LIMIT {per_page} OFFSET {offset};",
        "oldest": f"{bq} ORDER BY created_at ASC, updated_at ASC LIMIT {per_page} OFFSET {offset};",
        "untagged": f"{bq} WHERE tags IS NULL OR tags = '[]' OR tags = '[\"\"]' ORDER BY created_at DESC, updated_at DESC LIMIT {per_page} OFFSET {offset};",
    }
    query = queries.get(kind, queries["newest"])
    return fetch_data(query)


def fetch_bookmarks_all(kind: str) -> List[Bookmark]:
    """Fetch all bookmarks without pagination - for compatibility with existing code that needs all bookmarks"""
    bq = "SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at FROM bookmarks "
    queries = {
        "newest": f"{bq} ORDER BY created_at DESC, updated_at DESC;",
        "oldest": f"{bq} ORDER BY created_at ASC, updated_at ASC;",
        "untagged": f"{bq} WHERE tags IS NULL OR tags = '[]' OR tags = '[\"\"]' ORDER BY created_at DESC, updated_at DESC;",
    }
    query = queries.get(kind, queries["newest"])
    return fetch_data(query)


def get_bookmark_count(kind: str = "newest") -> int:
    """Get count of bookmarks efficiently using cache."""
    if kind == "newest":
        cached = cache.get_total_count()
        if cached is not None:
            return cached
        with get_db_connection() as conn:
            result = conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()
            count = result[0] if result else 0
            cache.set_total_count(count)
            return count
    elif kind == "untagged":
        cached = cache.get_untagged_count()
        if cached is not None:
            return cached
        with get_db_connection() as conn:
            result = conn.execute(
                "SELECT COUNT(*) FROM bookmarks WHERE tags IS NULL OR tags = '[]' OR tags = '[\"\"]'"
            ).fetchone()
            count = result[0] if result else 0
            cache.set_untagged_count(count)
            return count
    else:
        # For other kinds, fall back to counting all bookmarks
        with get_db_connection() as conn:
            result = conn.execute("SELECT COUNT(*) FROM bookmarks").fetchone()
            return result[0] if result else 0


def search_bookmarks(query: str, page: int = 1, per_page: int = 25) -> List[Bookmark]:
    print(
        f"🔍 SEARCH_BOOKMARKS: Searching for query: '{query}', page: {page}, per_page: {per_page}"
    )
    search_query = f"%{query}%"
    offset = (page - 1) * per_page
    sql_query = """
    SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at
    FROM bookmarks
    WHERE title LIKE ?
    OR url LIKE ?
    OR description LIKE ?
    OR tags LIKE ?
    ORDER BY created_at DESC, updated_at DESC
    LIMIT ? OFFSET ?;
    """
    print(
        f"🔍 SEARCH_BOOKMARKS: Executing SQL with search_query: '{search_query}', limit: {per_page}, offset: {offset}"
    )
    results = fetch_data(
        sql_query,
        (search_query, search_query, search_query, search_query, per_page, offset),
    )
    print(f"🔍 SEARCH_BOOKMARKS: Found {len(results)} bookmarks")
    return results


def search_bookmarks_all(query: str) -> List[Bookmark]:
    """Search all bookmarks without pagination - for compatibility and getting total count"""
    print(f"🔍 SEARCH_BOOKMARKS_ALL: Searching for query: '{query}' (no pagination)")
    search_query = f"%{query}%"
    sql_query = """
    SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at
    FROM bookmarks
    WHERE title LIKE ?
    OR url LIKE ?
    OR description LIKE ?
    OR tags LIKE ?
    ORDER BY created_at DESC, updated_at DESC;
    """
    print(f"🔍 SEARCH_BOOKMARKS_ALL: Executing SQL with search_query: '{search_query}'")
    results = fetch_data(
        sql_query, (search_query, search_query, search_query, search_query)
    )
    print(f"🔍 SEARCH_BOOKMARKS_ALL: Found {len(results)} bookmarks")
    return results


def fetch_unique_tags(kind: str = "frequency") -> List[Dict[str, Any]]:
    query = ""
    if kind == "frequency":
        query = """
        SELECT json_each.value, COUNT(*) as frequency
        FROM bookmarks, json_each(bookmarks.tags)
        WHERE json_each.value IS NOT NULL
          AND json_each.value != ''
          AND json_each.value != '[""]'
        GROUP BY json_each.value
        ORDER BY frequency DESC;
        """
    elif kind == "newest":
        query = """
        SELECT DISTINCT json_each.value
        FROM bookmarks, json_each(bookmarks.tags)
        WHERE json_each.value IS NOT NULL
          AND json_each.value != ''
          AND json_each.value != '[""]'
        ORDER BY bookmarks.updated_at DESC, bookmarks.created_at DESC;
        """
    rows, _ = execute_query(query)
    if kind == "frequency":
        return [{"tag": row[0], "frequency": row[1]} for row in rows]
    else:
        return [{"tag": row[0]} for row in rows]


def fetch_bookmarks_by_tag(tag: str) -> List[Bookmark]:
    query = """
    SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at
    FROM bookmarks
    WHERE ? IN (SELECT value FROM json_each(bookmarks.tags))
    ORDER BY updated_at DESC, created_at DESC;
    """
    return fetch_data(query, (tag,))


async def delete_bookmark_by_id(bookmark_id: int) -> None:
    await execute_query_async("DELETE FROM bookmarks WHERE id = ?", (bookmark_id,))
    cache.invalidate()

    schedule_feed_publish()


def backup_bookerics_db():
    if LOCAL_BACKUP_PATH and not os.path.exists(LOCAL_BACKUP_PATH):
        os.makedirs(LOCAL_BACKUP_PATH)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    if LOCAL_BACKUP_PATH:
        backup_file_path = os.path.join(
            LOCAL_BACKUP_PATH, f"{BOOKMARK_NAME}s_backup_{timestamp}.db"
        )
        if os.path.exists(DB_PATH):
            shutil.copy(DB_PATH, backup_file_path)
            logger.info(f"✅ Backup successful: {backup_file_path}")

            # Prune old backups, keeping the 10 most recent
            backups = sorted(
                [
                    os.path.join(LOCAL_BACKUP_PATH, f)
                    for f in os.listdir(LOCAL_BACKUP_PATH)
                    if f.endswith(".db")
                ],
                key=os.path.getmtime,
                reverse=True,
            )
            for old_backup in backups[10:]:
                os.remove(old_backup)
                logger.info(f"🗑️ Pruned old backup: {old_backup}")


async def schedule_upload_to_hosting():
    """Full sync of every local feed file. Used by the manual update endpoint."""
    logger.info("🚀 Scheduling hosting upload...")
    try:
        if FEEDS_DIR and os.path.exists(FEEDS_DIR):
            for feed_file in os.listdir(FEEDS_DIR):
                if feed_file.endswith(".xml") or feed_file.endswith(".xsl"):
                    local_path = os.path.join(FEEDS_DIR, feed_file)
                    remote_path = f"{BOOKERICS_FEEDS_PATH}/{feed_file}"
                    await upload_file_via_sftp(local_path, remote_path)
            await publish_index_page(force=True)
        logger.info("✅ Hosting upload complete.")
    except Exception as e:
        logger.error(f"💥 Hosting upload failed: {e}")


# A single bookmark add fires several independent updates (thumbnail, AI tags, AI
# description, archive URL), and each one used to regenerate and re-upload the feed
# immediately. Requests are coalesced into one trailing publish instead.
FEED_PUBLISH_DEBOUNCE_SECONDS = 5.0

_feed_publish_task: Optional["asyncio.Task[None]"] = None
_feed_publish_deadline: float = 0.0


def schedule_feed_publish(delay: float = FEED_PUBLISH_DEBOUNCE_SECONDS) -> None:
    """Publish the main feed once, `delay` seconds after the last request."""
    global _feed_publish_task, _feed_publish_deadline

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        logger.warning("🗓️ No running event loop; skipping feed publish")
        return

    _feed_publish_deadline = max(_feed_publish_deadline, loop.time() + delay)

    if _feed_publish_task is None or _feed_publish_task.done():
        _feed_publish_task = loop.create_task(_feed_publish_worker())
        logger.info(f"🗓️ Feed publish scheduled in {delay:.0f}s")


async def _feed_publish_worker() -> None:
    global _feed_publish_task

    loop = asyncio.get_running_loop()
    try:
        while True:
            remaining = _feed_publish_deadline - loop.time()
            if remaining > 0:
                await asyncio.sleep(remaining)
                continue

            try:
                await update_main_rss_feed()
            except Exception as e:
                logger.error(f"💥 Feed publish failed: {e}")

            # Anything requested while we were publishing pushes the deadline out
            # again, so loop around instead of dropping those changes.
            if loop.time() >= _feed_publish_deadline:
                return
    finally:
        _feed_publish_task = None


async def schedule_thumbnail_fetch_and_save(bookmark: Bookmark) -> None:
    img_url = await get_bookmark_thumbnail_image(bookmark)
    if img_url:
        # The thumbnail rides along in the feed as an <enclosure>.
        schedule_feed_publish()


def verify_table_structure(table_name: str = "bookmarks") -> List[Dict[str, Any]]:
    query = f"PRAGMA table_info({table_name})"
    rows, _ = execute_query(query)
    return [{"name": row[1], "type": row[2]} for row in rows]


async def get_file_size(url: str) -> int:
    try:
        async with aiohttp.ClientSession() as session:
            print(f"Requesting HEAD for URL: {url}")  # Debug print
            async with session.head(url) as response:
                file_size = response.headers.get("Content-Length")
                if file_size:
                    return int(file_size)
                else:
                    raise ValueError("Could not retrieve file size.")
    except Exception as e:
        logger.error(f"Error getting file size for {url}: {e}")
        return -1


async def update_main_rss_feed() -> None:
    """Update the main RSS feed with all bookmarks"""
    all_bookmarks = fetch_bookmarks_all(kind="newest")
    await create_feed(tag=None, bookmarks=all_bookmarks, publish=True)


# index.html renders the RSS feed client-side with plain DOM APIs (no XSLT, which
# Chrome no longer supports). It never changes between publishes, so it is only
# uploaded when its content actually differs.
INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>bookerics</title>
    <link rel="alternate" type="application/rss+xml" title="bookerics" href="/feeds/rss.xml">
    <style>
      body {
        text-rendering: optimizeLegibility;
        -webkit-font-smoothing: antialiased;
        -moz-osx-font-smoothing: grayscale;
        margin: 0;
        color: rgba(0,0,0,.86);
        font: 16px/1.42 -apple-system, BlinkMacSystemFont, Helvetica Neue, PingFang SC, Hiragino Sans GB, Droid Sans Fallback, Microsoft YaHei, sans-serif;
      }
      img { max-width: 100%; }
      .inner { max-width: 800px; margin: 0 auto; padding: 0 20px; box-sizing: border-box; }
      .head { padding-top: 40px; padding-bottom: 40px; }
      .head_logo { float: left; width: 120px; height: 120px; margin-right: 20px; }
      .head_main { overflow: hidden; }
      .head h1 { font-size: 36px; font-weight: 400; margin: 0; color: #000; }
      .head p { margin: 0 0 10px; font-size: 18px; font-weight: 300; color: #9ea0a6; }
      .head code { font-size: 11px; word-break: break-all; line-height: 1.2; }
      .item_meta { font-size: 14px; color: #9ea0a6; }
      .item a { color: rgba(0,0,0,.98); text-decoration: none; }
      .item > h2 { margin: 0; }
      .bookerics-foot { border-top: 1px solid rgba(0,0,0,.04); padding: 10px 20px; }
      .bookerics-foot .title {
        text-decoration: none; text-transform: uppercase; font-size: 16px;
        font-weight: 900; color: rgba(0,0,0,.2); letter-spacing: .02em; margin-right: 1em;
      }
      div.item.inner {
        background-color: #ffffff11;
        padding: 20px;
        margin: 20px auto;
        border: 1px solid #e0e0e0;
        box-shadow: 0 4px 8px rgba(0, 0, 0, 0.1), 0 2px 4px rgba(0, 0, 0, 0.06);
        border-radius: 8px;
        transition: transform 0.2s ease-in-out, box-shadow 0.2s ease-in-out;
        overflow: hidden;
      }
      div.item.inner:hover {
        transform: translateY(-5px);
        box-shadow: 0 8px 16px rgba(0, 0, 0, 0.2), 0 4px 8px rgba(0, 0, 0, 0.1);
      }
      div.item.inner img.item {
        width: 100%;
        max-width: 715px;
        height: auto;
        border-radius: 6px;
        margin: 15px auto;
        box-shadow: 0 2px 6px rgba(0, 0, 0, 0.1);
        display: block;
      }
      div.item.inner .tag {
        display: inline-block;
        background-color: #2b2b2b;
        color: #e0e0e0;
        padding: 2px 6px;
        border-radius: 4px;
        margin-right: 4px;
        margin-bottom: .5em;
        line-height: 1.5em;
        font-family: monospace;
        border: 1px solid #000;
        text-transform: lowercase;
        letter-spacing: 0.5px;
        box-shadow: -1px 1px 2px rgba(0, 0, 0, 0.5);
      }
      .status { color: #9ea0a6; padding: 40px 20px; }
    </style>
</head>
<body>
    <div id="out"><p class="status inner">loading&hellip;</p></div>
    <script>
    // Renders /feeds/rss.xml with plain DOM APIs. This used to go through
    // XSLTProcessor, which Chrome has removed.
    (function () {
      var BOOKERICS_NS = 'https://bookerics.com/rss';

      function el(tag, attrs, children) {
        var node = document.createElement(tag);
        Object.keys(attrs || {}).forEach(function (k) { node.setAttribute(k, attrs[k]); });
        (children || []).forEach(function (c) {
          if (c == null) return;
          node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
        });
        return node;
      }

      function childText(parent, name) {
        for (var i = 0; i < parent.children.length; i++) {
          if (parent.children[i].localName === name && !parent.children[i].namespaceURI) {
            return parent.children[i].textContent.trim();
          }
        }
        return '';
      }

      function childrenNamed(parent, name) {
        return Array.prototype.filter.call(parent.children, function (c) {
          return c.localName === name && !c.namespaceURI;
        });
      }

      function render(xml) {
        var channel = xml.querySelector('rss > channel');
        if (!channel) throw new Error('No <channel> in feed');

        var out = document.createDocumentFragment();
        var title = childText(channel, 'title');
        if (title) document.title = title;

        var head = el('div', { 'class': 'head inner' });
        var image = childrenNamed(channel, 'image')[0];
        if (image) {
          head.appendChild(el('a', { 'class': 'head_logo', href: childText(image, 'link') }, [
            el('img', { src: childText(image, 'url'), title: title })
          ]));
        }
        head.appendChild(el('div', { 'class': 'head_main' }, [
          el('h1', {}, [title]),
          el('p', {}, [childText(channel, 'description')]),
          el('p', {}, [el('small', {}, [el('code', {}, [childText(channel, 'link') + '/feeds/rss.xml'])])])
        ]));
        out.appendChild(head);

        childrenNamed(channel, 'item').forEach(function (item) {
          var humanDate = item.getElementsByTagNameNS(BOOKERICS_NS, 'humanDate')[0];
          var enclosure = childrenNamed(item, 'enclosure')[0];
          var encUrl = enclosure && enclosure.getAttribute('url');
          var tags = childrenNamed(item, 'category').map(function (c) {
            return el('span', { 'class': 'tag' }, [c.textContent.trim()]);
          });

          out.appendChild(el('div', { 'class': 'item inner' }, [
            el('div', { 'class': 'item_meta' }, [
              el('span', {}, [humanDate ? humanDate.textContent.trim() : childText(item, 'pubDate')])
            ]),
            el('h2', {}, [
              el('a', { target: '_blank', rel: 'noopener', href: childText(item, 'link') }, [childText(item, 'title')])
            ]),
            el('p', {}, [childText(item, 'description')]),
            encUrl ? el('img', { 'class': 'item', src: encUrl, loading: 'lazy', alt: '' }) : null,
            tags.length ? el('p', {}, [el('small', {}, tags)]) : null
          ]));
        });

        out.appendChild(el('div', { 'class': 'bookerics-foot' }, [
          el('a', { 'class': 'title', href: 'https://bookerics.com' }, ['bookerics'])
        ]));
        return out;
      }

      var target = document.getElementById('out');
      fetch('/feeds/rss.xml', { credentials: 'include', cache: 'no-cache' })
        .then(function (res) {
          if (!res.ok) throw new Error('HTTP ' + res.status + ' loading feed');
          return res.text();
        })
        .then(function (text) {
          var xml = new DOMParser().parseFromString(text, 'application/xml');
          var err = xml.getElementsByTagName('parsererror')[0];
          if (err) throw new Error('Feed XML did not parse: ' + err.textContent);
          var frag = render(xml);
          target.textContent = '';
          target.appendChild(frag);
        })
        .catch(function (e) {
          console.error(e);
          target.textContent = '';
          target.appendChild(el('p', { 'class': 'status inner' }, ['Could not load feed: ' + e.message]));
        });
    })();
    </script>
</body>
</html>"""

_index_html_uploaded = False


async def publish_index_page(force: bool = False) -> None:
    """Write feeds/index.html locally and upload it if it changed."""
    global _index_html_uploaded

    index_path = os.path.join(FEEDS_DIR, "index.html")
    try:
        async with aiofiles.open(index_path) as f:
            unchanged = (await f.read()) == INDEX_HTML
    except FileNotFoundError:
        unchanged = False

    if not unchanged:
        async with aiofiles.open(index_path, "w") as f:
            await f.write(INDEX_HTML)

    if unchanged and _index_html_uploaded and not force:
        return

    if await upload_file_via_sftp(index_path, BOOKERICS_INDEX_PATH):
        _index_html_uploaded = True
        logger.info(f"✅ Index page uploaded to {BOOKERICS_INDEX_PATH}")


async def create_feed(
    tag: Optional[str], bookmarks: List[Bookmark], publish: bool = False
) -> None:
    logger.info("🗂️ Creating main RSS feed")
    if FEEDS_DIR and not os.path.exists(FEEDS_DIR):
        os.makedirs(FEEDS_DIR)
    feed_content = create_rss_feed(bookmarks, tag)
    feed_filename = f"rss-{tag}.xml" if tag else "rss.xml"
    if FEEDS_DIR:
        feed_path = os.path.join(FEEDS_DIR, feed_filename)
        async with aiofiles.open(feed_path, "w") as f:
            await f.write(feed_content)
        logger.info(f"✅ Main RSS feed created at {feed_path}")

        if publish:
            remote_path = f"{BOOKERICS_FEEDS_PATH}/{feed_filename}"
            await upload_file_via_sftp(feed_path, remote_path)
            await publish_index_page()
    return


async def execute_query_async(query: str, params: tuple = ()):
    loop = asyncio.get_event_loop()
    await loop.run_in_executor(None, lambda: execute_query(query, params))


async def fetch_bookmark_by_id(id: str) -> Optional[Bookmark]:
    query = "SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at FROM bookmarks WHERE id = ?"
    results = fetch_data(query, (id,))
    return results[0] if results else None


async def fetch_bookmark_by_url(url: str) -> Optional[Bookmark]:
    query = "SELECT id, title, url, thumbnail_url, description, tags, archive_url, created_at, updated_at FROM bookmarks WHERE url = ?"
    results = fetch_data(query, (url,))
    return results[0] if results else None


async def wait_for_thumbnail(
    bookmark_id: int, max_retries: int = 5
) -> Optional[Bookmark]:
    for i in range(max_retries):
        bookmark = await fetch_bookmark_by_id(str(bookmark_id))
        if bookmark and bookmark.get("thumbnail_url"):
            return bookmark
        await asyncio.sleep(1)  # Wait 1 second between attempts
    return None


async def create_bookmark(
    title: str,
    url: str,
    description: str,
    tags: List[str],
) -> Optional[int]:
    tags_json = json.dumps(tags)
    created_at = datetime.now(timezone.utc).isoformat()
    query = """
    INSERT INTO bookmarks (title, url, description, tags, created_at, updated_at)
    VALUES (?, ?, ?, ?, ?, ?)
    """
    try:
        _, last_row_id = execute_query(
            query,
            (title, url, description, tags_json, created_at, created_at),
        )

        if last_row_id is not None:
            bookmark_id = last_row_id
            cache.invalidate()
            logger.info(f"✅ Created bookmark with ID: {bookmark_id}")

            new_bookmark = await fetch_bookmark_by_id(str(bookmark_id))
            if new_bookmark:
                await schedule_thumbnail_fetch_and_save(new_bookmark)
                # Archive the URL in the background (non-blocking)
                asyncio.create_task(archive_and_update(bookmark_id, url))

            # Update the main RSS feed with all bookmarks
            schedule_feed_publish()

            return bookmark_id
        else:
            logger.error("💥 Failed to retrieve last inserted ID.")
            return None
    except Exception as e:
        logger.error(f"💥 Error creating bookmark: {e}")
        return None


async def update_bookmark_thumbnail_url(bookmark_id: int, img_url: str):
    query = """
    UPDATE bookmarks
    SET thumbnail_url = ?, updated_at = ?
    WHERE id = ?
    """
    updated_at = datetime.now(timezone.utc).isoformat()
    await execute_query_async(query, (img_url, updated_at, bookmark_id))
    logger.info(f"🖼️ Thumbnail URL updated for bookmark {bookmark_id}")


async def update_bookmark_description(id: str, description: str, update_feed: bool = True):
    query = """
    UPDATE bookmarks
    SET description = ?, updated_at = ?
    WHERE id = ?
    """
    updated_at = datetime.now(timezone.utc).isoformat()
    await execute_query_async(query, (description, updated_at, id))
    logger.info(f"📝 Description updated for bookmark {id}")

    if update_feed:
        schedule_feed_publish()


async def update_bookmark_title(id: str, title: str):
    query = """
    UPDATE bookmarks
    SET title = ?, updated_at = ?
    WHERE id = ?
    """
    updated_at = datetime.now(timezone.utc).isoformat()
    await execute_query_async(query, (title, updated_at, id))
    logger.info(f"✏️ Title updated for bookmark {id}")

    # Update the main RSS feed
    schedule_feed_publish()


async def update_bookmark_tags(id: str, tags: List[str], update_feed: bool = True):
    # Filter out empty tags
    tags = [tag for tag in tags if tag.strip()]
    tags_json = json.dumps(tags)

    query = "UPDATE bookmarks SET tags = ?, updated_at = ? WHERE id = ?"
    updated_at = datetime.now(timezone.utc).isoformat()
    await execute_query_async(query, (tags_json, updated_at, id))
    cache.invalidate()
    logger.info(f"🏷️ Tags updated for bookmark {id}")

    if update_feed:
        schedule_feed_publish()


async def archive_url_for(target_url: str) -> Optional[str]:
    """Submit a URL to archive.ph and return the archive URL."""
    if not target_url or not target_url.startswith(("http://", "https://")):
        return None

    timeout = aiohttp.ClientTimeout(total=30)
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }

    try:
        async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
            # First, check if the URL is already archived
            logger.info(f"🗄️ Checking if {target_url} is already archived...")
            async with session.get(
                f"https://archive.ph/newest/{target_url}", allow_redirects=True
            ) as check_resp:
                check_url = str(check_resp.url)
                # If we're redirected away from /newest/, it means it's already archived
                if "archive.ph/" in check_url and "/newest/" not in check_url:
                    logger.info(f"🗄️ Already archived: {check_url}")
                    return check_url

            # If not archived, submit it
            logger.info(f"🗄️ Submitting {target_url} to archive.ph...")
            async with session.post(
                "https://archive.ph/submit/",
                data={"url": target_url, "anyway": "1"},
                allow_redirects=True,
            ) as resp:
                final_url = str(resp.url)

                # Check for rate limiting
                if resp.status == 429:
                    logger.warning(f"🗄️ Rate limited by archive.ph for {target_url}")
                    return None

                # Validate that we got a proper archive URL, not the submit page
                if "archive.ph/submit" in final_url:
                    logger.warning(
                        f"🗄️ archive.ph returned submit page (status {resp.status}) for {target_url}"
                    )
                    return None

                logger.info(f"🗄️ Archived {target_url} -> {final_url}")
                return final_url
    except Exception as e:
        logger.warning(f"🗄️ archive.ph submission failed for {target_url}: {e}")
        return None


async def update_bookmark_archive_url(bookmark_id: int, archive_url: str) -> None:
    """Update the archive URL for a bookmark."""
    query = "UPDATE bookmarks SET archive_url = ?, updated_at = ? WHERE id = ?"
    updated_at = datetime.now(timezone.utc).isoformat()
    await execute_query_async(query, (archive_url, updated_at, bookmark_id))
    logger.info(f"🗄️ Archive URL stored for bookmark {bookmark_id}")


async def archive_and_update(bookmark_id: int, url: str) -> None:
    """Archive a URL and update the bookmark with the archive URL."""
    # Add a small delay to avoid rate limiting
    await asyncio.sleep(2)

    archive_url = await archive_url_for(url)
    if archive_url:
        # archive_url is not part of the feed, so there is nothing to re-publish.
        await update_bookmark_archive_url(bookmark_id, archive_url)
    else:
        logger.info(
            f"🗄️ Skipping archive for bookmark {bookmark_id} due to rate limit or error"
        )


def _resolve_executable(name: str) -> Optional[str]:
    """Locate a console script, falling back to the running interpreter's bin dir.

    Under launchd (see the README's plist) PATH is trimmed to the system dirs, so
    the virtualenv's bin directory is not searchable and a bare
    create_subprocess_exec("shot-scraper") dies with "[Errno 2] No such file or
    directory". sys.executable always points into the venv we were started with,
    so its sibling scripts are the reliable lookup.
    """
    found = shutil.which(name)
    if found:
        return found

    candidate = os.path.join(os.path.dirname(sys.executable), name)
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate

    return None


def _module_command(module: str) -> Optional[List[str]]:
    """Return a `python -m module` command if that module is runnable."""
    try:
        if find_spec(f"{module}.__main__") is None:
            return None
    except (ImportError, ValueError, ModuleNotFoundError):
        return None
    return [sys.executable, "-m", module]


def _shot_scraper_command() -> Optional[List[str]]:
    executable = _resolve_executable("shot-scraper")
    if executable:
        return [executable]
    return _module_command("shot_scraper")


def _playwright_install_command() -> Optional[List[str]]:
    executable = _resolve_executable("playwright")
    if executable:
        return [executable, "install", "chromium"]
    command = _module_command("playwright")
    if command:
        return command + ["install", "chromium"]
    return None


async def _run_shot_scraper(command: List[str], url: str, output_path: str) -> Tuple[int, str]:
    """Run shot-scraper for a URL, returning (returncode, stderr)."""
    process = await asyncio.create_subprocess_exec(
        *command,
        "shot",
        url,
        "-o",
        output_path,
        "--width",
        "1280",
        "--height",
        "720",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await process.communicate()
    return process.returncode or 0, stderr.decode(errors="replace").strip()


async def get_bookmark_thumbnail_image(bookmark: dict) -> str:
    if isinstance(bookmark, dict) and "thumbnail_url" in bookmark:
        img_url = bookmark["thumbnail_url"]
    else:
        logger.error(f"💥 Bookmark is not a valid dictionary: {bookmark}")
        return ""

    if img_url:
        logger.info(
            f"🎉 Found existing thumbnail URL for bookmark id {bookmark['id']}."
        )
        return img_url

    logger.info(f"🐕 Generating thumbnail for bookmark id {bookmark['id']}... ")

    command = _shot_scraper_command()
    if not command:
        logger.error(
            "💥 shot-scraper was not found; install it in the app's environment "
            "(`uv sync`) so thumbnails can be generated"
        )
        return ""

    thumbnail_filename = f"{bookmark['id']}.jpg"
    local_path = os.path.join(tempfile.gettempdir(), thumbnail_filename)
    remote_path = f"{BOOKERICS_THUMBNAILS_PATH}/{thumbnail_filename}"

    try:
        returncode, stderr = await _run_shot_scraper(
            command, bookmark["url"], local_path
        )

        if returncode != 0 and "Executable doesn't exist" in stderr:
            install_command = _playwright_install_command()
            if install_command:
                logger.info("🎭 Installing Playwright browsers...")
                install_process = await asyncio.create_subprocess_exec(
                    *install_command,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await install_process.communicate()
                returncode, stderr = await _run_shot_scraper(
                    command, bookmark["url"], local_path
                )
            else:
                logger.error("💥 Playwright was not found; cannot install browsers")

        if returncode != 0:
            logger.error(
                f"💥 shot-scraper failed for bookmark {bookmark['id']} "
                f"(exit {returncode}): {stderr or 'no output'}"
            )
            return ""

        if not os.path.exists(local_path) or os.path.getsize(local_path) == 0:
            logger.error(
                f"💥 shot-scraper produced no screenshot at {local_path} "
                f"for bookmark {bookmark['id']}"
            )
            return ""

        if not await upload_file_via_sftp(local_path, remote_path):
            logger.error(
                f"💥 Thumbnail for bookmark {bookmark['id']} was not uploaded; "
                "leaving thumbnail_url unset so it can be retried"
            )
            return ""

        img_url = f"{BOOKERICS_BASE_URL}/thumbnails/{thumbnail_filename}"
        await update_bookmark_thumbnail_url(bookmark["id"], img_url)
        logger.info(
            f"🥳 Thumbnail for bookmark id # {bookmark['id']} successfully uploaded to hosting!"
        )
        return img_url
    except Exception as e:
        logger.error(f"💥 Error generating thumbnail for bookmark {bookmark['id']}: {e}")
        return ""
    finally:
        try:
            os.remove(local_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            logger.warning(f"🧹 Could not remove {local_path}: {e}")


async def update_bookmarks_with_thumbnails(bookmarks, schedule_hosting_upload=True):
    pending: List[Tuple[int, "asyncio.Task[str]"]] = []
    for index, bookmark in enumerate(bookmarks):
        # Don't look up thumbnails for db entries we're just browsing
        source = bookmark.get("source")
        if source == "external":
            return bookmarks

        if not isinstance(bookmark, dict):
            logger.error(f"💥 Bookmark is not a dictionary: {bookmark}")
            continue

        if bookmark.get("thumbnail_url") in ("", None):
            pending.append(
                (index, asyncio.create_task(get_bookmark_thumbnail_image(bookmark)))
            )

    if not pending:
        return bookmarks

    # Await all thumbnail fetching tasks, keeping each result with its bookmark
    thumbnails = await asyncio.gather(*(task for _, task in pending))

    generated = False
    for (index, _), thumbnail_url in zip(pending, thumbnails):
        if thumbnail_url:
            bookmarks[index]["thumbnail_url"] = thumbnail_url
            generated = True

    if generated and schedule_hosting_upload:
        schedule_feed_publish()
    return bookmarks


def _thumbnail_mime_type(url: str) -> str:
    path = url.lower().split("?")[0]
    if path.endswith(".png"):
        return "image/png"
    if path.endswith(".gif"):
        return "image/gif"
    if path.endswith(".webp"):
        return "image/webp"
    if path.endswith(".svg"):
        return "image/svg+xml"
    return "image/jpeg"


def create_rss_feed(bookmarks: List[Bookmark], tag: Optional[str] = None) -> str:
    """Creates an RSS feed from a list of bookmarks."""
    try:
        filtered = [b for b in bookmarks if b]
        if tag:
            filtered = [
                b for b in filtered
                if tag in (b.get("tags") or [])
            ]
        sorted_bookmarks = sorted(filtered, key=lambda x: x["created_at"], reverse=True)

        feed_filename = f"rss-{tag}.xml" if tag else "rss.xml"
        feed_url = f"{RSS_METADATA.get('link', '')}/feeds/{feed_filename}"

        items = []
        for bookmark in sorted_bookmarks:
            created_at = bookmark["created_at"]
            dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
            local_dt = dt.astimezone()
            hour = local_dt.hour
            minute = local_dt.minute
            am_pm = "am" if hour < 12 else "pm"
            display_hour = hour if hour <= 12 else hour - 12
            if display_hour == 0:
                display_hour = 12
            human_date = f"{local_dt.strftime('%A, %B %-d, %Y')} @ {display_hour}:{minute:02d}{am_pm}"
            # RFC 2822 format for standard RSS compatibility
            pub_date = local_dt.strftime("%a, %d %b %Y %H:%M:%S %z")

            title = bookmark.get("title", "").strip()
            title = clean_html(title) or "Untitled"

            description = bookmark.get("description", "").strip()
            description = clean_html(description)

            link = bookmark.get("url", "")
            link = safe_escape(link)

            thumbnail = bookmark.get("thumbnail_url") or ""
            mime_type = _thumbnail_mime_type(thumbnail) if thumbnail else "image/jpeg"

            # Generate category elements for tags
            tags = bookmark.get("tags", [])
            # Handle case where tags might be a string (shouldn't happen but just in case)
            if isinstance(tags, str):
                try:
                    tags = json.loads(tags) if tags else []
                except (json.JSONDecodeError, TypeError):
                    tags = []
            if not isinstance(tags, list):
                tags = []
            tags = [t.strip() for t in tags if t and str(t).strip()]

            categories_xml = "".join(
                f"<category>{safe_escape(t)}</category>\n                    "
                for t in tags
            )

            enclosure = (
                f'<enclosure url="{thumbnail}" type="{mime_type}" length="0" />'
                if thumbnail else ""
            )

            item = f"""
                <item>
                    <pubDate>{pub_date}</pubDate>
                    <bookerics:humanDate>{human_date}</bookerics:humanDate>
                    <title><![CDATA[{title}]]></title>
                    <link>{link}</link>
                    <description><![CDATA[{description}]]></description>
                    {enclosure}
                    <guid isPermaLink="false">{link}</guid>
                    {categories_xml}
                </item>
            """
            items.append(item)

        channel_title = RSS_METADATA["title"]
        channel_link = RSS_METADATA.get("link", "")
        channel_description = RSS_METADATA.get("description", "")

        rss_items_str = "\n".join(items)

        # Use RFC 2822 format for channel dates
        now = datetime.now().astimezone()
        rfc_date = now.strftime("%a, %d %b %Y %H:%M:%S %z")

        return f"""<?xml version="1.0" encoding="UTF-8" ?>
<?xml-stylesheet type="text/xsl" href="{BOOKERICS_BASE_URL}/feeds/rss.xsl"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom" xmlns:bookerics="https://bookerics.com/rss">
<channel>
    <title>{channel_title}</title>
    <link>{channel_link}</link>
    <description>{channel_description}</description>
    <language>en-us</language>
    <pubDate>{rfc_date}</pubDate>
    <lastBuildDate>{rfc_date}</lastBuildDate>
    <atom:link href="{feed_url}" rel="self" type="application/rss+xml" />
    <image>
        <url>{BOOKERICS_BASE_URL}/{RSS_METADATA.get("logo", "bookerics.png")}</url>
        <title>bookerics</title>
        <link>{BOOKERICS_BASE_URL}/feeds/{feed_filename}</link>
        <width>128</width>
        <height>128</height>
    </image>
    {rss_items_str}
</channel>
</rss>
"""
    except Exception as e:
        logger.error(f"Error creating RSS feed: {e}")
        raise e
