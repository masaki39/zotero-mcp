from typing import Any
import httpx
import re
from mcp.server.mcpserver import MCPServer
import pypdf
import urllib.parse
import os
import json
import time
import uuid

__version__ = "0.3.0"

mcp = MCPServer("zotero", version=__version__)

ZOTERO_API_BASE = "http://localhost:23119/api/users/0/"
ZOTERO_CONNECTOR_BASE = "http://localhost:23119/connector/"
CROSSREF_API_BASE = "https://api.crossref.org/works/"
PUBMED_ESUMMARY_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
NCBI_IDCONV_URL = "https://pmc.ncbi.nlm.nih.gov/tools/idconv/api/v1/articles/"
PMC_OA_BUCKET_URL = "https://pmc-oa-opendata.s3.amazonaws.com/"
UNPAYWALL_API_BASE = "https://api.unpaywall.org/v2/"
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


@mcp.tool()
async def zotero_search_items(q: str = "") -> str:
    """Search items in the Zotero library by author and title (excluding attachments, up to 30 results)."""
    params = ["itemType=-attachment", "limit=30"]
    if q:
        params.append(f"q={urllib.parse.quote(q, safe='')}")
    data = await make_zotero_request(f"items?{'&'.join(params)}")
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
            authors = ", ".join(f"{c.get('firstName', '')} {c.get('lastName', '')}".strip() for c in creators)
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
        result_lines.append("")
    return "\n".join(result_lines)


@mcp.tool()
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
        author_names = [f"{c.get('firstName', '')} {c.get('lastName', '')}".strip() for c in creators]
        result_lines.append(f"Authors: {', '.join(author_names)}")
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
                    note_text = re.sub(r'<[^>]+>', '', c.get("note", "")).strip()
                    result_lines.append(f"- [note] {note_text[:80]} (key: {c.get('key', '?')})")
                else:
                    result_lines.append(f"- [{c.get('itemType', '?')}] (key: {c.get('key', '?')})")
    return "\n".join(result_lines)


@mcp.tool()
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


@mcp.tool()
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
# Open-access PDF lookup (PMC Open Access subset on AWS, Unpaywall)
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

    pmc.ncbi.nlm.nih.gov and europepmc.org block non-browser PDF downloads, but the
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


async def _unpaywall_pdf_urls(doi: str) -> list[str]:
    """Return OA PDF URLs from Unpaywall. Requires the UNPAYWALL_EMAIL environment variable."""
    email = os.environ.get("UNPAYWALL_EMAIL", "").strip()
    if not email or not doi:
        return []
    async with httpx.AsyncClient() as client:
        try:
            response = await client.get(
                f"{UNPAYWALL_API_BASE}{urllib.parse.quote(doi, safe='/')}",
                params={"email": email},
                headers={"User-Agent": USER_AGENT},
                timeout=30.0,
            )
            response.raise_for_status()
            data = response.json()
        except Exception:
            return []
    locations = [data.get("best_oa_location") or {}] + (data.get("oa_locations") or [])
    urls: list[str] = []
    for loc in locations:
        url = (loc or {}).get("url_for_pdf")
        if url and url not in urls:
            urls.append(url)
    return urls


async def _find_oa_pdf_urls(doi: str = "", pmcid: str = "") -> list[tuple[str, str]]:
    """Return candidate (source, url) pairs for an open-access PDF."""
    candidates: list[tuple[str, str]] = []
    if not pmcid and doi:
        pmcid = await _doi_to_pmcid(doi)
    if pmcid:
        url = await _pmc_pdf_url(pmcid)
        if url:
            candidates.append((f"PMC ({pmcid})", url))
    for url in await _unpaywall_pdf_urls(doi):
        candidates.append(("Unpaywall", url))
    return candidates


async def _download_pdf(url: str) -> bytes | None:
    """Download a URL and return its bytes only if it is actually a PDF."""
    async with httpx.AsyncClient(follow_redirects=True) as client:
        try:
            response = await client.get(url, headers={"User-Agent": USER_AGENT}, timeout=60.0)
            response.raise_for_status()
        except Exception:
            return None
    content = response.content
    if not content.startswith(b"%PDF") or len(content) > MAX_PDF_BYTES:
        return None
    return content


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
    for source, url in await _find_oa_pdf_urls(doi, pmcid):
        content = await _download_pdf(url)
        if content is None:
            continue
        result = await make_connector_save_attachment(session_id, item_id, url, content)
        if "error" not in result:
            return f"PDF attached from {source}."
    result = await make_connector_resolver_save(session_id, item_id)
    if "error" not in result:
        return "PDF attached via Zotero's OA resolver."
    return "No open-access PDF could be attached."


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


@mcp.tool()
async def add_item_by_doi(doi: str, attach_pdf: bool = False) -> str:
    """Add an item to the Zotero library by DOI. Fetches metadata from CrossRef, checks for duplicates by DOI, and creates the item only if it does not already exist. If attach_pdf is true, also attaches an open-access PDF (PMC, Unpaywall if UNPAYWALL_EMAIL is set, then Zotero's own OA resolver)."""
    doi = _sanitize_doi(doi)
    if not doi:
        return "Invalid DOI: empty string."
    library = await _load_library_items()
    if isinstance(library, str):
        return f"Zotero API error: {library}"
    return await _add_doi(doi, library, attach_pdf)


@mcp.tool()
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


@mcp.tool()
async def find_oa_pdf(doi: str = "", pmcid: str = "") -> str:
    """Find open-access PDF URLs for a DOI and/or PMCID (PMC Open Access subset, plus Unpaywall if UNPAYWALL_EMAIL is set). Read-only: does not modify Zotero. Useful for items that already exist in Zotero, since PDFs cannot be attached to existing items through the local API."""
    doi = _sanitize_doi(doi)
    if not doi and not pmcid:
        return "Provide a DOI or a PMCID."
    candidates = await _find_oa_pdf_urls(doi, pmcid.strip())
    if not candidates:
        hint = "" if os.environ.get("UNPAYWALL_EMAIL") else " (Unpaywall skipped: UNPAYWALL_EMAIL is not set)"
        return f"No open-access PDF found{hint}."
    return "\n".join(f"[{source}] {url}" for source, url in candidates)


def main():
    mcp.run(transport='stdio')
