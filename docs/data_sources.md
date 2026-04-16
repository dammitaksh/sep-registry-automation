# SEP Data Sources Catalog

## Overview

This document catalogs all data sources identified for the SEP (Standard Essential Patent) Data Lifecycle Pipeline. Each source is described with its access method, data format, key fields, and update frequency.

---

## 1. ETSI IPR Online Database

**URL:** https://ipr.etsi.org/

**Description:** The primary source of SEP declarations. ETSI maintains a public database of patents that companies have declared as essential (or potentially essential) to ETSI and 3GPP standards. The database is based on **self-declarations** — ETSI does not verify whether the declared patents are truly essential.

### Access Methods

| Method | Format | Update Frequency | Auth Required |
|---|---|---|---|
| CSV Export — `ISLD-export.csv` | CSV | Daily | No |
| CSV Export — `GD-export.csv` | CSV | Daily | No |
| Special Report SR 000 314 | PDF/structured | Bi-annually | No |
| SQL Generic Query Access | CSV export | On-demand | Yes (login) |
| Monthly extraction file | CSV | Monthly (email helpdesk@etsi.org) | Yes |

### Key Data Fields (ISLD Export)

| Field | Description | Example |
|---|---|---|
| `IPRD_ID` | Unique declaration ID | `12345` |
| `IPRD_REFERENCE` | Declaration reference number | `D00001` |
| `COMP_LEGAL_NAME` | Declarant company legal name | `Qualcomm Incorporated` |
| `IPR_COMP_ID` | Company ID assigned by declarant | `QUAL001` |
| `IPRD_SIGNATURE_DATE` | Date declaration was submitted | `2023-05-15` |
| `Reflected Date` | Date made public in ETSI database | `2023-05-20T10:00:00` |
| `LICD_REC_CONDI_FLAG` | FRAND licensing commitment | `Y` / `N` |
| `ETPR_ACRONYM` | Standard project acronym | `3GPP` |
| `Standard` | Specific work item / spec number | `TS 38.211` |
| `Patent Number` | Normalized or un-normalized | `EP1234567` |

### Important Notes
- **Normalized patents** (black text) — matched against EPO Espacenet, includes direct link
- **Un-normalized patents** (purple text) — manually entered, not validated
- Patent families: declarants provide one family member, system can expand to full family
- This is NOT a metric for standard leadership — it's for information purposes only

---

## 2. EPO Open Patent Services (OPS) API

**URL:** https://developers.epo.org/

**Description:** Free REST API from the European Patent Office providing access to patent bibliographic data, full-text search, patent family information, and legal status. ETSI's IPR database maintains a dynamic link to EPO Espacenet for normalized patents.

### Access Details

| Property | Value |
|---|---|
| API Type | REST (XML/JSON responses) |
| Authentication | OAuth2 (free developer account) |
| Rate Limit | ~4 GB/week for registered users |
| Coverage | Worldwide patent data (100+ countries) |

### Key Endpoints

| Endpoint | Purpose |
|---|---|
| `/rest-services/published-data/search` | Full-text search across patent publications |
| `/rest-services/published-data/publication` | Retrieve bibliographic data for a specific patent |
| `/rest-services/family/publication` | Get patent family members |
| `/rest-services/legal` | Legal status (grant, lapse, opposition) |
| `/rest-services/number-service` | Normalize patent numbers to standard format |

### Use Case in Pipeline
- **Enrichment stage:** Look up full bibliographic data for normalized patents
- **Family expansion:** Given one patent number, find all family members
- **Status check:** Verify patent is still active (not lapsed/expired)

---

## 3. USPTO PatentsView API

**URL:** https://patentsview.org/apis

**Description:** Free REST API providing access to US patent data. No API key required. Useful for enriching SEP records that reference US patent numbers.

### Access Details

| Property | Value |
|---|---|
| API Type | REST (JSON responses) |
| Authentication | None required |
| Rate Limit | Reasonable use (no hard limit published) |
| Coverage | US patents and applications |

### Key Endpoints

| Endpoint | Purpose |
|---|---|
| `/patents/query` | Search patents by various criteria |
| `/inventors/query` | Look up inventor information |
| `/assignees/query` | Look up assignee (company) information |
| `/cpc_subsections/query` | CPC classification lookup |

### Use Case in Pipeline
- **Cross-reference:** Validate US patent numbers from ETSI declarations
- **Enrichment:** Add US-specific metadata (CPC codes, inventor info, filing dates)

---

## 4. 3GPP Specifications Portal

**URL:** https://www.3gpp.org/specifications

**Description:** The 3rd Generation Partnership Project publishes all technical specifications (TS) and technical reports (TR) for mobile communication standards. Understanding 3GPP's numbering system is critical for classifying SEP declarations.

### Specification Numbering System

| Series | Domain | Technology |
|---|---|---|
| 21.xxx | Requirements | General |
| 22.xxx | Service aspects | Stage 1 |
| 23.xxx | Architecture | Stage 2 (all generations) |
| 25.xxx | Radio aspects | UMTS/3G |
| 26.xxx | Codecs | All generations |
| 29.xxx | Signalling protocols | Core network |
| 33.xxx | Security | All generations |
| 36.xxx | Radio aspects | LTE/4G |
| 37.xxx | Radio measurement | Multi-RAT |
| 38.xxx | Radio aspects | 5G NR |

### Version Format: `V[x.y.z]`
- **x** = Release number (e.g., 17 = Release 17)
- **y** = Technical changes (incremented per TSG approval)
- **z** = Editorial changes only

### Document Types
- **TS (Technical Specification)** — Normative requirements, must be followed for compliance
- **TR (Technical Report)** — Background info, feasibility studies, non-normative

### Release Timeline (relevant releases)
| Release | Freeze Date | Technology Focus |
|---|---|---|
| Release 15 | 2019 | 5G Phase 1 |
| Release 16 | 2020 | 5G Phase 2 (V2X, URLLC) |
| Release 17 | 2022 | NR-Light, NTN, multicast |
| Release 18 | 2024 | 5G-Advanced Phase 1 |
| Release 19 | 2025 | 5G-Advanced Phase 2 |

### Access Methods
- **FTP server:** ftp://ftp.3gpp.org/Specs/
- **Specification finder:** https://www.3gpp.org/specifications/specification-finder
- **Change Request database:** For tracking spec evolution

### Use Case in Pipeline
- **Classification:** Map `Standard` field from ETSI data to 3GPP series → technology generation
- **Release tagging:** Extract release version from spec version number
- **Overdeclaration detection:** Flag patents declared against specs from multiple releases/technologies

---

## 5. 3GPP Work Items Database

**URL:** https://www.3gpp.org/specifications/work-items

**Description:** Tracks active and completed work items, linking features to specifications and releases. Can be used to understand the context of a specification.

### Use Case in Pipeline
- **Feature mapping:** Connect a spec number to its parent work item/feature
- **Release validation:** Confirm which release a feature was introduced in

---

## Data Source Integration Matrix

```
                    ┌─────────────────────────────────────────┐
                    │           Pipeline Stages               │
                    ├──────────┬────────────┬─────────────────┤
Data Source         │ Ingest   │ Validate   │ Enrich          │
────────────────────┼──────────┼────────────┼─────────────────┤
ETSI IPR (CSV)      │ ✅ Primary│ ✅ Schema  │                 │
EPO OPS API         │          │            │ ✅ Bibliographic │
USPTO PatentsView   │          │            │ ✅ US patents    │
3GPP Specs Portal   │          │ ✅ Spec ref │ ✅ Classification│
3GPP Work Items     │          │            │ ✅ Feature map   │
└───────────────────┴──────────┴────────────┴─────────────────┘
```

---

## Next Steps

1. **Week 5:** Build Python ingestion client for ETSI CSV exports
2. **Week 7:** Integrate EPO OPS API for enrichment
3. **Week 7:** Implement 3GPP classification logic using spec numbering rules
