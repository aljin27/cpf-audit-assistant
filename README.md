# CPF Audit Assistant

> **Certificate compliance auditing tool** — PyQt5 desktop app that automates textile certification checks for OEKO-TEX STANDARD 100, GOTS, GRS, RCS, OCS, and RWS certificates. Extracts data from PDF certificates, verifies against external certification databases, runs AI-assisted scope matching, and **auto-populates results into a connected downstream workflow management system** (name withheld per internal privacy guidelines).

---

## What it does

| Step | Detail |
|------|--------|
| **1 — Case load** | Connects to the workflow management system via Playwright (browser automation). Reads the open audit case — ASIN, certificate type, supplier claims — without manual entry. |
| **2 — PDF extraction** | Uploads the certification PDF. Extracts: license number, expiry date, certifying body, certified entity name, scope text, product class, brand names. Every field carries the source text snippet for auditor verification. |
| **3 — Database verification** | Checks the certificate against the relevant external database: OEKO-TEX ot-connector API (mTLS + OAuth2), GOTS Global Trace Base API, or Textile Exchange certified company lookup. |
| **4 — Claim audit** | Parses product type (PT) claims and material composition from the case. Runs deterministic SOP checks: scope coverage, % thresholds, certification body match, banned materials (bamboo/viscose under OEKO-TEX S100), expiry date, product class. |
| **5 — AI review** | Routes borderline / umbrella certificate cases to an AI model (via configurable LLM API) for cert-appendix and PT comparison. Generates a structured reasoning summary. |
| **6 — Auto-fill** | Writes the complete audit result — verdict, fail reason, license number, expiry, per-claim outcomes, AI summary — directly into the workflow management system form. No copy-paste. |

---

## Supported certificate types

| Type | External DB | Auth |
|------|-------------|------|
| OEKO-TEX STANDARD 100 | `ot-connector.oeko-tex.com` | mTLS + OAuth2 |
| GOTS (Global Organic Textile Standard) | `global-trace-base.org` API | None (public) |
| GRS / RCS 100 / RCS Blended | Textile Exchange | Playwright |
| OCS (Organic Content Standard) | Textile Exchange | Playwright |
| RWS (Responsible Wool Standard) | Textile Exchange | Playwright |

---

## Architecture

```
cpf_audit_assistant.py  (single file, ~5 600 lines)
│
├── extractor.py        — PDF text extraction + field parsers (regex-based)
│   └── CertificateData  license number, expiry, entity, scope, product class
│
├── auditor.py          — SOP claim validation engine
│   ├── parse_claims_blob()   parse PT claim JSON from workflow case
│   ├── parse_scope()         segment certificate scope text
│   └── evaluate_claim()      match claim against scope (PT + material %)
│
├── oekotex_client.py   — OEKO-TEX ot-connector API (mTLS + OAuth2 + curl fallback)
│
├── te_lookup.py        — Textile Exchange Playwright scraper
│   └── TEVerificationResult   org, address, facilities, PR0035 flag
│
├── gots_client.py      — GOTS Global Trace Base REST API
│   └── GOTSVerificationResult  licence number, org, scope, standard
│
├── nova_client.py      — LLM AI reasoning client
│   ├── Text mode        structured extraction prompt
│   └── Umbrella path    cert-appendix / PT comparison via AI
│
├── workflow_browser.py — Playwright controller for the workflow management system
│   ├── read_case()      intercept XHR → extract ASIN, cert type, claims
│   ├── WorkflowFiller   write-back: fill every form field from audit result dict
│   └── fill_workflow()  orchestrates the complete fill sequence
│
└── MainWindow (PyQt5)  — GUI: Connect, Load PDF, Audit, Fill
```

---

## Requirements

```
Python >= 3.10
```

### Install dependencies

```bash
pip install PyQt5 requests PyMuPDF pyyaml playwright
playwright install chromium
```

For OEKO-TEX PFX/PEM certificate auth (non-Windows):
```bash
pip install requests-pkcs12
```

> **Note:** On Windows, the OEKO-TEX mTLS client certificate is read automatically from the Windows certificate store (issuer `OEKO-TEX Connector CA`). Set `windows_cert_thumbprint: auto` in `config.yaml`.

---

## Configuration

### `config.yaml` (required, never commit)

```yaml
nova_api:
  url:   "https://your-ai-api.example.com/v1/chat/completions"
  model: "your-model-name"
  key:   ""   # enter in GUI Settings — not stored in this file

oekotex_api:
  base_url:                "https://ot-connector.oeko-tex.com"
  username:                "your-oekotex-username"
  password:                "your-oekotex-password"
  windows_cert_thumbprint: "auto"   # auto-discovers from Windows cert store
  # client_cert_pem: "/path/to/cert.pem"   # Linux/macOS alternative
  # client_key_pem:  "/path/to/key.pem"

workflow_app:
  task_url: "https://your-workflow-app.example.com/task#"
```

### Environment variables (optional override)

| Variable | Description |
|---|---|
| `AI_API_URL` | LLM chat-completions endpoint |
| `AI_MODEL` | Model name |
| `WORKFLOW_APP_URL` | Workflow management system task URL |
| `WORKFLOW_APP_HOSTS` | Comma-separated host patterns for session detection |

---

## Workflow management system integration

The tool connects to a downstream **workflow management system** via Playwright browser automation. The system name is withheld per internal privacy guidelines.

What the integration does:
- Attaches to an existing authenticated Chrome session (no credentials automated — SSO is completed manually by the user)
- Intercepts XHR API responses to read the active audit case without navigating away
- Writes audit results back into the case form fields using JS value injection

To adapt to a different workflow system: update the `WorkflowBrowser` class — specifically `read_case()` (XHR intercept logic), `_harvest_fields()` (DOM field extraction), and `WorkflowFiller._fill_field()` (form write-back).

---

## Running

```bash
python cpf_audit_assistant.py
```

1. Click **Connect** — Chrome opens on the workflow task list; complete SSO login manually.
2. Open an audit case in the browser.
3. Upload the certification PDF → **Extract**.
4. Review extracted fields (evidence snippets shown inline).
5. Click **Audit** — runs all SOP checks + AI review.
6. Click **Fill** — auto-populates the workflow case form.

---

## Hallucination guard

All AI-extracted fields (dates, product codes, entity names) are re-verified in Python against the source PDF text before they drive any audit decision. Fields that cannot be found in the document are discarded and flagged — a false PASS on a certification mismatch is treated as the highest-cost error.

---

## File structure

```
cpf-audit-assistant/
├── cpf_audit_assistant.py    Main application (single file)
├── config.yaml               Runtime config — API credentials, URLs (gitignored)
├── gui_settings.yaml         UI state persistence (gitignored)
├── README.md
├── requirements.txt
├── .gitignore
└── .env.example
```

---

## License

MIT

---

*Author: [aljin27](https://github.com/aljin27)*
