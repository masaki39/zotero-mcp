# Zotero MCP Server

[![PyPI Downloads](https://static.pepy.tech/personalized-badge/masaki39-zotero-mcp?period=total&units=INTERNATIONAL_SYSTEM&left_color=GREY&right_color=GREEN&left_text=downloads)](https://pepy.tech/projects/masaki39-zotero-mcp)
![PyPI - Downloads](https://img.shields.io/pypi/dm/masaki39-zotero-mcp)

An MCP (Model Context Protocol) server that integrates with Zotero's local API to search, retrieve, read PDFs, and add items by DOI or PubMed ID (optionally with open-access PDFs) to your Zotero library.

## Prerequisites

- Zotero application with local API enabled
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
| `zotero_search_items` | `q` (optional) | Search items in your Zotero library by author name or title. Returns up to 30 matching items (excluding attachments). |
| `zotero_get_item` | `itemKey` (required) | Retrieve detailed information about a specific item including title, authors, publication info, PMID/PMCID, citation key, Extra, abstract, tags, and child items (attachments and notes). |
| `zotero_read_pdf` | `itemKey` (required), `page_number` (optional), `attachment_index` (optional, default=1) | Extract text from a PDF attachment. Specify a page number to read a single page, or omit to read all pages. Use `attachment_index` to select among multiple PDFs. |
| `confirm_doi` | `doi` (required) | Fetch metadata for a DOI from CrossRef. Use this to validate a DOI before adding it to Zotero. |
| `add_item_by_doi` | `doi` (required), `attach_pdf` (optional, default=false) | Add an item to Zotero by DOI. Validates via CrossRef and checks for duplicates before adding. With `attach_pdf`, also attaches an open-access PDF (see below). |
| `add_item_by_pmid` | `pmid` (required; one or more PMIDs separated by commas/spaces), `attach_pdf` (optional, default=false) | Add items to Zotero by PubMed ID. If the article has a DOI, CrossRef metadata is used (same as `add_item_by_doi`, with `PMID:` added to Extra); otherwise the item is built from PubMed metadata. Duplicates (same DOI, same PMID, or identical title) are skipped, and the message says which one matched. |
| `find_oa_pdf` | `doi` and/or `pmcid` | Find open-access PDF URLs (PMC Open Access subset, plus Unpaywall if `UNPAYWALL_EMAIL` is set). Read-only. |

### Open-access PDF attachment

When `attach_pdf` is true, the PDF is attached in the same connector save session as the new item, trying in order:

1. PMC Open Access subset (via the PMCID from PubMed or the NCBI ID converter; downloaded from the [PMC Cloud Service](https://pmc.ncbi.nlm.nih.gov/tools/pmcaws/) bucket)
2. Unpaywall — only if the `UNPAYWALL_EMAIL` environment variable is set (Unpaywall requires a real email address)
3. Zotero's own OA resolver (the same mechanism as "Find Available PDF")

PDFs **cannot be attached to items that already exist** in Zotero: the local API is read-only, and the connector only accepts attachments for items created in the same save session. For existing items, use Zotero's "Find Available PDF" (right-click the item), or use `find_oa_pdf` to get a URL and add the file manually.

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

## License

MIT License - see [LICENSE](LICENSE) file for details.

## Contributing

Issues and pull requests are welcome at https://github.com/masaki39/zotero-mcp
