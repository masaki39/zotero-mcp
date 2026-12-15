# Zotero MCP Server

[![PyPI Downloads](https://static.pepy.tech/personalized-badge/masaki39-zotero-mcp?period=total&units=INTERNATIONAL_SYSTEM&left_color=GREY&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/masaki39-zotero-mcp)
![PyPI - Downloads](https://img.shields.io/pypi/dm/masaki39-zotero-mcp)

An MCP (Model Context Protocol) server that integrates with Zotero's local API to search, retrieve, read PDFs, add items by DOI or PubMed ID (optionally with open-access PDFs), and edit existing items (fields, tags, notes, collections, PDF attachments) — all locally, without the zotero.org web API.

## Prerequisites

- Zotero application with local API enabled (Zotero 10 or later for the editing tools; reading and adding work on Zotero 7+)
- uv (recommended) or Python 3.12+

## Enable Zotero Local API

In Zotero's settings (Preferences → Advanced → General), enable:

☑️ **Allow other applications on this computer to communicate with Zotero**

## Configuration

Add the following to your MCP client configuration file (e.g., `mcp.json` for Claude Desktop or Cursor):

```json
{
  "mcpServers": {
    "zotero": {
      "command": "uvx",
      "args": ["masaki39-zotero-mcp@latest"]
    }
  }
}
```

## Available Tools

| Tool | Parameters | Description |
|------|------------|-------------|
| `zotero_search_items` | `q`, `tag`, `collectionKey`, `itemType`, `qmode`, `sort`, `direction`, `limit` (all optional) | Search items by title/author/year (`qmode="everything"` also searches all fields, notes and PDF full text), filter by tag, collection or item type, and sort (e.g. `sort="dateAdded"` for recent items). Attachments are excluded. |
| `zotero_get_item` | `itemKey` (required) | Retrieve detailed information about a specific item including title, authors, publication info, PMID/PMCID, citation key, Extra, abstract, tags, and child items (attachments and notes). |
| `zotero_read_pdf` | `itemKey` (required), `page_number` (optional), `attachment_index` (optional, default=1) | Extract text from a PDF attachment. Specify a page number to read a single page, or omit to read all pages. Use `attachment_index` to select among multiple PDFs. |
| `confirm_doi` | `doi` (required) | Fetch metadata for a DOI from CrossRef. Use this to validate a DOI before adding it to Zotero. |
| `add_item_by_doi` | `doi` (required), `attach_pdf` (optional, default=false) | Add an item to Zotero by DOI. Validates via CrossRef and checks for duplicates before adding. With `attach_pdf`, also attaches an open-access PDF (see below). |
| `add_item_by_pmid` | `pmid` (required; one or more PMIDs separated by commas/spaces), `attach_pdf` (optional, default=false) | Add items to Zotero by PubMed ID. If the article has a DOI, CrossRef metadata is used (same as `add_item_by_doi`, with `PMID:` added to Extra); otherwise the item is built from PubMed metadata. Duplicates (same DOI, same PMID, or identical title) are skipped, and the message says which one matched. |
| `find_oa_pdf` | `doi` and/or `pmcid` | Find open-access / free PDF URLs (PMC Open Access subset, Unpaywall if `UNPAYWALL_EMAIL` is set, Europe PMC). Read-only; URLs are not downloaded. |
| `zotero_list_collections` | — | List collections with their keys and item counts. |
| `zotero_list_tags` | `q` (optional), `limit` | List tags with item counts. |
| `zotero_get_annotations` | `itemKey` | Get PDF highlights and comments (for an item or a PDF attachment), in page order. |
| `zotero_export_items` | `itemKeys`, `format` (default `bibtex`) | Export as BibTeX, BibLaTeX, RIS, CSL JSON, etc. |
| `zotero_cite_items` | `itemKeys`, `style` (default `apa`), `locale` | Formatted bibliography and in-text citation, using a CSL style installed in Zotero. |

### Editing tools (Zotero 10+)

| Tool | Parameters | Description |
|------|------------|-------------|
| `zotero_update_item` | `itemKey`, `fields` (object) | Change fields of an item or note, e.g. `{"title": "...", "extra": "...", "creators": [...]}`. Only the given fields change. |
| `zotero_create_item` | `fields` (object, needs `itemType`), `collectionKeys`, `tags` (optional) | Create an item from your own metadata (books, web pages, … without DOI/PMID). Skips duplicates. |
| `zotero_add_tags` / `zotero_remove_tags` | `itemKeys` (list), `tags` (list) | Add or remove tags on one or more items. |
| `zotero_rename_tag` | `oldName`, `newName` | Rename a tag on every item that has it. |
| `zotero_delete_tags` | `tags` (list) | Delete tags from the whole library (cannot be undone). |
| `zotero_create_note` | `parentKey`, `content`, `tags` (optional) | Create a child note (plain text or HTML). |
| `zotero_create_collection` | `name`, `parentCollectionKey` (optional) | Create a collection or subcollection. |
| `zotero_add_to_collection` / `zotero_remove_from_collection` | `itemKeys` (list), `collectionKey` | Add items to / remove items from a collection. |
| `zotero_update_collection` | `collectionKey`, `name`, `parentCollectionKey` (optional) | Rename or move a collection. |
| `zotero_trash_collection` | `collectionKey`, `restore` (optional) | Move a collection to the trash, or restore it. Its items stay in the library. |
| `zotero_trash_item` | `itemKey`, `restore` (optional) | Move an item to the trash, or restore it. No permanent deletion. |
| `zotero_attach_pdf` | `itemKey`, `file_path` or `url` (optional) | Attach a PDF to an existing item: a local file, a URL, or (with neither) an open-access PDF found from the item's DOI/PMCID. For a PMC / Europe PMC article URL, the PMC Open Access bucket and Europe PMC copies are tried as well. |

Tools carry MCP annotations (`readOnlyHint` / `destructiveHint`), so clients can auto-approve read-only tools and ask before the trash and delete tools.

#### Write authorization

Zotero 10's local API requires approval for writes. On the first edit, Zotero shows a dialog asking to allow **Zotero MCP**: choose **Always Allow**. The key is stored in `~/.config/masaki39-zotero-mcp/local-api-key.json` (override the directory with `ZOTERO_MCP_CONFIG_DIR`, or pass a key via `ZOTERO_LOCAL_API_KEY`). With plain **Allow**, the key is valid for one write only, so you will be asked again. Revoke access with *Clear Write Authorizations* in Zotero Settings → Advanced.

### Open-access PDF attachment

When `attach_pdf` is true, the PDF is attached in the same connector save session as the new item, trying in order:

1. PMC Open Access subset (via the PMCID from PubMed or the NCBI ID converter; downloaded from the [PMC Cloud Service](https://pmc.ncbi.nlm.nih.gov/tools/pmcaws/) bucket)
2. Unpaywall — only if the `UNPAYWALL_EMAIL` environment variable is set (Unpaywall requires a real email address)
3. Europe PMC ([REST API](https://europepmc.org/RestfulWebService) `fullTextUrlList`), which also covers articles that are free to read in PMC but not in the Open Access subset
4. Zotero's own OA resolver (the same mechanism as "Find Available PDF")

Every download is checked to be a real PDF (`%PDF` header) before it is attached. Note that pmc.ncbi.nlm.nih.gov and europepmc.org may answer automated clients with a browser check (CAPTCHA/Cloudflare); this server does not try to get around it. When no PDF can be downloaded, the result lists the sources tried and the PMC / Europe PMC / DOI pages to open in a browser; download the PDF there and attach it with `zotero_attach_pdf` (`file_path`).

To attach a PDF to an item that already exists, use `zotero_attach_pdf` (Zotero 10+).

To enable Unpaywall:

```json
{
  "mcpServers": {
    "zotero": {
      "command": "uvx",
      "args": ["masaki39-zotero-mcp@latest"],
      "env": { "UNPAYWALL_EMAIL": "you@example.com" }
    }
  }
}
```

## Example Usage

Once configured, you can use these tools through your MCP client:

- "Search my Zotero library for papers about spinal deformity"
- "Get details for item ABCD1234"
- "Read page 3 of the PDF attached to item ABCD1234"
- "Look up DOI 10.1038/s41586-021-03819-2 and add it to my Zotero library"
- "Add PMID 41476302 to Zotero with its open-access PDF"
- "Tag item ABCD1234 with 'review' and add it to my Spine collection"
- "Attach the open-access PDF to item ABCD1234"

## License

MIT License - see [LICENSE](LICENSE) file for details.

## Contributing

Issues and pull requests are welcome at https://github.com/masaki39/zotero-mcp
