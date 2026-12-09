import argparse
import glob
import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests

TESS_BASE = "https://tess.elixir-europe.org"
PER_PAGE = 100
MAX_ATTEMPTS = 3
# Worth retrying: rate limiting and server-side errors. Anything else (e.g. a
# 404 for a material deleted since the list was fetched) will not go away.
RETRY_STATUSES = {429, 500, 502, 503, 504}
# Refuse to replace the import when more materials than this could not be
# fetched: the content repo would commit the removal of their files.
MAX_SKIPPED_FRACTION = 0.02

# One requests.Session per thread: a Session is not guaranteed thread-safe,
# but each of the 5 detail-fetch workers reusing its own keeps TLS connections
# alive across the ~3900 requests instead of opening a new one per request.
_thread_local = threading.local()


def get_session():
    if not hasattr(_thread_local, "session"):
        _thread_local.session = requests.Session()
    return _thread_local.session


def clean(data_base="."):
    data_glob = os.path.join(data_base, "data/*/*.tess.json")
    for data_file in glob.glob(data_glob):
        os.remove(data_file)
    import_glob = os.path.join(data_base, "imports/tess/*.tess.json")
    for import_file in glob.glob(import_glob):
        os.remove(import_file)


class FetchError(Exception):
    pass


def get_json(url, headers=None):
    """GET url and return its JSON body.

    Connection errors, 429/5xx responses and non-JSON bodies (e.g. an HTML
    error page served with 200) are retried; FetchError is raised once the
    last attempt fails, or straight away for any other HTTP status.
    """
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            resp = get_session().get(url, timeout=30, headers=headers)
        except requests.RequestException as e:
            reason = str(e)
        else:
            if resp.ok:
                try:
                    return resp.json()
                except ValueError:
                    reason = "response is not JSON"
            elif resp.status_code in RETRY_STATUSES:
                reason = f"HTTP {resp.status_code}"
            else:
                raise FetchError(f"HTTP {resp.status_code}")
        if attempt == MAX_ATTEMPTS:
            raise FetchError(reason)
        print(f"  retrying {url} ({reason})")
        time.sleep(2 * attempt)


def fetch_page(page):
    # A list page that cannot be fetched aborts the run: carrying on would
    # silently drop every material on it.
    return get_json(f"{TESS_BASE}/materials.json?per_page={PER_PAGE}&page={page}")


def fetch_all_materials(max_items=None):
    materials = []
    page = 1

    while True:
        print(f"  fetching page {page}")
        items = fetch_page(page)
        if not items:
            break
        materials.extend(items)
        page += 1
        time.sleep(0.3)

        if max_items and len(materials) >= max_items:
            materials = materials[:max_items]
            break

    return materials


def fetch_detail(material_id):
    """Return the detail record of a material, or None if it cannot be fetched."""
    try:
        return get_json(
            f"{TESS_BASE}/materials/{material_id}",
            headers={"Accept": "application/json"},
        )
    except FetchError as e:
        print(f"  WARNING: skipping material {material_id}: {e}")
        return None


def extract_tool_uri(url):
    """Extract the bio.tools URL from a TeSS external_resource URL.

    TeSS classifies both legacy (https://bio.tools/tool/<name>) and direct
    (https://bio.tools/<name>) URLs as tool resources. Return the canonical
    bio.tools entry URL, or None if the URL does not point to bio.tools.
    """
    parsed = urlparse(url)
    if parsed.netloc not in ("bio.tools", "www.bio.tools"):
        return None
    path = parsed.path.rstrip("/")
    if path.startswith("/tool/"):
        name = path[len("/tool/") :]
    else:
        name = path.lstrip("/")
    if not name:
        return None
    return f"https://bio.tools/{name}"


def extract_tools(item):
    tools = set()
    for res in item.get("external_resources", []):
        if res.get("type") == "tool":
            uri = extract_tool_uri(res.get("url", ""))
            if uri:
                tools.add(name_from_tool_uri(uri))
    return sorted(tools)


def name_from_tool_uri(uri):
    """Derive the bio.tools entry name (directory key) from a tool URI."""
    return uri.rstrip("/").rsplit("/", 1)[-1].lower()


def build_entry(list_item, detail):
    tools = extract_tools(list_item)
    topics = [
        t.get("preferred_label", "")
        for t in list_item.get("scientific_topics", [])
        if t.get("preferred_label")
    ]
    ops = [
        op.get("preferred_label", "")
        for op in list_item.get("operations", [])
        if op.get("preferred_label")
    ]

    detail_fields = detail or {}

    return {
        "source": "TESS",
        # The numeric TeSS id is the persistent identifier; slugs are derived
        # from titles and can change when a material is renamed.
        "id": int(list_item["id"]),
        "slug": detail_fields.get("slug", ""),
        "url": detail_fields.get("url") or list_item.get("url", ""),
        "tess_url": list_item.get("url", ""),
        "title": list_item.get("title", ""),
        "description": list_item.get("description", ""),
        "doi": list_item.get("doi", ""),
        "tools": tools,
        "scientific_topics": topics,
        "operations": ops,
        "resource_type": detail_fields.get("resource_type", []),
        "nodes": detail_fields.get("nodes", []),
        "keywords": detail_fields.get("keywords", []),
        "authors": detail_fields.get("authors", []),
        "contributors": detail_fields.get("contributors", []),
        "licence": detail_fields.get("licence", ""),
        "difficulty_level": detail_fields.get("difficulty_level", ""),
        "target_audience": detail_fields.get("target_audience", []),
        "prerequisites": detail_fields.get("prerequisites", ""),
        "contact": detail_fields.get("contact", ""),
        "date_published": detail_fields.get("date_published", ""),
        "status": detail_fields.get("status", ""),
        "syllabus": detail_fields.get("syllabus", ""),
        "learning_objectives": detail_fields.get("learning_objectives", ""),
        # remote_*_date in the list record is almost always null. Fall back to
        # the date TeSS registered the material, never to updated_at: TeSS
        # touches that on every reindex, which would churn every file daily.
        "date_created": detail_fields.get("date_created")
        or list_item.get("remote_created_date")
        or (detail_fields.get("created_at") or "")[:10],
        "date_updated": detail_fields.get("date_modified")
        or list_item.get("remote_updated_date")
        or "",
    }


def retrieve(max_items=None, data_base=".", test_mode=False):
    # In test mode, leave the existing import untouched: match tools against
    # the real data/ directories but write everything under test-output/.
    out_base = os.path.join(data_base, "test-output") if test_mode else data_base
    tess_directory = os.path.join(out_base, "imports", "tess")

    print("Fetching training materials from TESS API...")
    all_items = fetch_all_materials(max_items)
    limit_msg = f" (limited to {max_items})" if max_items else ""
    print(f"Found {len(all_items)} training materials{limit_msg}")

    all_entries = []
    tool_to_material_ids = {}
    stat_unique_tools = set()
    stat_resource_types = {}
    stat_nodes = {}
    skipped = []

    print("Fetching details...")
    with ThreadPoolExecutor(max_workers=5) as executor:
        future_map = {
            executor.submit(fetch_detail, item["id"]): item for item in all_items
        }
        for future in as_completed(future_map):
            list_item = future_map[future]
            detail = future.result()
            if detail is None:
                skipped.append(list_item["id"])
                continue

            entry = build_entry(list_item, detail)
            all_entries.append(entry)

            for tool_name in entry.get("tools", []):
                stat_unique_tools.add(tool_name)
                tool_to_material_ids.setdefault(tool_name, []).append(entry["id"])

            # Stats: resource type
            rt_list = detail.get("resource_type", [])
            for rt in rt_list:
                rt_str = str(rt)
                stat_resource_types[rt_str] = stat_resource_types.get(rt_str, 0) + 1

            # Stats: source node
            node_list = detail.get("nodes", [])
            for node in node_list:
                node_name = node.get("name", "unknown")
                stat_nodes[node_name] = stat_nodes.get(node_name, 0) + 1

    if skipped:
        fraction = len(skipped) / len(all_items)
        print(
            f"WARNING: {len(skipped)} of {len(all_items)} materials could not be "
            f"fetched ({fraction:.1%}): {sorted(skipped)}"
        )
        if fraction > MAX_SKIPPED_FRACTION:
            sys.exit(
                f"aborting: more than {MAX_SKIPPED_FRACTION:.0%} of materials are "
                "missing, so replacing the import would delete data that is "
                "still on TeSS"
            )

    # Fetching is done: only now replace the previous import.
    if test_mode:
        print(f"Test mode: writing under {out_base}/, existing files untouched")
    else:
        clean(data_base=data_base)
    os.makedirs(tess_directory, exist_ok=True)

    matched_count = 0
    material_id_to_tools = {}
    for tool_name in sorted(tool_to_material_ids.keys()):
        directory = os.path.join(data_base, "data", tool_name)
        if not os.path.isdir(directory):
            continue

        material_ids = sorted(set(tool_to_material_ids[tool_name]))

        for material_id in material_ids:
            material_id_to_tools.setdefault(material_id, []).append(tool_name)

        out_directory = os.path.join(out_base, "data", tool_name)
        os.makedirs(out_directory, exist_ok=True)
        data_save_path = os.path.join(out_directory, f"{tool_name}.tess.json")
        with open(data_save_path, "w") as f:
            json.dump(material_ids, f, sort_keys=True, indent=4, separators=(",", ": "))
        print(
            f"matched tool #{matched_count + 1}: {tool_name} ({len(material_ids)} trainings)"
        )
        matched_count += 1

    for entry in all_entries:
        entry["mapped_tools"] = sorted(material_id_to_tools.get(entry["id"], []))
        save_path = os.path.join(tess_directory, f"{entry['id']}.tess.json")
        with open(save_path, "w") as f:
            json.dump(entry, f, sort_keys=True, indent=4, separators=(",", ": "))
    print(f"\nSaved {len(all_entries)} training material files to imports/tess/")

    print(f"\nTotal tools matched in RSEc content: {matched_count}")
    print("\nStats:")
    print(f"  training materials processed: {len(all_entries)}")
    print(f"  unique tool names found: {len(stat_unique_tools)}")
    print(f"  unique tools that hit data/ dir: {matched_count}")
    total = len(all_entries) or 1
    print("\n  Resource type distribution:")
    for rt in sorted(
        stat_resource_types.keys(),
        key=lambda r: stat_resource_types[r],
        reverse=True,
    ):
        count = stat_resource_types[rt]
        pct = count / total * 100
        print(f"    {rt}: {count} ({pct:.0f}%)")
    print("\n  Source node distribution:")
    for node in sorted(
        stat_nodes.keys(),
        key=lambda n: stat_nodes[n],
        reverse=True,
    ):
        count = stat_nodes[node]
        pct = count / total * 100
        print(f"    {node}: {count} ({pct:.0f}%)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Import training materials from TESS API"
    )
    parser.add_argument(
        "--test",
        type=int,
        nargs="?",
        const=100,
        default=None,
        help=(
            "Run with a limited number of materials (default: 100); "
            "writes under test-output/ instead of replacing the import"
        ),
    )
    parser.add_argument(
        "--content-dir",
        type=str,
        default=".",
        help="Path to the content directory containing a data/ subfolder (default: current dir)",
    )
    args = parser.parse_args()

    retrieve(
        max_items=args.test,
        data_base=args.content_dir,
        test_mode=args.test is not None,
    )
