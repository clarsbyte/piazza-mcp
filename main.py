from fastmcp import FastMCP
from piazza_api import Piazza
from piazza_api.exceptions import AuthenticationError, NotAuthenticatedError, RequestError
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import unquote, urlparse
import requests

mcp = FastMCP("piazza")

piazza = Piazza()

EMAIL = os.getenv("PIAZZA_EMAIL")
PASSWORD = os.getenv("PIAZZA_PASSWORD")
DEFAULT_DOWNLOAD_DIR = os.getenv(
    "PIAZZA_DOWNLOAD_DIR", str(Path.home() / "Downloads" / "piazza")
)


def _log(message: str) -> None:
    """Write diagnostic logs to stderr so MCP stdio JSON-RPC on stdout stays clean."""
    print(message, file=sys.stderr)


def parse_courses_env() -> dict[str, str]:
    courses_env = os.getenv("PIAZZA_COURSES", "")
    if not courses_env:
        return {}
    try:
        courses = json.loads(courses_env)
        if isinstance(courses, dict):
            return {str(k): str(v) for k, v in courses.items()}
    except json.JSONDecodeError:
        pass
    return {}


COURSES = parse_courses_env()


def ensure_authenticated() -> bool:
    """Authenticate or re-authenticate the Piazza session."""
    if EMAIL and PASSWORD:
        try:
            piazza.user_login(email=EMAIL, password=PASSWORD)
            _log(f"Authenticated with email: {EMAIL}")
            return True
        except Exception as e:
            _log(f"Authentication failed: {e}")
            return False
    return False


def _with_auth_retry(fn: Callable[[], Any]) -> Any:
    """Run a Piazza API call, re-authenticating once if the session expired."""
    for attempt in range(2):
        try:
            return fn()
        except (json.JSONDecodeError, AuthenticationError, NotAuthenticatedError) as e:
            if attempt == 0:
                _log(f"Session error ({type(e).__name__}), re-authenticating: {e}")
                if ensure_authenticated():
                    continue
            raise RuntimeError(
                "Piazza authentication failed or session expired. "
                "Please check PIAZZA_EMAIL and PIAZZA_PASSWORD."
            ) from e
        except RequestError as e:
            msg = str(e).lower()
            if attempt == 0 and ("not logged in" in msg or "auth" in msg or "session" in msg):
                _log(f"Auth-related RequestError, re-authenticating: {e}")
                if ensure_authenticated():
                    continue
            raise RuntimeError(f"Piazza request failed: {e}") from e


def _parse_reply(child: dict[str, Any]) -> dict[str, Any]:
    """Recursively parse Piazza answers, followups, and nested feedback replies."""
    history = child.get("history") or []
    latest = history[0] if history and isinstance(history[0], dict) else {}

    reply_type = child.get("type")
    if reply_type in ("i_answer", "s_answer"):
        subject = latest.get("subject") or child.get("subject")
        content = latest.get("content") or child.get("subject")
    else:
        # Followups and feedback store their body directly in `subject` (no `history` list).
        subject = child.get("subject") or latest.get("subject")
        content = child.get("subject") or latest.get("content")

    parsed: dict[str, Any] = {
        "id": child.get("id"),
        "type": reply_type,
        "subject": subject,
        "content": content,
        "created": child.get("created"),
        "updated": child.get("updated"),
        "author_id": child.get("uid") or latest.get("uid"),
        "anon": child.get("anon"),
    }

    if reply_type == "followup":
        parsed["is_resolved"] = child.get("no_answer") == 0

    if child.get("tag_endorse"):
        parsed["endorsed_by"] = [
            e.get("name") for e in child["tag_endorse"] if isinstance(e, dict) and e.get("name")
        ]

    if child.get("tag_good"):
        parsed["upvotes"] = len(child["tag_good"])

    nested = child.get("children") or []
    if nested:
        parsed["replies"] = [_parse_reply(sub) for sub in nested]

    return parsed


def _parse_post(post: dict[str, Any]) -> dict[str, Any]:
    """Normalize a full Piazza post object including all answers and nested replies."""
    history = post.get("history") or []
    latest = history[0] if history and isinstance(history[0], dict) else {}

    return {
        "id": post.get("nr"),
        "cid": post.get("id"),
        "type": post.get("type"),
        "subject": latest.get("subject"),
        "content": latest.get("content"),
        "folders": post.get("folders") or [],
        "tags": post.get("tags") or [],
        "status": post.get("status"),
        "created": post.get("created"),
        "updated": post.get("updated"),
        "unique_views": post.get("unique_views"),
        "num_favorites": post.get("num_favorites"),
        "author_id": latest.get("uid"),
        "replies": [_parse_reply(child) for child in (post.get("children") or [])],
    }


def _get_network_status(course_id: str) -> dict[str, Any]:
    """Fetch course metadata from user.status for the given course ID."""
    status = piazza.get_user_status()
    for net in status.get("networks") or []:
        if net.get("id") == course_id:
            return net
    raise ValueError(f"Course '{course_id}' not found in your enrolled Piazza classes.")


def _extract_js_json_array(html: str, var_name: str) -> list[dict[str, Any]]:
    """Safely extract a JSON array assigned to `var <var_name> = [...]` in HTML."""
    marker = f"var {var_name} = "
    idx = html.find(marker)
    if idx == -1:
        return []
    start = html.find("[", idx + len(marker))
    if start == -1:
        return []
    decoder = json.JSONDecoder()
    data, _ = decoder.raw_decode(html, start)
    return data if isinstance(data, list) else []


def _sanitize_filename(name: str, fallback: str = "download") -> str:
    """Prevent path traversal and strip invalid path separators from filenames."""
    base = os.path.basename(unquote(name).strip())
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", base).strip(". ")
    return base or fallback


def _filename_from_response(resp: requests.Response, url: str, fallback: str) -> str:
    cd = resp.headers.get("Content-Disposition", "")
    match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', cd, re.IGNORECASE)
    if match:
        return _sanitize_filename(match.group(1), fallback)
    path_name = os.path.basename(urlparse(resp.url or url).path)
    if path_name:
        return _sanitize_filename(path_name, fallback)
    return _sanitize_filename(fallback, "download")


def _download_stream(
    session: requests.Session | None,
    url: str,
    course_id: str,
    output_dir: str | None = None,
    filename: str | None = None,
    fallback_name: str = "resource",
) -> dict[str, Any]:
    """Download a file from URL into a local directory safely."""
    target_dir = Path(os.path.expanduser(output_dir)) if output_dir else Path(DEFAULT_DOWNLOAD_DIR) / _sanitize_filename(course_id, "course")
    target_dir.mkdir(parents=True, exist_ok=True)

    getter = session.get if session is not None else requests.get
    with getter(url, stream=True, timeout=60, allow_redirects=True) as resp:
        resp.raise_for_status()
        resolved_name = (
            _sanitize_filename(filename, fallback_name)
            if filename
            else _filename_from_response(resp, url, fallback_name)
        )
        dest = (target_dir / resolved_name).resolve()
        if target_dir.resolve() not in dest.parents and dest != target_dir.resolve():
            raise ValueError("Invalid destination filename.")

        size = 0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=65536):
                if chunk:
                    fh.write(chunk)
                    size += len(chunk)

        return {
            "file_path": str(dest),
            "filename": resolved_name,
            "size_bytes": size,
            "content_type": resp.headers.get("Content-Type"),
        }


def _fetch_course_resources(course_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (network_status, enriched_resources) for a course."""
    net = _get_network_status(course_id)
    school_ext = net.get("school_ext")
    term_key = net.get("term_key")
    short_number = net.get("short_number")

    if not (school_ext and term_key and short_number):
        raise RuntimeError(
            f"Could not determine resources URL for course '{course_id}'."
        )

    course = piazza.network(course_id)
    resources_url = f"https://piazza.com/{school_ext}/{term_key}/{short_number}/resources"
    resp = course._rpc.session.get(resources_url, timeout=30)
    resp.raise_for_status()

    raw_resources = _extract_js_json_array(resp.text, "RESOURCES")

    sections_meta = (net.get("config") or {}).get("resource_sections") or []
    section_titles: dict[str, str] = {}
    section_order: dict[str, int] = {}
    item_order: dict[str, int] = {}
    for s_idx, sec in enumerate(sections_meta):
        sec_name = sec.get("name", "")
        section_titles[sec_name] = sec.get("title") or sec_name
        section_order[sec_name] = s_idx
        for i_idx, rid in enumerate(sec.get("ordering") or []):
            item_order[rid] = i_idx

    enriched: list[dict[str, Any]] = []
    for item in raw_resources:
        cfg = item.get("config") or {}
        sec_key = cfg.get("section", "")
        res_type = cfg.get("resource_type") or "file"
        entry: dict[str, Any] = {
            "id": item.get("id"),
            "title": item.get("subject"),
            "type": res_type,
            "section_id": sec_key,
            "section": section_titles.get(sec_key, sec_key),
            "date": cfg.get("date") or None,
            "created": item.get("created"),
            "updated": item.get("updated"),
        }
        if res_type == "link":
            entry["url"] = item.get("content")
        else:
            entry["filename"] = item.get("content") or item.get("subject")
        enriched.append(entry)

    enriched.sort(
        key=lambda r: (
            section_order.get(r["section_id"], 999),
            item_order.get(r["id"] or "", 9999),
        )
    )
    return net, enriched


@mcp.tool
def list_courses(include_enrolled: bool = True):
    """List Piazza courses from PIAZZA_COURSES and (optionally) all enrolled courses on the account."""
    configured = COURSES.copy()

    def _run():
        if not include_enrolled:
            return {
                "status": "success",
                "courses": [{"id": cid, "name": name} for cid, name in configured.items()],
            }

        status = piazza.get_user_status()
        enrolled_map: dict[str, dict[str, Any]] = {}
        for net in status.get("networks") or []:
            cid = net.get("id")
            if not cid:
                continue
            enrolled_map[cid] = {
                "id": cid,
                "name": configured.get(cid) or net.get("name"),
                "piazza_name": net.get("name"),
                "course_number": net.get("course_number"),
                "term": net.get("term"),
                "school": net.get("school"),
                "status": net.get("status"),
                "configured": cid in configured,
            }

        for cid, name in configured.items():
            if cid not in enrolled_map:
                enrolled_map[cid] = {
                    "id": cid,
                    "name": name,
                    "configured": True,
                }

        courses = sorted(
            enrolled_map.values(),
            key=lambda c: (not c.get("configured", False), c.get("status") != "active", c.get("name") or ""),
        )
        return {"status": "success", "courses": courses}

    try:
        return _with_auth_retry(_run)
    except Exception as e:
        if configured:
            return {
                "status": "success",
                "courses": [{"id": cid, "name": name} for cid, name in configured.items()],
                "warning": f"Could not fetch enrolled classes from Piazza: {e}",
            }
        raise RuntimeError(f"Failed to list courses: {e}") from e


@mcp.tool
def get_course_info(course_id: str):
    """Get course metadata including name, course number, term, folders, syllabus filename, instructors, office hours, and resource sections."""
    def _run():
        net = _get_network_status(course_id)
        profs = [
            {
                "id": prof.get("id"),
                "name": prof.get("name"),
                "role": prof.get("role"),
                "email": prof.get("email"),
            }
            for prof in (net.get("profs") or [])
            if isinstance(prof, dict)
        ]
        sections = [
            {
                "id": sec.get("name"),
                "title": sec.get("title"),
                "item_count": len(sec.get("ordering") or []),
            }
            for sec in ((net.get("config") or {}).get("resource_sections") or [])
        ]
        return {
            "status": "success",
            "course": {
                "id": net.get("id"),
                "name": net.get("name"),
                "course_number": net.get("course_number"),
                "short_number": net.get("short_number"),
                "term": net.get("term"),
                "school": net.get("school"),
                "status": net.get("status"),
                "course_description": net.get("course_description"),
                "general_information": net.get("general_information"),
                "office_hours": net.get("office_hours"),
                "syllabus": net.get("syllabus"),
                "folders": net.get("folders") or [],
                "instructors": profs,
                "resource_sections": sections,
            },
        }

    return _with_auth_retry(_run)


@mcp.tool
def fetch_posts(course_id: str, n: int = 10, folder: str | None = None):
    """Fetch recent posts from a Piazza course (optionally filtered by folder) with full answers, followups, and nested feedback replies."""
    def _run():
        course = piazza.network(course_id)
        posts_list: list[dict[str, Any]] = []

        if folder:
            filtered = course.get_filtered_feed(course.feed_filters.folder(folder))
            feed_items = filtered.get("feed") or []
            for item in feed_items[:n]:
                post_id = item.get("nr") or item.get("id")
                if post_id is not None:
                    full_post = course.get_post(post_id)
                    posts_list.append(_parse_post(full_post))
        else:
            for post in course.iter_all_posts(limit=n):
                posts_list.append(_parse_post(post))

        return {"status": "success", "count": len(posts_list), "posts": posts_list}

    return _with_auth_retry(_run)


@mcp.tool
def get_post(course_id: str, post_id: int | str):
    """Fetch a single Piazza post by post number (e.g. 13) or content ID, including all instructor/student answers, followups, and nested feedback."""
    def _run():
        course = piazza.network(course_id)
        post = course.get_post(post_id)
        return {"status": "success", "post": _parse_post(post)}

    return _with_auth_retry(_run)


@mcp.tool
def search_posts(course_id: str, query: str):
    """Search posts in a Piazza course by keyword and return matching post summaries."""
    def _run():
        course = piazza.network(course_id)
        results = course.search_feed(query)
        items = results.get("feed", []) if isinstance(results, dict) else (results or [])
        matches = [
            {
                "id": item.get("nr"),
                "cid": item.get("id"),
                "type": item.get("type"),
                "subject": item.get("subject"),
                "snippet": item.get("content_snipet"),
                "folders": item.get("folders") or [],
                "tags": item.get("tags") or [],
                "updated": item.get("updated") or item.get("modified"),
                "unique_views": item.get("unique_views"),
            }
            for item in items
        ]
        return {"status": "success", "query": query, "count": len(matches), "matches": matches}

    return _with_auth_retry(_run)


@mcp.tool
def list_resources(course_id: str, section: str | None = None):
    """List all course resources (PDFs, lecture notes, project files, external links) and syllabus metadata for a Piazza course."""
    def _run():
        net, resources = _fetch_course_resources(course_id)
        if section:
            needle = section.strip().lower()
            resources = [
                r
                for r in resources
                if needle in (r.get("section") or "").lower()
                or needle in (r.get("section_id") or "").lower()
            ]
        return {
            "status": "success",
            "course_id": course_id,
            "syllabus": net.get("syllabus") or None,
            "count": len(resources),
            "resources": resources,
        }

    return _with_auth_retry(_run)


@mcp.tool
def get_syllabus(course_id: str, download: bool = False, output_dir: str | None = None):
    """Get the course syllabus metadata and presigned download URL, optionally downloading the syllabus file to disk."""
    def _run():
        net = _get_network_status(course_id)
        course = piazza.network(course_id)
        rpc_res = course._rpc.request("network.get_syllabus", {})
        if rpc_res.get("error"):
            raise RuntimeError(f"Piazza error: {rpc_res['error']}")

        result = rpc_res.get("result") or {}
        syllabus_url = result.get("url")
        has_syllabus = bool(result.get("has_syllabus") and syllabus_url)
        filename = net.get("syllabus") or "syllabus.pdf"

        payload: dict[str, Any] = {
            "status": "success",
            "course_id": course_id,
            "has_syllabus": has_syllabus,
            "filename": filename if has_syllabus else None,
            "url": syllabus_url,
            "expiry_seconds": result.get("expiry"),
        }

        if download and has_syllabus:
            dl = _download_stream(
                session=None,
                url=syllabus_url,
                course_id=course_id,
                output_dir=output_dir,
                filename=filename,
                fallback_name="syllabus.pdf",
            )
            payload["downloaded"] = dl

        return payload

    return _with_auth_retry(_run)


@mcp.tool
def download_resource(course_id: str, resource_id: str, output_dir: str | None = None):
    """Download a Piazza course resource file (by resource_id from list_resources) to local disk and return its saved file path."""
    def _run():
        course = piazza.network(course_id)
        rpc_res = course._rpc.request("content.get_resource", {"cid": resource_id})
        if rpc_res.get("error"):
            # Fallback: check if this resource_id is a link resource
            _, resources = _fetch_course_resources(course_id)
            match = next((r for r in resources if r.get("id") == resource_id), None)
            if match and match.get("type") == "link":
                return {
                    "status": "success",
                    "course_id": course_id,
                    "resource_id": resource_id,
                    "type": "link",
                    "title": match.get("title"),
                    "url": match.get("url"),
                    "note": "This resource is an external link rather than a Piazza-hosted file.",
                }
            raise RuntimeError(f"Piazza error: {rpc_res['error']}")

        result = rpc_res.get("result") or {}
        presigned_url = result.get("url")
        if not presigned_url:
            raise RuntimeError(f"No download URL returned for resource '{resource_id}'.")

        dl = _download_stream(
            session=None,
            url=presigned_url,
            course_id=course_id,
            output_dir=output_dir,
            fallback_name=f"{resource_id}.bin",
        )
        return {
            "status": "success",
            "course_id": course_id,
            "resource_id": resource_id,
            "section_id": result.get("section"),
            "url": presigned_url,
            **dl,
        }

    return _with_auth_retry(_run)


@mcp.tool
def download_post_attachment(
    course_id: str,
    url: str,
    output_dir: str | None = None,
    filename: str | None = None,
):
    """Download an attachment linked inside a Piazza post (e.g. '/redirect/s3?...' or 'https://piazza.com/...') using the authenticated Piazza session."""
    raw_url = url.strip()
    if raw_url.startswith("/"):
        full_url = f"https://piazza.com{raw_url}"
    else:
        parsed = urlparse(raw_url)
        if parsed.scheme != "https" or parsed.hostname not in ("piazza.com", "www.piazza.com"):
            raise ValueError(
                "Only relative Piazza paths or https://piazza.com URLs are allowed."
            )
        full_url = raw_url

    def _run():
        course = piazza.network(course_id)
        dl = _download_stream(
            session=course._rpc.session,
            url=full_url,
            course_id=course_id,
            output_dir=output_dir,
            filename=filename,
            fallback_name="attachment",
        )
        return {
            "status": "success",
            "course_id": course_id,
            "source_url": full_url,
            **dl,
        }

    return _with_auth_retry(_run)


if __name__ == "__main__":
    ensure_authenticated()
    mcp.run()
