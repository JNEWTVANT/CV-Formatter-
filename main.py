"""Vantage CV formatting service.

POST /format with multipart form fields:
    file: the candidate's CV (.pdf or .docx)
    target_role: the role they're being put forward for (drives the Profile statement)
    availability: candidate's availability text (e.g. "27th April")

Returns: a Vantage-formatted .docx as the response body.

Auth: requires header  X-API-Key  matching env var SERVICE_API_KEY.
"""
import io
import os
import json
import logging
from pathlib import Path

import anthropic
import fitz  # PyMuPDF
from docx import Document as DocxRead
from docxtpl import DocxTemplate
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("vantage-cv")

TEMPLATE_PATH = Path(__file__).parent / "templates" / "vantage_template.docx"
SERVICE_API_KEY = os.environ.get("SERVICE_API_KEY")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
MODEL = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-5")

if not SERVICE_API_KEY:
    log.warning("SERVICE_API_KEY not set — service will reject all requests.")
if not ANTHROPIC_API_KEY:
    log.warning("ANTHROPIC_API_KEY not set — Claude calls will fail.")

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY) if ANTHROPIC_API_KEY else None
app = FastAPI(title="Vantage CV Formatter")


# ---------------------------------------------------------------- text extraction
def extract_text_from_pdf(data: bytes) -> str:
    doc = fitz.open(stream=data, filetype="pdf")
    try:
        return "\n".join(page.get_text() for page in doc)
    finally:
        doc.close()


def extract_text_from_docx(data: bytes) -> str:
    doc = DocxRead(io.BytesIO(data))
    parts = []
    for p in doc.paragraphs:
        if p.text.strip():
            parts.append(p.text)
    # Tables too — many CVs put contact info / skills in tables
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(" | ".join(cells))
    return "\n".join(parts)


def extract_text(filename: str, data: bytes) -> str:
    name = filename.lower()
    if name.endswith(".pdf"):
        return extract_text_from_pdf(data)
    if name.endswith(".docx"):
        return extract_text_from_docx(data)
    raise HTTPException(400, f"Unsupported file type: {filename}. Use .pdf or .docx")


# ---------------------------------------------------------------- LLM extraction
SYSTEM_PROMPT = """You are a CV-parsing assistant for Vantage Resources, a Dublin recruitment agency.
Given the raw text of a candidate's CV and the role they are being put forward for, you produce a JSON object describing the CV in a fixed structure. You also write a tailored Profile statement.

Rules:
- Output VALID JSON only. No prose, no markdown fences, no commentary.
- Do not invent information. If a field is missing from the source CV, use a reasonable empty value ("" or []).
- Preserve the candidate's actual employment history accurately. Do not embellish.
- The "profile" field is a 4–6 line paragraph (no bullets) that highlights the candidate's strengths against the target role. Write in third person, professional tone, no hyperbole.
- Each job's "responsibilities" and "achievements" must each be a list of short, punchy bullets (one sentence each). Strip any trailing punctuation cruft. If the source doesn't separate them, infer the split sensibly: "what they did day-to-day" vs "concrete outcomes/wins/metrics".
- "technologies" is a single comma-separated string of tools/languages/frameworks for that role.
- "dates" should match the source format exactly, e.g. "04/2024 – Present" or "Jan 2021 – Oct 2021".
- "education" is a list of one-line strings, e.g. "BSc Computer Science — Trinity College Dublin — 2018".

Schema:
{
  "name": "Full Name",
  "profile": "tailored 4-6 line paragraph",
  "jobs": [
    {
      "company": "Company Name",
      "title": "Role Title",
      "dates": "MM/YYYY – MM/YYYY",
      "responsibilities": ["bullet", "bullet"],
      "technologies": "Tech, Tech, Tech",
      "achievements": ["bullet", "bullet"]
    }
  ],
  "education": ["one-line entry", "one-line entry"]
}"""


def call_claude(cv_text: str, target_role: str) -> dict:
    if not client:
        raise HTTPException(500, "ANTHROPIC_API_KEY not configured")

    user_msg = (
        f"Target role this candidate is being put forward for: {target_role}\n\n"
        f"--- BEGIN CV TEXT ---\n{cv_text}\n--- END CV TEXT ---\n\n"
        "Return the JSON object now."
    )

    resp = client.messages.create(
        model=MODEL,
        max_tokens=4000,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_msg}],
    )

    # Get first text block
    text = ""
    for block in resp.content:
        if getattr(block, "type", None) == "text":
            text = block.text
            break

    # Strip code fences if model added them despite instructions
    text = text.strip()
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.lstrip().startswith("json"):
            text = text.split("\n", 1)[1]
        text = text.rsplit("```", 1)[0]

    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        log.error("Claude returned non-JSON: %s", text[:500])
        raise HTTPException(500, f"Claude returned non-JSON: {e}")


# ---------------------------------------------------------------- rendering
def render_cv(data: dict, availability: str) -> bytes:
    if not TEMPLATE_PATH.exists():
        raise HTTPException(500, f"Template missing: {TEMPLATE_PATH}")

    tpl = DocxTemplate(str(TEMPLATE_PATH))
    context = {
        "name": data.get("name", ""),
        "position": data.get("_target_role", ""),
        "availability": availability or "",
        "profile": data.get("profile", ""),
        "jobs": data.get("jobs", []),
        "education": data.get("education", []),
    }
    tpl.render(context)
    out = io.BytesIO()
    tpl.save(out)
    return out.getvalue()


# ---------------------------------------------------------------- HTTP
@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/format")
async def format_cv(
    file: UploadFile = File(...),
    target_role: str = Form(...),
    availability: str = Form(""),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
):
    if not SERVICE_API_KEY or x_api_key != SERVICE_API_KEY:
        raise HTTPException(401, "Invalid or missing X-API-Key")

    raw = await file.read()
    if not raw:
        raise HTTPException(400, "Empty file")
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(400, "File too large (>15 MB)")

    log.info("Processing %s (%d bytes), target=%s", file.filename, len(raw), target_role)

    cv_text = extract_text(file.filename or "cv", raw)
    if len(cv_text) < 100:
        raise HTTPException(400, "Could not extract enough text from the CV")

    parsed = call_claude(cv_text, target_role)
    parsed["_target_role"] = target_role
    docx_bytes = render_cv(parsed, availability)

    candidate_name = (parsed.get("name") or "Candidate").replace(" ", "_")
    out_filename = f"{candidate_name}_Vantage_CV.docx"

    return StreamingResponse(
        io.BytesIO(docx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{out_filename}"'},
    )
