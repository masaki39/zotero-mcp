from typing import Any
import httpx
import re
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
import pypdf
import urllib.parse
import os
import json
import time
import uuid
import hashlib
import html
from pathlib import Path
from dataclasses import dataclass, field

__version__ = "0.5.2"

INSTRUCTIONS = """Tools for the user's local Zotero desktop library (Zotero must be running).

Finding things
- zotero_search_items finds items (q, tag, collectionKey, itemType, qmode="everything" for full text/notes, sort="dateAdded" for recent). Results give 8-character item keys used by every other tool.
- zotero_get_item shows full metadata, tags, collections and child notes/attachments. Use zotero_list_collections / zotero_list_tags to discover keys and tag names.
- zotero_read_pdf reads the attached PDF text (use page_number for long papers); zotero_get_annotations returns the user's highlights and comments.
- zotero_export_items (BibTeX, RIS, CSL JSON...) and zotero_cite_items (formatted bibliography in any CSL style installed in Zotero) produce citations.

Adding items
- Prefer add_item_by_pmid when a PubMed ID is known, otherwise add_item_by_doi (confirm_doi first if the DOI is uncertain). Both skip duplicates and can attach an open-access PDF (attach_pdf=true).
- zotero_create_item is for items without a DOI/PMID (books, web pages, reports); fill in the fields yourself.

Editing (Zotero 10+ local API)
- Read the item with zotero_get_item before editing, and change only what the user asked for.
- zotero_update_item edits fields or note text; tags and collections have their own tools (zotero_add_tags, zotero_add_to_collection, ...), which accept several item keys at once.
- zotero_attach_pdf attaches a PDF to an existing item: a local file, a URL, or an open-access PDF looked up from its DOI/PMCID. If no PDF can be downloaded, the result lists browser URLs for a manual download; then pass the downloaded file as file_path.
- The first write shows an approval dialog in Zotero; ask the user to choose "Always Allow". If a write is denied or times out, tell the user to approve it in Zotero and retry.

Deleting
- zotero_trash_item and zotero_trash_collection move things to the Zotero trash (restorable with restore=true). Never trash or delete without the user asking for it.
- zotero_delete_tags removes tags from every item and cannot be undone: confirm with the user first."""

mcp = MCPServer("zotero", version=__version__, instructions=INSTRUCTIONS)

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
READ_WEB = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)
WRITE_WEB = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
DESTRUCTIVE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

ZOTERO_LOCAL_BASE = "http://localhost:23119/api/"
ZOTERO_API_BASE = f"{ZOTERO_LOCAL_BASE}users/0/"
ZOTERO_CONNECTOR_BASE = "http://localhost:23119/connector/"
CROSSREF_API_BASE = "https://api.crossref.org/works/"
PUBMED_ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
NCBI_IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
PMC_OA_BUCKET_URL = "https://pmc-oa-opendata.s3.amazonaws.com/"
UNPAYWALL_API_BASE = "https://api.unpaywall.org/v2/"
EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
NCBI_TOOL = "zotero-mcp"
USER_AGENT = "zotero-mcp/1.0"
MAX_PDF_BYTES = 100 * 1024 * 1024

CROSSREF_TYPE_MAP = {
    "journal-article": "journalArticle",
    "book": "book",
    "book-chapter": "bookSection",
    "proceedings-article": "conferencePaper",
    "dissertation": "thesis",
    "report": "report",
    "preprint": "preprint",
    "dataset": "dataset",
}


def _validate_item_key(item_key: str) -> bool:
    return bool(re.fullmatch(r'[A-Z0-9]{8}', item_key))


def _sanitize_doi(doi: str) -> str:
    doi = doi.strip()
    for prefix in ("https://doi.org/", "http://doi.org/", "doi:"):
        if doi.lower().startswith(prefix):
            doi = doi[len(prefix):]
            break
    return doi


def _crossref_to_zotero_item(message: dict) -> dict:
    item_type = CROSSREF_TYPE_MAP.get(message.get("type", ""), "journalArticle")
    title_list = message.get("title", [])
    creators = [
        {"creatorType": "author", "firstName": a.get("given", ""), "lastName": a.get("family", "")}
        for a in message.get("author", [])
    ]
    date_parts = message.get("published", {}).get("date-parts", [[]])
    year = str(date_parts[0][0]) if date_parts and date_parts[0] else ""
    container = message.get("container-title", [])
    issn_list = message.get("ISSN", [])
    abstract = re.sub(r'<[^>]+>', '', message.get("abstract", ""))
    item = {
        "itemType": item_type,
        "title": title_list[0] if title_list else "",
        "creators": creators,
        "date": year,
        "publicationTitle": container[0] if container else "",
        "publisher": message.get("publisher", ""),
        "DOI": message.get("DOI", ""),
        "ISSN": issn_list[0] if issn_list else "",
        "abstractNote": abstract,
        "volume": message.get("volume", ""),
        "issue": message.get("issue", ""),
        "pages": message.get("page", ""),
    }
    return {k: v for k, v in item.items() if v != "" or k in ("itemType", "title", "creators")}


async def make_zotero_request(endpoint: str) -> Any:
    """Make a GET request to the Zotero local API."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    url = f"{ZOTERO_API_BASE}{endpoint}"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(url, headers=headers, timeout=30.0)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            return {"error": str(e)}


async def make_zotero_text_request(endpoint: str) -> str | dict:
    """GET from the Zotero local API and return the raw text (for export formats)."""
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(f"{ZOTERO_API_BASE}{endpoint}", headers={"User-Agent": USER_AGENT}, timeout=60.0)
            response.raise_for_status()
            return response.text
        except Exception as e:
            return {"error": str(e)}


async def _get_all(endpoint: str, limit: int = 100) -> list | str:
    """GET every page of a list endpoint. Returns the list, or an error string."""
    sep = "&" if "?" in endpoint else "?"
    start, results = 0, []
    while True:
        page = await make_zotero_request(f"{endpoint}{sep}limit={limit}&start={start}")
        if isinstance(page, dict) and "error" in page:
            return page["error"]
        if not page:
            break
        results.extend(page)
        if len(page) < limit:
            break
        start += limit
    return results


async def make_connector_save(items: list, uri: str, session_id: str | None = None) -> Any:
    """POST to Zotero connector saveItems endpoint. Items may carry an "id" so that
    attachments can later be added to them in the same session via saveAttachment."""
    payload = {
        "sessionID": session_id or str(int(time.time() * 1000)),
        "items": items,
        "uri": uri,
    }
    url = f"{ZOTERO_CONNECTOR_BASE}saveItems"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                url,
                headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
                json=payload,
                timeout=30.0,
            )
            if response.status_code == 201:
                return {"success": True}
            response.raise_for_status()
            return {"success": True}
        except Exception as e:
            return {"error": str(e)}


async def make_crossref_request(doi: str) -> Any:
    """Make a GET request to the CrossRef API for a given DOI."""
    url = f"{CROSSREF_API_BASE}{doi}"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=30.0,
            )
            if response.status_code == 404:
                return {"error": "DOI not found in CrossRef"}
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"HTTP {e.response.status_code}"}
        except Exception as e:
            return {"error": str(e)}


SEARCH_SORTS = {"dateAdded", "dateModified", "title", "creator", "itemType", "date", "publicationTitle"}


@mcp.tool(annotations=READ)
async def zotero_search_items(
    q: str = "",
    tag: str = "",
    collectionKey: str = "",
    itemType: str = "",
    qmode: str = "titleCreatorYear",
    sort: str = "",
    direction: str = "desc",
    limit: int = 30,
) -> str:
    """Search items in the Zotero library (attachments excluded).
    q: words matched against title, creators and year; with qmode="everything" also against all fields, notes and indexed PDF full text.
    tag: only items with this tag (use "tag1 || tag2" for OR). collectionKey: only items in this collection.
    itemType: e.g. "journalArticle", "book", "note". sort: dateAdded, dateModified, title, creator, date, ... (direction asc/desc). limit: 1-100 (default 30)."""
    params = [f"itemType={urllib.parse.quote(itemType or '-attachment', safe='')}", f"limit={max(1, min(limit, 100))}"]
    if q:
        params.append(f"q={urllib.parse.quote(q, safe='')}")
        if qmode == "everything":
            params.append("qmode=everything")
    if tag:
        params.append(f"tag={urllib.parse.quote(tag, safe='')}")
    if sort:
        if sort not in SEARCH_SORTS:
            return f"Invalid sort. Use one of: {', '.join(sorted(SEARCH_SORTS))}."
        params.append(f"sort={sort}&direction={'asc' if direction == 'asc' else 'desc'}")
    if collectionKey:
        if not _validate_item_key(collectionKey):
            return "Invalid collectionKey format."
        base = f"collections/{collectionKey}/items"
    else:
        base = "items"
    data = await make_zotero_request(f"{base}?{'&'.join(params)}")
    if "error" in data:
        return f"Zotero API error: {data['error']}"
    if not data:
        return "No items found."

    result_lines = [f"Found {len(data)} items:\n"]
    for idx, item in enumerate(data, 1):
        item_data = item.get("data", {})
        meta = item.get("meta", {})
        item_key = item_data.get("key", "N/A")
        title = item_data.get("title", "No title")
        item_type = item_data.get("itemType", "N/A")
        date = item_data.get("date", "N/A")
        creators = item_data.get("creators", [])
        if creators:
            names = [c.get("name") or f"{c.get('firstName', '')} {c.get('lastName', '')}".strip() for c in creators]
            authors = ", ".join(names[:3]) + (f", et al. ({len(names)} authors)" if len(names) > 3 else "")
        else:
            authors = meta.get("creatorSummary", "N/A")
        publication = item_data.get("publicationTitle", item_data.get("bookTitle", ""))
        doi = item_data.get("DOI", "")
        result_lines.append(f"[{idx}] Item Key: {item_key}")
        result_lines.append(f"    Title: {title}")
        result_lines.append(f"    Authors: {authors}")
        result_lines.append(f"    Date: {date}")
        result_lines.append(f"    Type: {item_type}")
        if publication:
            result_lines.append(f"    Publication: {publication}")
        if doi:
            result_lines.append(f"    DOI: {doi}")
        if item_type == "note":
            preview = " ".join(html.unescape(re.sub(r'<[^>]+>', ' ', item_data.get("note", ""))).split())
            result_lines.append(f"    Note: {preview[:120]}")
        tags = [t.get("tag", "") for t in item_data.get("tags", [])]
        if tags:
            result_lines.append(f"    Tags: {', '.join(tags)}")
        result_lines.append("")
    return "\n".join(result_lines)


@mcp.tool(annotations=READ)
async def zotero_get_item(itemKey: str) -> str:
    """Retrieve the details of a specified item in the Zotero library by itemKey."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    data = await make_zotero_request(f"items/{itemKey}")
    if "error" in data:
        return f"Zotero API error: {data['error']}"

    item_data = data.get("data", {})
    meta = data.get("meta", {})
    result_lines = []
    result_lines.append(f"Item Key: {item_data.get('key', 'N/A')}")
    result_lines.append(f"Type: {item_data.get('itemType', 'N/A')}")
    result_lines.append(f"Title: {item_data.get('title', 'No title')}")
    creators = item_data.get("creators", [])
    if creators:
        author_names = [c.get("name") or f"{c.get('firstName', '')} {c.get('lastName', '')}".strip() for c in creators]
        shown = ", ".join(author_names[:20])
        if len(author_names) > 20:
            shown += f", ... ({len(author_names)} creators in total; last: {author_names[-1]})"
        result_lines.append(f"Authors: {shown}")
    elif meta.get("creatorSummary"):
        result_lines.append(f"Authors: {meta['creatorSummary']}")
    if item_data.get("date"):
        result_lines.append(f"Date: {item_data['date']}")
    if item_data.get("publicationTitle"):
        result_lines.append(f"Publication: {item_data['publicationTitle']}")
    elif item_data.get("bookTitle"):
        result_lines.append(f"Book Title: {item_data['bookTitle']}")
    if item_data.get("DOI"):
        result_lines.append(f"DOI: {item_data['DOI']}")
    for field in ("PMID", "PMCID", "citationKey"):
        if item_data.get(field):
            result_lines.append(f"{field}: {item_data[field]}")
    if item_data.get("ISBN"):
        result_lines.append(f"ISBN: {item_data['ISBN']}")
    if item_data.get("ISSN"):
        result_lines.append(f"ISSN: {item_data['ISSN']}")
    if item_data.get("url"):
        result_lines.append(f"URL: {item_data['url']}")
    if item_data.get("pages"):
        result_lines.append(f"Pages: {item_data['pages']}")
    if item_data.get("volume"):
        result_lines.append(f"Volume: {item_data['volume']}")
    if item_data.get("issue"):
        result_lines.append(f"Issue: {item_data['issue']}")
    if item_data.get("publisher"):
        result_lines.append(f"Publisher: {item_data['publisher']}")
    if item_data.get("language"):
        result_lines.append(f"Language: {item_data['language']}")
    if item_data.get("extra"):
        result_lines.append("Extra:")
        result_lines.extend(f"  {line}" for line in item_data["extra"].splitlines())
    if item_data.get("abstractNote"):
        result_lines.append(f"\nAbstract:")
        result_lines.append(item_data['abstractNote'])
    if item_data.get("itemType") == "note" and item_data.get("note"):
        result_lines.append("\nNote (HTML):")
        result_lines.append(item_data["note"])
    if item_data.get("parentItem"):
        result_lines.append(f"Parent Item: {item_data['parentItem']}")
    if item_data.get("collections"):
        result_lines.append(f"Collections: {', '.join(item_data['collections'])}")
    tags = item_data.get("tags", [])
    if tags:
        result_lines.append(f"\nTags: {', '.join(tag.get('tag', '') for tag in tags)}")
    if item_data.get("dateAdded"):
        result_lines.append(f"\nDate Added: {item_data['dateAdded']}")
    if item_data.get("dateModified"):
        result_lines.append(f"Date Modified: {item_data['dateModified']}")
    if meta.get("numChildren"):
        children = await make_zotero_request(f"items/{itemKey}/children")
        if isinstance(children, list) and children:
            result_lines.append("\nChild items:")
            for child in children:
                c = child.get("data", {})
                if c.get("itemType") == "attachment":
                    label = c.get("filename") or c.get("title") or "attachment"
                    result_lines.append(f"- [attachment] {label} ({c.get('contentType', '?')}, key: {c.get('key', '?')})")
                elif c.get("itemType") == "note":
                    note_text = " ".join(html.unescape(re.sub(r'<[^>]+>', ' ', c.get("note", ""))).split())
                    result_lines.append(f"- [note] {note_text[:80]} (key: {c.get('key', '?')})")
                else:
                    result_lines.append(f"- [{c.get('itemType', '?')}] (key: {c.get('key', '?')})")
    return "\n".join(result_lines)


@mcp.tool(annotations=READ)
async def zotero_read_pdf(
    itemKey: str,
    page_number: int | None = None,
    attachment_index: int = 1,
) -> str:
    """Read a PDF attachment from a Zotero item. attachment_index selects which PDF (1-indexed, default=1). page_number reads a single page (1-indexed); if omitted, all pages are read."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    children = await make_zotero_request(f"items/{itemKey}/children")
    if "error" in children:
        return f"Zotero API error: {children['error']}"

    pdf_paths = []
    for child in children:
        if child['data'].get('itemType') == 'attachment' and child['data'].get('contentType') == 'application/pdf':
            href = child.get('links', {}).get('enclosure', {}).get('href', '')
            if href.startswith('file:///'):
                if os.name == 'nt':
                    pdf_paths.append(urllib.parse.unquote(href[8:]))
                else:
                    pdf_paths.append(urllib.parse.unquote(href[7:]))

    if not pdf_paths:
        return "No PDF attachment found."
    if attachment_index < 1 or attachment_index > len(pdf_paths):
        return f"Attachment index {attachment_index} out of range. Found {len(pdf_paths)} PDF(s)."

    pdf_path = pdf_paths[attachment_index - 1]
    try:
        with open(pdf_path, "rb") as f:
            pdf_reader = pypdf.PdfReader(f)
            total_pages = len(pdf_reader.pages)
            if page_number is not None:
                if page_number < 1 or page_number > total_pages:
                    return f"Page {page_number} out of range. PDF has {total_pages} page(s)."
                text = pdf_reader.pages[page_number - 1].extract_text() or ""
                header = f"[PDF attachment {attachment_index}, page {page_number}/{total_pages}]\n"
            else:
                text = "".join(page.extract_text() or "" for page in pdf_reader.pages)
                header = f"[PDF attachment {attachment_index}, all {total_pages} page(s)]\n"
        return header + text
    except Exception as e:
        return f"Error reading PDF: {str(e)} (Path: {pdf_path})"


@mcp.tool(annotations=READ_WEB)
async def confirm_doi(doi: str) -> str:
    """Fetch metadata for a DOI from CrossRef to validate it exists before adding to Zotero."""
    doi = _sanitize_doi(doi)
    if not doi:
        return "Invalid DOI: empty string."
    data = await make_crossref_request(doi)
    if "error" in data:
        return f"CrossRef error: {data['error']}"

    message = data.get("message", {})
    title_list = message.get("title", [])
    title = title_list[0] if title_list else "No title"
    authors = [
        f"{a.get('given', '')} {a.get('family', '')}".strip()
        for a in message.get("author", [])
    ]
    date_parts = message.get("published", {}).get("date-parts", [[]])
    year = str(date_parts[0][0]) if date_parts and date_parts[0] else "N/A"
    container = message.get("container-title", [])
    journal = container[0] if container else "N/A"
    abstract = re.sub(r'<[^>]+>', '', message.get("abstract", ""))

    lines = [
        f"DOI: {message.get('DOI', doi)}",
        f"Type: {message.get('type', 'N/A')}",
        f"Title: {title}",
        f"Authors: {', '.join(authors) if authors else 'N/A'}",
        f"Year: {year}",
        f"Journal: {journal}",
        f"Publisher: {message.get('publisher', 'N/A')}",
    ]
    if abstract:
        lines.append(f"\nAbstract: {abstract}")
    return "\n".join(lines)


async def _load_library_items() -> list[dict] | str:
    """Fetch data of all non-attachment items (q parameter does not search DOI/extra fields)."""
    start = 0
    limit = 100
    items: list[dict] = []
    while True:
        page = await make_zotero_request(f"items?itemType=-attachment&limit={limit}&start={start}")
        if isinstance(page, dict) and "error" in page:
            return page["error"]
        if not page:
            break
        items.extend(item.get("data", {}) for item in page)
        if len(page) < limit:
            break
        start += limit
    return items


def _normalize_title(title: str) -> str:
    return re.sub(r'[\W_]+', '', title).lower()


def _find_duplicate(
    library: list[dict],
    doi: str = "",
    pmid: str = "",
    title: str = "",
) -> tuple[str, str] | None:
    """Return (key, matched_by) of an existing item matching DOI, PMID (PMID field, or `PMID:` in Extra
    for older Zotero versions) or normalized title."""
    doi = doi.strip().lower()
    pmid_re = re.compile(rf'^\s*PMID:\s*{re.escape(pmid)}\s*$', re.MULTILINE) if pmid else None
    norm_title = _normalize_title(title) if title else ""
    for data in library:
        if doi and data.get("DOI", "").strip().lower() == doi:
            return data.get("key", "?"), "DOI"
        if pmid and (str(data.get("PMID", "")).strip() == pmid or (pmid_re and pmid_re.search(data.get("extra", "")))):
            return data.get("key", "?"), "PMID"
        if norm_title and _normalize_title(data.get("title", "")) == norm_title:
            return data.get("key", "?"), "title"
    return None


# ---------------------------------------------------------------------------
# PubMed (NCBI E-utilities)
# ---------------------------------------------------------------------------

def _parse_pmids(pmid: str) -> list[str]:
    return [p for p in re.split(r'[\s,;]+', pmid.strip()) if p]


async def make_pubmed_summary_request(pmids: list[str]) -> Any:
    """Fetch PubMed esummary records for PMIDs."""
    params = {"db": "pubmed", "retmode": "json", "id": ",".join(pmids), "tool": NCBI_TOOL}
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                PUBMED_ESUMMARY_URL,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=30.0,
            )
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as e:
            return {"error": f"HTTP {e.response.status_code}"}
        except Exception as e:
            return {"error": str(e)}


def _pubmed_article_id(record: dict, idtype: str) -> str:
    for aid in record.get("articleids", []):
        if aid.get("idtype") == idtype:
            return aid.get("value", "")
    return ""


def _pubmed_creator(name: str) -> dict:
    # PubMed summary names are "Lastname Initials" (e.g. "Yamada K"); collective names have no initials
    parts = name.rsplit(" ", 1)
    if len(parts) == 2 and re.fullmatch(r'[A-Z]{1,4}', parts[1]):
        return {"creatorType": "author", "firstName": parts[1], "lastName": parts[0]}
    return {"creatorType": "author", "lastName": name, "fieldMode": 1}


def _pubmed_to_zotero_item(record: dict) -> dict:
    pmid = record.get("uid", "")
    pmcid = _pubmed_article_id(record, "pmc")
    title = record.get("title", "")
    if title.endswith("."):
        title = title[:-1]
    creators = [
        _pubmed_creator(a.get("name", ""))
        for a in record.get("authors", [])
        if a.get("authtype", "Author") == "Author" and a.get("name")
    ]
    extra = [f"PMID: {pmid}"]
    if pmcid:
        extra.append(f"PMCID: {pmcid}")
    lang = record.get("lang", [])
    item = {
        "itemType": "journalArticle",
        "title": title,
        "creators": creators,
        "date": record.get("pubdate", "") or record.get("epubdate", ""),
        "publicationTitle": record.get("fulljournalname", "") or record.get("source", ""),
        "journalAbbreviation": record.get("source", ""),
        "volume": record.get("volume", ""),
        "issue": record.get("issue", ""),
        "pages": record.get("pages", ""),
        "ISSN": record.get("issn", "") or record.get("essn", ""),
        "language": lang[0] if lang else "",
        "url": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
        "libraryCatalog": "PubMed",
        "extra": "\n".join(extra),
    }
    return {k: v for k, v in item.items() if v != "" or k in ("itemType", "title", "creators")}


# ---------------------------------------------------------------------------
# Open-access PDF lookup (PMC Open Access subset on AWS, Unpaywall, Europe PMC)
# ---------------------------------------------------------------------------

async def _doi_to_pmcid(doi: str) -> str:
    """Resolve a DOI to a PMCID using the NCBI ID converter. Returns "" if not in PMC."""
    params = {"ids": doi, "format": "json", "tool": NCBI_TOOL}
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(NCBI_IDCONV_URL, params=params, headers={"User-Agent": USER_AGENT}, timeout=30.0)
            response.raise_for_status()
            records = response.json().get("records", [])
        except Exception:
            return ""
    return records[0].get("pmcid", "") if records else ""


async def _pmc_pdf_url(pmcid: str) -> str:
    """Find the PDF URL of the latest version of a PMC article in the PMC Open Access S3 bucket.

    pmc.ncbi.nlm.nih.gov (and at times europepmc.org) block non-browser PDF downloads, but the
    PMC Cloud Service bucket (pmc-oa-opendata) serves the OA subset over plain HTTPS.
    """
    pmcid = pmcid.strip().upper()
    if not re.fullmatch(r'PMC\d+', pmcid):
        return ""
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                PMC_OA_BUCKET_URL,
                params={"list-type": "2", "prefix": f"{pmcid}.", "delimiter": "/"},
                timeout=30.0,
            )
            response.raise_for_status()
            versions = [int(v) for v in re.findall(rf'<Prefix>{pmcid}\.(\d+)/</Prefix>', response.text)]
            if not versions:
                return ""
            version_dir = f"{pmcid}.{max(versions)}"
            response = await client.get(f"{PMC_OA_BUCKET_URL}{version_dir}/{version_dir}.json", timeout=30.0)
            response.raise_for_status()
            pdf_url = response.json().get("pdf_url") or ""
        except Exception:
            return ""
    if pdf_url.startswith("s3://pmc-oa-opendata/"):
        pdf_url = PMC_OA_BUCKET_URL + pdf_url[len("s3://pmc-oa-opendata/"):].split("?", 1)[0]
    return pdf_url


async def _unpaywall_lookup(doi: str) -> tuple[list[str], str]:
    """Return (OA PDF URLs, status note) from Unpaywall. Requires the UNPAYWALL_EMAIL environment variable."""
    email = os.environ.get("UNPAYWALL_EMAIL", "").strip()
    if not email:
        return [], "skipped (UNPAYWALL_EMAIL is not set)"
    if not doi:
        return [], "skipped (no DOI)"
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                f"{UNPAYWALL_API_BASE}{urllib.parse.quote(doi, safe='/')}",
                params={"email": email},
                headers={"User-Agent": USER_AGENT},
                timeout=30.0,
            )
            if response.status_code == 404:
                return [], "DOI not known to Unpaywall"
            response.raise_for_status()
            data = response.json()
        except Exception as e:
            return [], f"request failed ({e.__class__.__name__})"
    if not data.get("is_oa"):
        return [], "no open-access version (closed access)"
    locations = [data.get("best_oa_location") or {}] + (data.get("oa_locations") or [])
    urls: list[str] = []
    landing: list[str] = []
    for loc in locations:
        loc = loc or {}
        url = loc.get("url_for_pdf")
        if url and url not in urls:
            urls.append(url)
        page = loc.get("url_for_landing_page") or loc.get("url")
        if not url and page and page not in landing:
            landing.append(page)
    if urls:
        return urls, f"{len(urls)} PDF URL(s)"
    return [], "open access, but no direct PDF link" + (f" (landing page: {landing[0]})" if landing else "")


async def _unpaywall_pdf_urls(doi: str) -> list[str]:
    return (await _unpaywall_lookup(doi))[0]


def _europepmc_pdf_url(pmcid: str) -> str:
    return f"https://europepmc.org/articles/{pmcid}?pdf=render"


async def _europepmc_lookup(doi: str, pmcid: str) -> tuple[list[str], str, str]:
    """Return (free PDF URLs, status note, PMCID) from the Europe PMC REST API.

    Europe PMC also lists articles that are free to read in PMC but not in the PMC Open Access
    subset (e.g. publisher-deposited back issues), which the PMC Cloud Service bucket does not hold.
    """
    if pmcid:
        query = f"PMCID:{pmcid}"
    elif doi:
        query = f'DOI:"{doi}"'
    else:
        return [], "skipped (no DOI or PMCID)", ""
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                EUROPEPMC_SEARCH_URL,
                params={"query": query, "resultType": "core", "format": "json", "pageSize": "5"},
                headers={"User-Agent": USER_AGENT},
                timeout=60.0,  # the core search is sometimes slow (30 s+)
            )
            response.raise_for_status()
            results = response.json().get("resultList", {}).get("result", [])
        except Exception as e:
            return [], f"request failed ({e.__class__.__name__})", ""
    if pmcid:
        record = next((r for r in results if (r.get("pmcid") or "").upper() == pmcid), None)
    else:
        record = next((r for r in results if (r.get("doi") or "").lower() == doi.lower()), None)
    if not record:
        return [], "not indexed in Europe PMC", ""
    found_pmcid = (record.get("pmcid") or pmcid).upper()
    urls: list[str] = []
    # Europe PMC's own links first, then the ones it took from Unpaywall etc.
    links = sorted(
        (record.get("fullTextUrlList") or {}).get("fullTextUrl", []),
        key=lambda ft: ft.get("site") != "Europe_PMC",
    )
    for ft in links:
        url = ft.get("url") or ""
        if ft.get("documentStyle") == "pdf" and ft.get("availabilityCode") in ("OA", "F") and url:
            if url.lower() not in (u.lower() for u in urls):
                urls.append(url)
    if found_pmcid and record.get("inEPMC") == "Y" and not urls:
        urls.append(_europepmc_pdf_url(found_pmcid))
    if not urls:
        return [], "no free PDF listed", found_pmcid
    if found_pmcid:
        oa = "in the OA subset" if record.get("isOpenAccess") == "Y" else "free to read, not in the OA subset"
        note = f"{found_pmcid} {oa}; {len(urls)} PDF URL(s) (europepmc.org may show a browser check to automated clients)"
    else:
        note = f"{len(urls)} free PDF URL(s)"
    return urls, note, found_pmcid


@dataclass
class OALookup:
    doi: str
    pmcid: str
    candidates: list[tuple[str, str]] = field(default_factory=list)
    log: list[str] = field(default_factory=list)

    def manual_urls(self) -> list[str]:
        """Pages a human can open in a browser to download the PDF."""
        urls = []
        if self.pmcid:
            urls += [f"https://pmc.ncbi.nlm.nih.gov/articles/{self.pmcid}/", _europepmc_pdf_url(self.pmcid)]
        if self.doi:
            urls.append(f"https://doi.org/{self.doi}")
        return urls

    def report(self, manual_hint: bool = True) -> str:
        text = "Sources checked:\n" + "\n".join(f"- {line}" for line in self.log)
        manual = self.manual_urls() if manual_hint else []
        if manual:
            text += (
                "\nTo get the PDF manually, open one of these in a browser, download it, "
                "and pass the file to zotero_attach_pdf (file_path):\n"
                + "\n".join(f"- {u}" for u in manual)
            )
        return text


async def _find_oa_pdf_urls(doi: str = "", pmcid: str = "") -> OALookup:
    """Collect candidate (source, url) pairs for an open-access PDF, in order: PMC Open Access subset,
    Unpaywall, Europe PMC. Each source adds a line describing what it found to the lookup log."""
    pmcid = pmcid.strip().upper()
    lookup = OALookup(doi=doi, pmcid=pmcid)
    log = lookup.log

    def add(source: str, url: str) -> None:
        if url.lower() not in (u.lower() for _, u in lookup.candidates):
            lookup.candidates.append((source, url))

    if not pmcid and doi:
        pmcid = await _doi_to_pmcid(doi)
        if not pmcid:
            log.append("PMC: no PMCID for this DOI (not in PubMed Central)")
    elif not pmcid:
        log.append("PMC: skipped (no DOI or PMCID)")
    if pmcid:
        url = await _pmc_pdf_url(pmcid)
        if url:
            add(f"PMC ({pmcid})", url)
            log.append(f"PMC: {pmcid} found in the Open Access subset")
        else:
            log.append(f"PMC: {pmcid} is not in the PMC Open Access subset (no redistributable PDF)")
    urls, note = await _unpaywall_lookup(doi)
    log.append(f"Unpaywall: {note}")
    for url in urls:
        add("Unpaywall", url)
    urls, note, epmc_pmcid = await _europepmc_lookup(doi, pmcid)
    log.append(f"Europe PMC: {note}")
    for url in urls:
        add("Europe PMC", url)
    lookup.pmcid = pmcid or epmc_pmcid
    return lookup


_BOT_CHECK_MARKERS = (b"_cf_chl", b"challenge-platform", b"just a moment", b"checking your browser", b"recaptcha", b"captcha")


def _looks_like_bot_check(content: bytes) -> bool:
    head = content[:20000].lower()
    return any(marker in head for marker in _BOT_CHECK_MARKERS)


async def _download_pdf_checked(url: str) -> tuple[bytes | None, str]:
    """Download a URL. Returns (PDF bytes, "") or (None, reason)."""
    async with httpx.AsyncClient(follow_redirects=True) as client:
        try:
            response = await client.get(url, headers={"User-Agent": USER_AGENT}, timeout=60.0)
        except Exception as e:
            return None, f"download failed ({e.__class__.__name__})"
    content = response.content
    if _looks_like_bot_check(content) and not content.startswith(b"%PDF"):
        return None, f"blocked by a browser check (CAPTCHA/Cloudflare, HTTP {response.status_code}); open it in a browser instead"
    if response.status_code != 200:
        return None, f"HTTP {response.status_code} (publisher may block automated downloads)"
    if len(content) > MAX_PDF_BYTES:
        return None, f"larger than {MAX_PDF_BYTES // (1024 * 1024)} MB"
    if not content.startswith(b"%PDF"):
        ctype = response.headers.get("content-type", "?").split(";")[0]
        return None, f"not a PDF (got {ctype}; likely a landing or bot-check page)"
    return content, ""


_PMC_HOSTS = ("pmc.ncbi.nlm.nih.gov", "www.ncbi.nlm.nih.gov", "ncbi.nlm.nih.gov", "europepmc.org", "www.europepmc.org")


def _pmcid_from_url(url: str) -> str:
    """Return the PMCID of a PMC / Europe PMC article URL, or ""."""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return ""
    if (parsed.hostname or "").lower() not in _PMC_HOSTS:
        return ""
    m = re.search(r'(?i)\bPMC(\d+)\b', parsed.path + "?" + parsed.query)
    return f"PMC{m.group(1)}" if m else ""


async def _pmc_url_alternatives(url: str) -> list[tuple[str, str]]:
    """For a PMC or Europe PMC URL (often behind a browser check), return other (source, url) pairs for
    the same article: the PMC Open Access bucket copy, then the Europe PMC PDF rendering."""
    pmcid = _pmcid_from_url(url)
    if not pmcid:
        return []
    alternatives = []
    bucket_url = await _pmc_pdf_url(pmcid)
    if bucket_url:
        alternatives.append((f"PMC Open Access bucket ({pmcid})", bucket_url))
    alternatives.append((f"Europe PMC ({pmcid})", _europepmc_pdf_url(pmcid)))
    return [(s, u) for s, u in alternatives if u.lower() != url.lower()]


async def make_connector_save_attachment(session_id: str, parent_id: str, url: str, content: bytes) -> Any:
    """POST PDF bytes to the connector saveAttachment endpoint (parent must be saved in the same session)."""
    metadata = {"sessionID": session_id, "parentItemID": parent_id, "title": "Full Text PDF", "url": url}
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                f"{ZOTERO_CONNECTOR_BASE}saveAttachment",
                headers={
                    "User-Agent": USER_AGENT,
                    "Content-Type": "application/pdf",
                    "X-Metadata": json.dumps(metadata),
                },
                content=content,
                timeout=120.0,
            )
            if response.status_code != 201:
                return {"error": f"HTTP {response.status_code}: {response.text.strip()}"}
            return {"success": True}
        except Exception as e:
            return {"error": str(e)}


async def make_connector_resolver_save(session_id: str, item_id: str) -> Any:
    """Ask Zotero to find and attach an OA PDF itself (same mechanism as "Find Available PDF")."""
    async with httpx.AsyncClient() as client:
        try:
            response = await client.post(
                f"{ZOTERO_CONNECTOR_BASE}saveAttachmentFromResolver",
                headers={"User-Agent": USER_AGENT, "Content-Type": "application/json"},
                json={"sessionID": session_id, "itemID": item_id},
                timeout=180.0,
            )
            if response.status_code != 201:
                return {"error": f"HTTP {response.status_code}: {response.text.strip()}"}
            return {"success": True, "title": response.text}
        except Exception as e:
            return {"error": str(e)}


async def _attach_oa_pdf(session_id: str, item_id: str, doi: str, pmcid: str) -> str:
    lookup = await _find_oa_pdf_urls(doi, pmcid)
    for source, url in lookup.candidates:
        content, reason = await _download_pdf_checked(url)
        if content is None:
            lookup.log.append(f"{source} candidate {url}: {reason}")
            continue
        result = await make_connector_save_attachment(session_id, item_id, url, content)
        if "error" not in result:
            return f"PDF attached from {source}."
        lookup.log.append(f"{source} candidate {url}: Zotero did not accept the attachment ({result['error'][:200]})")
    result = await make_connector_resolver_save(session_id, item_id)
    if "error" not in result:
        return "PDF attached via Zotero's OA resolver."
    lookup.log.append(f"Zotero OA resolver: nothing attached ({result['error'][:200]})")
    return "No open-access PDF could be attached.\n" + lookup.report()


# ---------------------------------------------------------------------------
# Adding items
# ---------------------------------------------------------------------------

async def _save_new_item(zotero_item: dict, uri: str, attach_pdf: bool, doi: str = "", pmcid: str = "") -> str:
    """Save an item via the connector; optionally attach an OA PDF in the same session.

    Returns "" on success (or a PDF status note), or an error message starting with "Zotero API error".
    """
    session_id = uuid.uuid4().hex
    item_id = uuid.uuid4().hex[:8]
    result = await make_connector_save([{**zotero_item, "id": item_id}], uri, session_id)
    if "error" in result:
        return f"Zotero API error while adding item: {result['error']}"
    if not attach_pdf:
        return ""
    return await _attach_oa_pdf(session_id, item_id, doi, pmcid)


async def _add_doi(
    doi: str,
    library: list[dict],
    attach_pdf: bool,
    pmid: str = "",
    pmcid: str = "",
) -> str:
    crossref_data = await make_crossref_request(doi)
    if "error" in crossref_data:
        return f"DOI not found in CrossRef: {crossref_data['error']}"

    message = crossref_data.get("message", {})
    canonical_doi = message.get("DOI", doi)

    found = _find_duplicate(library, doi=canonical_doi, pmid=pmid)
    if found:
        return f"Item already exists in Zotero (key: {found[0]}, matched by {found[1]})."

    zotero_item = _crossref_to_zotero_item(message)
    extra = ([f"PMID: {pmid}"] if pmid else []) + ([f"PMCID: {pmcid}"] if pmcid else [])
    if extra:
        zotero_item["extra"] = "\n".join(extra)
    note = await _save_new_item(zotero_item, f"https://doi.org/{canonical_doi}", attach_pdf, canonical_doi, pmcid)
    if note.startswith("Zotero API error"):
        return note
    # Make later identifiers in the same call see this item as existing
    library.append({**zotero_item, "key": "(just added)"})

    title_list = message.get("title", [""])
    title = title_list[0] if title_list else "(no title)"
    return f'Successfully added: "{title}" (DOI: {canonical_doi})' + (f" {note}" if note else "")


@mcp.tool(annotations=WRITE_WEB)
async def add_item_by_doi(doi: str, attach_pdf: bool = False) -> str:
    """Add an item to the Zotero library by DOI. Fetches metadata from CrossRef, checks for duplicates by DOI, and creates the item only if it does not already exist. If attach_pdf is true, also attaches an open-access PDF (PMC Open Access subset, Unpaywall if UNPAYWALL_EMAIL is set, Europe PMC, then Zotero's own OA resolver); if none can be downloaded, the result lists the sources tried and browser URLs for a manual download."""
    doi = _sanitize_doi(doi)
    if not doi:
        return "Invalid DOI: empty string."
    library = await _load_library_items()
    if isinstance(library, str):
        return f"Zotero API error: {library}"
    return await _add_doi(doi, library, attach_pdf)


@mcp.tool(annotations=WRITE_WEB)
async def add_item_by_pmid(pmid: str, attach_pdf: bool = False) -> str:
    """Add items to the Zotero library by PubMed ID. Accepts one PMID or several separated by commas/spaces. If the article has a DOI, metadata comes from CrossRef (same as add_item_by_doi); otherwise it is built from PubMed. Duplicates (DOI, PMID in Extra, or identical title) are skipped. If attach_pdf is true, also attaches an open-access PDF."""
    pmids = _parse_pmids(pmid)
    if not pmids:
        return "Invalid PMID: empty string."
    invalid = [p for p in pmids if not p.isdigit()]
    if invalid:
        return f"Invalid PMID(s): {', '.join(invalid)}. PMIDs must be numeric."

    summary = await make_pubmed_summary_request(pmids)
    if "error" in summary:
        return f"PubMed error: {summary['error']}"
    records = summary.get("result", {})

    library = await _load_library_items()
    if isinstance(library, str):
        return f"Zotero API error: {library}"

    lines = []
    for p in pmids:
        record = records.get(p, {})
        if not record or "error" in record:
            lines.append(f"PMID {p}: not found in PubMed.")
            continue
        doi = _pubmed_article_id(record, "doi")
        pmcid = _pubmed_article_id(record, "pmc")
        if doi:
            result = await _add_doi(doi, library, attach_pdf, pmid=p, pmcid=pmcid)
            if not result.startswith("DOI not found in CrossRef"):
                lines.append(f"PMID {p}: {result}")
                continue
            # DOI not registered in CrossRef: fall back to PubMed metadata

        zotero_item = _pubmed_to_zotero_item(record)
        found = _find_duplicate(library, doi=doi, pmid=p, title=zotero_item.get("title", ""))
        if found:
            lines.append(f"PMID {p}: Item already exists in Zotero (key: {found[0]}, matched by {found[1]}).")
            continue
        if doi:
            zotero_item["DOI"] = doi
        note = await _save_new_item(zotero_item, zotero_item["url"], attach_pdf, doi, pmcid)
        if note.startswith("Zotero API error"):
            lines.append(f"PMID {p}: {note}")
            continue
        library.append({**zotero_item, "key": "(just added)"})
        lines.append(
            f'PMID {p}: Successfully added from PubMed metadata: "{zotero_item["title"]}"'
            + (f" {note}" if note else "")
        )
    return "\n".join(lines)


@mcp.tool(annotations=READ_WEB)
async def find_oa_pdf(doi: str = "", pmcid: str = "") -> str:
    """Find open-access / free PDF URLs for a DOI and/or PMCID (PMC Open Access subset, Unpaywall if UNPAYWALL_EMAIL is set, Europe PMC). URLs are not downloaded or checked here. Read-only: does not modify Zotero. To attach a PDF to an existing item, use zotero_attach_pdf."""
    doi = _sanitize_doi(doi)
    if not doi and not pmcid.strip():
        return "Provide a DOI or a PMCID."
    lookup = await _find_oa_pdf_urls(doi, pmcid)
    if not lookup.candidates:
        return f"No open-access PDF found.\n{lookup.report()}"
    return "\n".join(f"[{source}] {url}" for source, url in lookup.candidates) + f"\n\n{lookup.report(manual_hint=False)}"


# ---------------------------------------------------------------------------
# Local API writes (Zotero 10+)
# ---------------------------------------------------------------------------

APP_NAME = "Zotero MCP"
AUTHORIZE_TIMEOUT = 180.0
CONFIG_DIR = Path(os.environ.get("ZOTERO_MCP_CONFIG_DIR", "~/.config/masaki39-zotero-mcp")).expanduser()
KEY_FILE = CONFIG_DIR / "local-api-key.json"

_auth: dict[str, Any] = {"server_id": None, "key": None, "remember": False, "from_env": False}


class ZoteroWriteError(Exception):
    pass


def _env_key() -> str:
    return os.environ.get("ZOTERO_LOCAL_API_KEY", "").strip()


def _load_saved_key(server_id: str) -> str | None:
    try:
        saved = json.loads(KEY_FILE.read_text())
    except Exception:
        return None
    return saved.get("key") if saved.get("server_id") == server_id else None


def _save_key(server_id: str, key: str) -> None:
    try:
        CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        CONFIG_DIR.chmod(0o700)
        tmp = KEY_FILE.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"server_id": server_id, "key": key}, f)
        os.replace(tmp, KEY_FILE)
    except Exception:
        pass


def _forget_key() -> None:
    _auth["key"] = None
    _auth["remember"] = False
    if _auth["from_env"]:
        return
    try:
        KEY_FILE.unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


async def _server_id(client: httpx.AsyncClient, refresh: bool = False) -> str:
    if _auth["server_id"] and not refresh:
        return _auth["server_id"]
    response = await client.get(f"{ZOTERO_API_BASE}items?limit=1&format=keys", headers={"User-Agent": USER_AGENT}, timeout=30.0)
    if response.status_code == 403:
        raise ZoteroWriteError("Zotero local API is disabled. Enable it in Zotero Settings → Advanced.")
    server_id = response.headers.get("Zotero-Server-ID")
    if not server_id:
        raise ZoteroWriteError("Zotero did not return a Zotero-Server-ID. Write support requires Zotero 10 or later.")
    if server_id != _auth["server_id"]:
        _auth.update(server_id=server_id, key=None, remember=False)
    return server_id


async def _api_key(client: httpx.AsyncClient) -> str:
    if _auth["key"]:
        return _auth["key"]
    server_id = await _server_id(client)
    if _env_key():
        if _auth["from_env"]:
            raise ZoteroWriteError("ZOTERO_LOCAL_API_KEY was rejected by Zotero (revoked or wrong). Update or unset it.")
        _auth.update(key=_env_key(), remember=True, from_env=True)
        return _auth["key"]
    saved = _load_saved_key(server_id)
    if saved:
        _auth.update(key=saved, remember=True)
        return saved
    try:
        response = await client.post(
            f"{ZOTERO_LOCAL_BASE}local/authorize",
            headers={"User-Agent": USER_AGENT, "Zotero-Server-ID": server_id, "Content-Type": "application/json"},
            json={"appName": APP_NAME},
            timeout=AUTHORIZE_TIMEOUT,
        )
    except httpx.TimeoutException:
        raise ZoteroWriteError("Timed out waiting for approval in Zotero. Ask the user to approve the write request dialog in Zotero.")
    if response.status_code == 403:
        raise ZoteroWriteError("The user denied write access in Zotero.")
    if response.status_code == 429:
        raise ZoteroWriteError(f"Too many authorization requests. Retry after {response.headers.get('Retry-After', 'a while')} seconds.")
    if response.status_code != 200:
        raise ZoteroWriteError(f"Authorization failed: HTTP {response.status_code} {response.text.strip()}")
    try:
        data = response.json()
    except ValueError:
        data = {}
    key = data.get("key")
    if not key:
        raise ZoteroWriteError("Authorization response did not contain a key.")
    remember = bool(data.get("remember"))
    _auth.update(key=key, remember=remember)
    if remember:
        _save_key(server_id, key)
    return key


async def make_zotero_write(
    method: str,
    endpoint: str,
    *,
    json_body: Any = None,
    data: dict | None = None,
    headers: dict | None = None,
) -> httpx.Response:
    """Send an authorized write request to the Zotero local API. Re-authorizes once on 401.
    Raises ZoteroWriteError for connection problems and authorization failures."""
    try:
        return await _zotero_write(method, endpoint, json_body=json_body, data=data, headers=headers)
    except httpx.HTTPError as e:
        raise ZoteroWriteError(f"Could not reach Zotero (is it running?): {e}")


async def _zotero_write(method: str, endpoint: str, *, json_body: Any, data: dict | None, headers: dict | None) -> httpx.Response:
    async with httpx.AsyncClient() as client:
        for attempt in range(2):
            server_id = await _server_id(client, refresh=attempt > 0)
            key = await _api_key(client)
            request_headers = {
                "User-Agent": USER_AGENT,
                "Zotero-Server-ID": server_id,
                "Zotero-API-Key": key,
                **(headers or {}),
            }
            response = await client.request(
                method,
                f"{ZOTERO_API_BASE}{endpoint}",
                headers=request_headers,
                json=json_body,
                data=data,
                timeout=60.0,
            )
            if response.status_code == 401:
                _forget_key()
                continue
            returned_id = response.headers.get("Zotero-Server-ID")
            if response.status_code in (412, 428) and returned_id and returned_id != server_id:
                continue  # different database: refresh the server ID and re-authorize
            if response.status_code == 428:
                continue
            if not _auth["remember"] and 200 <= response.status_code < 300:
                _auth["key"] = None  # one-time keys are consumed by the first successful write
            return response
    raise ZoteroWriteError(
        "Zotero rejected the write after re-authorizing (missing/mismatched Zotero-Server-ID or invalid key)."
    )


def _write_error(response: httpx.Response) -> str:
    return f"HTTP {response.status_code}: {response.text.strip()[:500]}"


async def _get_item_data(item_key: str) -> dict | str:
    data = await make_zotero_request(f"items/{item_key}")
    if isinstance(data, dict) and "error" in data:
        return f"Zotero API error: {data['error']}"
    return data.get("data", {})


async def _patch_item(item_key: str, version: int, changes: dict) -> str | None:
    """PATCH an item. Returns an error message, or None on success."""
    try:
        response = await make_zotero_write(
            "PATCH",
            f"items/{item_key}",
            json_body=changes,
            headers={"If-Unmodified-Since-Version": str(version)},
        )
    except ZoteroWriteError as e:
        return str(e)
    if response.status_code == 412:
        return "The item was modified in the meantime. Read it again and retry."
    if response.status_code not in (200, 204):
        return _write_error(response)
    return None


async def _create_items(items: list[dict]) -> tuple[list[str], list[str]]:
    """POST new items/notes/attachments. Returns (created keys, error messages)."""
    try:
        response = await make_zotero_write("POST", "items", json_body=items, headers={"Content-Type": "application/json"})
    except ZoteroWriteError as e:
        return [], [str(e)]
    if response.status_code != 200:
        return [], [_write_error(response)]
    try:
        result = response.json()
    except ValueError:
        return [], [f"Unexpected response from Zotero: {response.text[:200]}"]
    keys = [v if isinstance(v, str) else v.get("key", "?") for v in result.get("success", {}).values()]
    if not keys:
        keys = [v.get("key", "?") for v in result.get("successful", {}).values()]
    errors = [f"{v.get('code', '?')}: {v.get('message', '')}" for v in result.get("failed", {}).values()]
    if not keys and not errors:
        errors = ["Zotero created nothing (empty response)."]
    return keys, errors


def _text_to_note_html(text: str) -> str:
    if re.search(r'<(p|div|h[1-6]|ul|ol|br|span|strong|em|a)\b', text, re.IGNORECASE):
        return text
    paragraphs = [p for p in re.split(r'\n\s*\n', text.strip()) if p.strip()]
    return "".join(f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs)


READ_ONLY_FIELDS = {"key", "version", "dateAdded", "dateModified", "parentItem", "itemType"}


@mcp.tool(annotations=WRITE)
async def zotero_update_item(itemKey: str, fields: dict[str, Any]) -> str:
    """Update fields of an existing Zotero item (or note) via the local API. `fields` maps Zotero field names to new values, e.g. {"title": "...", "extra": "...", "date": "2024", "creators": [{"creatorType": "author", "firstName": "A", "lastName": "B"}], "note": "<p>...</p>"}. Only the given fields change; an empty string clears a field. Use zotero_add_tags / zotero_add_to_collection for tags and collections."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    if not fields:
        return "No fields given."
    blocked = sorted(set(fields) & (READ_ONLY_FIELDS | {"deleted", "tags", "collections"}))
    if blocked:
        return (
            f"These fields cannot be changed here: {', '.join(blocked)}. "
            "Use zotero_add_tags/zotero_remove_tags, zotero_add_to_collection/zotero_remove_from_collection or zotero_trash_item."
        )
    item = await _get_item_data(itemKey)
    if isinstance(item, str):
        return item
    changes = dict(fields)
    if item.get("itemType") == "note" and isinstance(changes.get("note"), str):
        changes["note"] = _text_to_note_html(changes["note"])
    error = await _patch_item(itemKey, item.get("version", 0), changes)
    if error:
        return f"Failed to update {itemKey}: {error}"
    return f"Updated {itemKey}: {', '.join(sorted(changes))}."


def _parse_keys(keys: list[str] | str) -> list[str]:
    if isinstance(keys, str):
        keys = re.split(r'[\s,]+', keys)
    return [k.strip() for k in keys if k.strip()]


async def _modify_tags(itemKeys: list[str] | str, tags: list[str], add: bool) -> str:
    tags = [t.strip() for t in tags if t.strip()]
    if not tags:
        return "No tags given."
    lines = []
    for key in _parse_keys(itemKeys):
        if not _validate_item_key(key):
            lines.append(f"{key}: invalid itemKey.")
            continue
        item = await _get_item_data(key)
        if isinstance(item, str):
            lines.append(f"{key}: {item}")
            continue
        current = item.get("tags", [])
        names = {t.get("tag") for t in current}
        if add:
            changed = [t for t in tags if t not in names]
            new_tags = current + [{"tag": t} for t in changed]
        else:
            changed = [t for t in tags if t in names]
            new_tags = [t for t in current if t.get("tag") not in tags]
        if not changed:
            lines.append(f"{key}: no change.")
            continue
        error = await _patch_item(key, item.get("version", 0), {"tags": new_tags})
        lines.append(f"{key}: {error}" if error else f"{key}: {'added' if add else 'removed'} {', '.join(changed)}.")
    return "\n".join(lines) or "No item keys given."


@mcp.tool(annotations=WRITE)
async def zotero_add_tags(itemKeys: list[str], tags: list[str]) -> str:
    """Add tags to one or more existing Zotero items. Existing tags are kept."""
    return await _modify_tags(itemKeys, tags, add=True)


@mcp.tool(annotations=WRITE)
async def zotero_remove_tags(itemKeys: list[str], tags: list[str]) -> str:
    """Remove tags from one or more Zotero items (the tags stay on other items)."""
    return await _modify_tags(itemKeys, tags, add=False)


@mcp.tool(annotations=WRITE)
async def zotero_create_note(parentKey: str, content: str, tags: list[str] | None = None) -> str:
    """Create a child note under an existing Zotero item. `content` may be plain text (blank lines separate paragraphs) or HTML. Use zotero_update_item with {"note": ...} to edit an existing note."""
    if not _validate_item_key(parentKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    if not content.strip():
        return "Note content is empty."
    note = {
        "itemType": "note",
        "parentItem": parentKey,
        "note": _text_to_note_html(content),
        "tags": [{"tag": t} for t in (tags or []) if t.strip()],
        "collections": [],
        "relations": {},
    }
    keys, errors = await _create_items([note])
    if errors:
        return f"Failed to create note: {'; '.join(errors)}"
    return f"Created note {keys[0]} under {parentKey}."


@mcp.tool(annotations=READ)
async def zotero_list_collections() -> str:
    """List all collections in the Zotero library with their keys, parent and item counts."""
    collections = await _get_all("collections")
    if isinstance(collections, str):
        return f"Zotero API error: {collections}"
    if not collections:
        return "No collections."
    by_key = {c["data"]["key"]: c for c in collections}

    def path(c: dict) -> str:
        names, seen = [], set()
        while c and c["data"]["key"] not in seen:
            seen.add(c["data"]["key"])
            names.append(c["data"].get("name", "?"))
            c = by_key.get(c["data"].get("parentCollection") or "")
        return " / ".join(reversed(names))

    lines = sorted(
        f"{path(c)} (key: {c['data']['key']}, items: {c.get('meta', {}).get('numItems', '?')})" for c in collections
    )
    return "\n".join(lines)


@mcp.tool(annotations=WRITE)
async def zotero_create_collection(name: str, parentCollectionKey: str = "") -> str:
    """Create a new collection, optionally as a subcollection of parentCollectionKey."""
    if not name.strip():
        return "Collection name is empty."
    if parentCollectionKey and not _validate_item_key(parentCollectionKey):
        return "Invalid parentCollectionKey format."
    try:
        response = await make_zotero_write(
            "POST",
            "collections",
            json_body=[{"name": name.strip(), "parentCollection": parentCollectionKey or False}],
            headers={"Content-Type": "application/json"},
        )
    except ZoteroWriteError as e:
        return f"Failed to create collection: {e}"
    if response.status_code != 200:
        return f"Failed to create collection: {_write_error(response)}"
    try:
        result = response.json()
    except ValueError:
        return f"Failed to create collection: unexpected response {response.text[:200]}"
    created = list(result.get("success", {}).values()) or [v.get("key") for v in result.get("successful", {}).values()]
    if not created:
        return f"Failed to create collection: {json.dumps(result.get('failed', {}))}"
    return f'Created collection "{name.strip()}" (key: {created[0]}).'


async def _modify_collections(itemKeys: list[str], collectionKey: str, add: bool) -> str:
    if not _validate_item_key(collectionKey):
        return "Invalid collectionKey format."
    lines = []
    for key in itemKeys:
        if not _validate_item_key(key):
            lines.append(f"{key}: invalid itemKey.")
            continue
        item = await _get_item_data(key)
        if isinstance(item, str):
            lines.append(f"{key}: {item}")
            continue
        current = item.get("collections", [])
        if add == (collectionKey in current):
            lines.append(f"{key}: no change.")
            continue
        new = current + [collectionKey] if add else [c for c in current if c != collectionKey]
        error = await _patch_item(key, item.get("version", 0), {"collections": new})
        lines.append(f"{key}: {error}" if error else f"{key}: {'added to' if add else 'removed from'} {collectionKey}.")
    return "\n".join(lines) or "No item keys given."


@mcp.tool(annotations=WRITE)
async def zotero_add_to_collection(itemKeys: list[str], collectionKey: str) -> str:
    """Add one or more top-level items to a collection (use zotero_list_collections to find the key)."""
    return await _modify_collections(itemKeys, collectionKey, add=True)


@mcp.tool(annotations=WRITE)
async def zotero_remove_from_collection(itemKeys: list[str], collectionKey: str) -> str:
    """Remove one or more items from a collection. The items stay in the library."""
    return await _modify_collections(itemKeys, collectionKey, add=False)


@mcp.tool(annotations=DESTRUCTIVE)
async def zotero_trash_item(itemKey: str, restore: bool = False) -> str:
    """Move an item to the Zotero trash (recoverable from the Trash in Zotero), or restore it from the trash with restore=true. Does not delete permanently."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    item = await _get_item_data(itemKey)
    if isinstance(item, str):
        return item
    error = await _patch_item(itemKey, item.get("version", 0), {"deleted": 0 if restore else 1})
    if error:
        return f"Failed to {'restore' if restore else 'trash'} {itemKey}: {error}"
    return f"{'Restored' if restore else 'Moved to trash'}: {itemKey} ({item.get('title') or item.get('itemType')})."


def _safe_filename(title: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\s]+', ' ', title).strip()[:80].strip()
    return f"{name or 'fulltext'}.pdf"


async def _upload_attachment_file(attachment_key: str, content: bytes, filename: str) -> str | None:
    """Upload file bytes to an imported attachment item (3-step local API upload). Returns error or None."""
    params = {
        "md5": hashlib.md5(content).hexdigest(),
        "filename": filename,
        "filesize": str(len(content)),
        "mtime": str(int(time.time() * 1000)),
    }
    try:
        response = await make_zotero_write(
            "POST", f"items/{attachment_key}/file", data=params, headers={"If-None-Match": "*"}
        )
        if response.status_code != 200:
            return f"upload authorization failed ({_write_error(response)})"
        auth = response.json()
        if auth.get("exists"):
            return None
        async with httpx.AsyncClient() as client:
            upload = await client.post(
                auth["url"],
                content=auth.get("prefix", "").encode() + content + auth.get("suffix", "").encode(),
                headers={"User-Agent": USER_AGENT, "Content-Type": auth.get("contentType", "application/pdf")},
                timeout=120.0,
            )
        if upload.status_code not in (200, 201):
            return f"file upload failed (HTTP {upload.status_code}: {upload.text.strip()[:200]})"
        response = await make_zotero_write(
            "POST", f"items/{attachment_key}/file", data={"upload": auth["uploadKey"]}, headers={"If-None-Match": "*"}
        )
        if response.status_code not in (200, 204):
            return f"upload registration failed ({_write_error(response)})"
    except ZoteroWriteError as e:
        return str(e)
    except (httpx.HTTPError, ValueError, KeyError) as e:
        return f"unexpected upload error: {e!r}"
    return None


async def _attach_pdf_bytes(parent: dict, content: bytes, source_url: str = "", title: str = "Full Text PDF") -> str:
    filename = _safe_filename(parent.get("title", ""))
    attachment = {
        "itemType": "attachment",
        "parentItem": parent["key"],
        "linkMode": "imported_url" if source_url else "imported_file",
        "title": title,
        "contentType": "application/pdf",
        "filename": filename,
        "tags": [],
        "relations": {},
    }
    if source_url:
        attachment["url"] = source_url
    keys, errors = await _create_items([attachment])
    if errors or not keys:
        return f"Failed to create attachment item: {'; '.join(errors) or 'unknown error'}"
    error = await _upload_attachment_file(keys[0], content, filename)
    if error:
        await _patch_item_quiet_trash(keys[0])
        return f"Failed to upload PDF: {error}"
    return f"PDF attached to {parent['key']} (attachment key: {keys[0]})."


async def _patch_item_quiet_trash(item_key: str) -> None:
    """Trash an attachment item left empty after a failed upload."""
    item = await _get_item_data(item_key)
    if isinstance(item, dict):
        await _patch_item(item_key, item.get("version", 0), {"deleted": 1})


def _item_pmcid(item: dict) -> str:
    if item.get("PMCID"):
        return str(item["PMCID"]).strip()
    m = re.search(r'^\s*PMCID:\s*(PMC\d+)\s*$', item.get("extra", ""), re.MULTILINE | re.IGNORECASE)
    return m.group(1).upper() if m else ""


@mcp.tool(annotations=WRITE_WEB)
async def zotero_attach_pdf(itemKey: str, file_path: str = "", url: str = "") -> str:
    """Attach a PDF to an existing Zotero item. With file_path, imports a local PDF file; with url, downloads that PDF (for a PMC / Europe PMC article URL, the PMC Open Access bucket and Europe PMC copies are tried too); with neither, looks up an open-access PDF from the item's DOI/PMCID (PMC Open Access subset, Unpaywall if UNPAYWALL_EMAIL is set, Europe PMC). Only real PDFs are attached. If nothing can be downloaded, the result lists browser URLs for a manual download."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    parent = await _get_item_data(itemKey)
    if isinstance(parent, str):
        return parent
    if parent.get("itemType") in ("attachment", "note"):
        return "Attachments can only be added to regular items, not to notes or attachments."

    if file_path:
        path = Path(file_path).expanduser()
        try:
            content = path.read_bytes()
        except Exception as e:
            return f"Cannot read file: {e}"
        if len(content) > MAX_PDF_BYTES:
            return f"The file is larger than {MAX_PDF_BYTES // (1024 * 1024)} MB."
        if not content.startswith(b"%PDF"):
            return "The file is not a PDF."
        return await _attach_pdf_bytes(parent, content)

    if url:
        content, reason = await _download_pdf_checked(url)
        if content is not None:
            return await _attach_pdf_bytes(parent, content, source_url=url)
        alternatives = await _pmc_url_alternatives(url)
        if not alternatives:
            return f"Could not download a PDF from that URL: {reason}."
        tried = [f"{url}: {reason}"]
        for source, candidate in alternatives:
            content, alt_reason = await _download_pdf_checked(candidate)
            if content is not None:
                return f"[{source}, instead of {url}] " + await _attach_pdf_bytes(parent, content, source_url=candidate)
            tried.append(f"{source} {candidate}: {alt_reason}")
        pmcid = _pmcid_from_url(url)
        manual = OALookup(doi=_sanitize_doi(parent.get("DOI", "")), pmcid=pmcid).manual_urls()
        return (
            f"Could not download a PDF for {pmcid}.\nTried:\n" + "\n".join(f"- {t}" for t in tried)
            + "\nTo get the PDF manually, open one of these in a browser, download it, and pass the file as file_path:\n"
            + "\n".join(f"- {u}" for u in manual)
        )

    doi = _sanitize_doi(parent.get("DOI", ""))
    pmcid = _item_pmcid(parent)
    if not doi and not pmcid:
        return "The item has no DOI or PMCID, so no open-access PDF can be looked up. Pass file_path or url."
    lookup = await _find_oa_pdf_urls(doi, pmcid)
    for source, candidate in lookup.candidates:
        content, reason = await _download_pdf_checked(candidate)
        if content is None:
            lookup.log.append(f"{source} candidate {candidate}: {reason}")
            continue
        return f"[{source}] " + await _attach_pdf_bytes(parent, content, source_url=candidate)
    ids = ", ".join(x for x in (f"DOI {doi}" if doi else "", lookup.pmcid) if x)
    return (
        f"No downloadable open-access PDF found for {itemKey} ({ids}).\n"
        + lookup.report()
        + "\nAlternatively, try Zotero's \"Find Available PDF\"."
    )


# ---------------------------------------------------------------------------
# More library tools: items, tags, collections, annotations, citations
# ---------------------------------------------------------------------------

@mcp.tool(annotations=WRITE)
async def zotero_create_item(fields: dict[str, Any], collectionKeys: list[str] | None = None, tags: list[str] | None = None) -> str:
    """Create a new item from metadata you supply, for things without a DOI/PMID (books, web pages, reports, ...). Use add_item_by_doi / add_item_by_pmid when an identifier exists. `fields` must include "itemType" (e.g. "book", "webpage", "report", "journalArticle") and usually "title" and "creators" ([{"creatorType": "author", "firstName": "...", "lastName": "..."}] or [{"creatorType": "author", "name": "Organization"}])."""
    item_type = fields.get("itemType")
    if not item_type:
        return 'fields must include "itemType".'
    item = {k: v for k, v in fields.items() if k not in READ_ONLY_FIELDS or k == "itemType"}
    item.setdefault("creators", [])
    bad = [c for c in (collectionKeys or []) if not _validate_item_key(c)]
    if bad:
        return f"Invalid collection key(s): {', '.join(bad)}."
    existing_tags = [t if isinstance(t, dict) else {"tag": str(t)} for t in item.get("tags", [])]
    item["tags"] = existing_tags + [{"tag": t} for t in (tags or []) if t.strip()]
    item["collections"] = list(collectionKeys or [])
    item.setdefault("relations", {})
    library = await _load_library_items()
    if isinstance(library, list):
        found = _find_duplicate(library, doi=str(fields.get("DOI", "")), title=str(fields.get("title", "")))
        if found:
            return f"Item already exists in Zotero (key: {found[0]}, matched by {found[1]}). Not created."
    keys, errors = await _create_items([item])
    if errors:
        return f"Failed to create item: {'; '.join(errors)}"
    return f'Created {item_type} "{fields.get("title", "")}" (key: {keys[0]}).'


@mcp.tool(annotations=READ)
async def zotero_list_tags(q: str = "", limit: int = 200) -> str:
    """List tags in the library with how many items use each. q filters tag names (substring match)."""
    tags = await _get_all("tags")
    if isinstance(tags, str):
        return f"Zotero API error: {tags}"
    rows = [(t.get("tag", ""), t.get("meta", {}).get("numItems", 0)) for t in tags]
    if q:
        rows = [r for r in rows if q.lower() in r[0].lower()]
    if not rows:
        return "No tags found."
    rows.sort(key=lambda r: (-r[1], r[0].lower()))
    shown = rows[:max(1, limit)]
    lines = [f"{name} ({count})" for name, count in shown]
    if len(rows) > len(shown):
        lines.append(f"... and {len(rows) - len(shown)} more (narrow with q).")
    return "\n".join(lines)


def _unsafe_tag_query(tag: str) -> bool:
    """Zotero's tag parameter treats a leading '-' as NOT and ' || ' as OR."""
    return tag.startswith("-") or "||" in tag


@mcp.tool(annotations=WRITE)
async def zotero_rename_tag(oldName: str, newName: str) -> str:
    """Rename a tag on every item that has it (merges into newName if that tag already exists)."""
    old, new = oldName.strip(), newName.strip()
    if not old or not new or old == new:
        return "Give two different, non-empty tag names."
    if _unsafe_tag_query(old):
        return "Tags starting with '-' or containing '||' cannot be renamed here (they are search operators). Rename it in Zotero."
    items = await _get_all(f"items?tag={urllib.parse.quote(old, safe='')}")
    if isinstance(items, str):
        return f"Zotero API error: {items}"
    if not items:
        return f'No items have the tag "{old}".'
    done, errors = 0, []
    items = [e for e in items if any(t.get("tag") == old for t in e.get("data", {}).get("tags", []))]
    if not items:
        return f'No items have the tag "{old}".'
    for entry in items:
        data = entry.get("data", {})
        tags = [t for t in data.get("tags", []) if t.get("tag") != old]
        if all(t.get("tag") != new for t in tags):
            tags.append({"tag": new})
        error = await _patch_item(data["key"], data.get("version", 0), {"tags": tags})
        if error:
            errors.append(f"{data['key']}: {error}")
        else:
            done += 1
    msg = f'Renamed "{old}" → "{new}" on {done} item(s).'
    return msg + ("\nErrors:\n" + "\n".join(errors) if errors else "")


@mcp.tool(annotations=DESTRUCTIVE)
async def zotero_delete_tags(tags: list[str]) -> str:
    """Permanently delete tags from the whole library (removed from every item; the items themselves stay). Cannot be undone: confirm with the user first."""
    tags = [t.strip() for t in tags if t.strip()]
    if not tags:
        return "No tags given."
    if len(tags) > 50:
        return "Delete at most 50 tags at a time."
    unsafe = [t for t in tags if _unsafe_tag_query(t)]
    if unsafe:
        return f"Cannot delete tags starting with '-' or containing '||' here: {', '.join(unsafe)}. Delete them in Zotero."
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(f"{ZOTERO_API_BASE}items?limit=1", headers={"User-Agent": USER_AGENT}, timeout=30.0)
            library_version = response.headers.get("Last-Modified-Version", "0")
        except Exception as e:
            return f"Zotero API error: {e}"
    query = urllib.parse.quote(" || ".join(tags), safe="")
    try:
        response = await make_zotero_write("DELETE", f"tags?tag={query}", headers={"If-Unmodified-Since-Version": library_version})
    except ZoteroWriteError as e:
        return f"Failed to delete tags: {e}"
    if response.status_code == 412:
        return "The library changed in the meantime. Retry."
    if response.status_code not in (200, 204):
        return f"Failed to delete tags: {_write_error(response)}"
    return f"Deleted tag(s): {', '.join(tags)}."


async def _get_collection(collection_key: str) -> dict | str:
    if not _validate_item_key(collection_key):
        return "Invalid collectionKey format."
    data = await make_zotero_request(f"collections/{collection_key}")
    if isinstance(data, dict) and "error" in data:
        return f"Zotero API error: {data['error']}"
    return data.get("data", {})


async def _patch_collection(collection_key: str, version: int, changes: dict) -> str | None:
    try:
        response = await make_zotero_write(
            "PATCH", f"collections/{collection_key}", json_body=changes,
            headers={"If-Unmodified-Since-Version": str(version)},
        )
    except ZoteroWriteError as e:
        return str(e)
    if response.status_code == 412:
        return "The collection was modified in the meantime. Retry."
    if response.status_code not in (200, 204):
        return _write_error(response)
    return None


@mcp.tool(annotations=WRITE)
async def zotero_update_collection(collectionKey: str, name: str = "", parentCollectionKey: str | None = None) -> str:
    """Rename a collection and/or move it. parentCollectionKey: key of the new parent, "" to move it to the top level, or omit to keep the parent."""
    col = await _get_collection(collectionKey)
    if isinstance(col, str):
        return col
    changes: dict[str, Any] = {}
    if name.strip():
        changes["name"] = name.strip()
    if parentCollectionKey is not None:
        if parentCollectionKey and not _validate_item_key(parentCollectionKey):
            return "Invalid parentCollectionKey format."
        if parentCollectionKey == collectionKey:
            return "A collection cannot be its own parent."
        changes["parentCollection"] = parentCollectionKey or False
    if not changes:
        return "Nothing to change: give name and/or parentCollectionKey."
    error = await _patch_collection(collectionKey, col.get("version", 0), changes)
    if error:
        return f"Failed to update collection: {error}"
    return f"Updated collection {collectionKey}: {', '.join(sorted(changes))}."


@mcp.tool(annotations=DESTRUCTIVE)
async def zotero_trash_collection(collectionKey: str, restore: bool = False) -> str:
    """Move a collection (with its subcollections) to the Zotero trash, or restore it with restore=true. Items in it stay in the library."""
    col = await _get_collection(collectionKey)
    if isinstance(col, str):
        return col
    error = await _patch_collection(collectionKey, col.get("version", 0), {"deleted": not restore})
    if error:
        return f"Failed to {'restore' if restore else 'trash'} collection: {error}"
    return f'{"Restored" if restore else "Moved to trash"}: collection "{col.get("name", "")}" ({collectionKey}).'


@mcp.tool(annotations=READ)
async def zotero_get_annotations(itemKey: str) -> str:
    """Get the user's PDF annotations (highlights, underlines, comments, notes) for an item or for one of its PDF attachments, in page order."""
    if not _validate_item_key(itemKey):
        return "Invalid itemKey format. Expected 8 uppercase alphanumeric characters."
    item = await _get_item_data(itemKey)
    if isinstance(item, str):
        return item
    if item.get("itemType") == "attachment":
        attachments = [item]
    else:
        children = await make_zotero_request(f"items/{itemKey}/children")
        if isinstance(children, dict) and "error" in children:
            return f"Zotero API error: {children['error']}"
        attachments = [c["data"] for c in children if c["data"].get("itemType") == "attachment"]
    lines = []
    for att in attachments:
        annots = await _get_all(f"items/{att['key']}/children?itemType=annotation")
        if isinstance(annots, str):
            return f"Zotero API error: {annots}"
        annots = [a["data"] for a in annots if a["data"].get("itemType") == "annotation"]
        if not annots:
            continue
        annots.sort(key=lambda a: a.get("annotationSortIndex", ""))
        lines.append(f"## {att.get('title') or att.get('filename') or att['key']} ({len(annots)} annotations)")
        for a in annots:
            head = f"[p.{a.get('annotationPageLabel', '?')}] {a.get('annotationType', '')}"
            if a.get("annotationColor"):
                head += f" {a['annotationColor']}"
            lines.append(head)
            if a.get("annotationText"):
                lines.append(f"  > {a['annotationText']}")
            if a.get("annotationComment"):
                lines.append(f"  Comment: {a['annotationComment']}")
            tags = [t.get("tag", "") for t in a.get("tags", [])]
            if tags:
                lines.append(f"  Tags: {', '.join(tags)}")
    return "\n".join(lines) if lines else "No annotations found."


EXPORT_FORMATS = {"bibtex", "biblatex", "ris", "csljson", "refer", "tei", "wikipedia", "mods", "rdf_zotero", "rdf_dc", "coins"}


@mcp.tool(annotations=READ)
async def zotero_export_items(itemKeys: list[str], format: str = "bibtex") -> str:
    """Export items in a citation-manager format: bibtex (default), biblatex, ris, csljson, refer, tei, wikipedia, mods, rdf_zotero, rdf_dc, coins."""
    keys = _parse_keys(itemKeys)
    if not keys or not all(_validate_item_key(k) for k in keys):
        return "Give one or more valid item keys."
    if format not in EXPORT_FORMATS:
        return f"Invalid format. Use one of: {', '.join(sorted(EXPORT_FORMATS))}."
    chunks = []
    for i in range(0, len(keys), 50):
        text = await make_zotero_text_request(f"items?itemKey={','.join(keys[i:i + 50])}&format={format}")
        if isinstance(text, dict):
            return f"Zotero API error: {text['error']}"
        chunks.append(text.strip())
    if format == "csljson":
        merged = []
        for chunk in chunks:
            try:
                parsed = json.loads(chunk)
            except ValueError:
                return "\n\n".join(chunks)
            merged.extend(parsed.get("items", []) if isinstance(parsed, dict) else parsed)
        return json.dumps(merged, ensure_ascii=False, indent=2)
    return "\n\n".join(chunks)


@mcp.tool(annotations=READ)
async def zotero_cite_items(itemKeys: list[str], style: str = "apa", locale: str = "en-US") -> str:
    """Format a bibliography and in-text citations with a CSL style installed in Zotero (e.g. "apa", "vancouver", "nature", "american-medical-association", "chicago-author-date"). locale e.g. "en-US", "ja-JP"."""
    keys = _parse_keys(itemKeys)
    if not keys or not all(_validate_item_key(k) for k in keys):
        return "Give one or more valid item keys."
    if not re.fullmatch(r'[\w.\-]+', style) or not re.fullmatch(r'[A-Za-z]{2,3}(-[A-Za-z0-9]+)*', locale):
        return "Invalid style or locale."
    data = []
    for i in range(0, len(keys), 50):
        page = await make_zotero_request(
            f"items?itemKey={','.join(keys[i:i + 50])}&itemType=-attachment&include=bib,citation&style={style}&locale={locale}"
        )
        if isinstance(page, dict) and "error" in page:
            return f"Zotero API error: {page['error']} (is the style \"{style}\" installed in Zotero?)"
        data.extend(page)

    def text(h: str) -> str:
        return " ".join(html.unescape(re.sub(r'<[^>]+>', ' ', h)).split())

    lines = []
    for entry in data:
        if entry.get("key") not in keys:
            continue  # the local API also returns child attachments of the requested items
        lines.append(f"[{entry.get('key')}] {text(entry.get('citation', ''))}")
        lines.append(f"    {text(entry.get('bib', ''))}")
    return "\n".join(lines)


def main():
    mcp.run(transport='stdio')
