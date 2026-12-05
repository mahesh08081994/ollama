"""Read resumes out of PDF/DOCX, and render them back out ATS-safe.

Reading returns both the text and a set of *structural signals* — did the PDF
have a real text layer, were there tables, did the text sit in two columns.
Those are exactly the things that break an applicant tracking system and
that structured content alone cannot reveal, so ats_rules consumes them.

Writing goes the other way: one column, standard headings, real text, no
tables or images. The HTML renderer is the canonical output; the PDF is that
HTML printed by headless Chromium, so what the user previews is what an ATS
parses.
"""

from __future__ import annotations

import html
import io
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from ..models import ResumeContent

log = logging.getLogger(__name__)

MAX_TEXT_CHARS = 120_000


@dataclass
class ParsedDocument:
    text: str = ""
    # Facts about the file itself, fed straight into the ATS checks.
    signals: dict[str, Any] = field(default_factory=dict)
    page_count: int = 0

    def clipped(self, limit: int = MAX_TEXT_CHARS) -> str:
        return self.text[:limit]


class UnsupportedDocument(ValueError):
    pass


def parse_document(data: bytes, filename: str, content_type: str = "") -> ParsedDocument:
    name = (filename or "").lower()
    if name.endswith(".pdf") or content_type == "application/pdf" or data[:5] == b"%PDF-":
        return _parse_pdf(data)
    if name.endswith((".docx", ".dotx")) or "wordprocessingml" in content_type:
        return _parse_docx(data)
    if name.endswith((".txt", ".md") ) or content_type.startswith("text/"):
        text = data.decode("utf-8", "replace")
        return ParsedDocument(
            text=text[:MAX_TEXT_CHARS],
            signals={
                "text_layer": True,
                "extracted_chars": len(text),
                "columns": 1,
                "sample_text": text[:2000],
                "format": "text",
            },
            page_count=1,
        )
    if name.endswith(".doc"):
        raise UnsupportedDocument(
            "Legacy .doc files cannot be read. Save as .docx or PDF and upload again."
        )
    raise UnsupportedDocument(
        f"Cannot read {filename!r}. Upload a PDF, DOCX, TXT or Markdown file."
    )


# --- PDF --------------------------------------------------------------------


def _parse_pdf(data: bytes) -> ParsedDocument:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover
        raise UnsupportedDocument("pypdf is not installed; cannot read PDFs.") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001 - malformed uploads are user error
        raise UnsupportedDocument(f"That PDF could not be opened: {exc}") from exc

    if getattr(reader, "is_encrypted", False):
        try:
            reader.decrypt("")
        except Exception as exc:  # noqa: BLE001
            raise UnsupportedDocument(
                "That PDF is password protected. Remove the password and re-upload."
            ) from exc

    pages_text: list[str] = []
    x_positions: list[float] = []
    has_images = False

    def visitor(text: str, cm, tm, font_dict, font_size) -> None:  # noqa: ANN001
        if text and text.strip():
            x_positions.append(float(tm[4]))

    for page in reader.pages:
        try:
            pages_text.append(page.extract_text(visitor_text=visitor) or "")
        except Exception:  # noqa: BLE001 - keep going on a bad page
            try:
                pages_text.append(page.extract_text() or "")
            except Exception:  # noqa: BLE001
                pages_text.append("")
        if not has_images:
            has_images = _pdf_page_has_image(page)

    text = _tidy("\n".join(pages_text))
    columns = _guess_columns(x_positions)

    return ParsedDocument(
        text=text[:MAX_TEXT_CHARS],
        signals={
            "format": "pdf",
            # No extractable text at all means the "PDF" is really a picture.
            "text_layer": bool(text.strip()),
            "extracted_chars": len(text),
            "columns": columns,
            "has_images": has_images,
            "has_tables": False,  # PDFs have no table objects to detect
            "sample_text": text[:2000],
            "pages": len(reader.pages),
        },
        page_count=len(reader.pages),
    )


def _pdf_page_has_image(page: Any) -> bool:
    try:
        resources = page.get("/Resources")
        if resources is None:
            return False
        xobjects = resources.get("/XObject")
        if xobjects is None:
            return False
        for ref in xobjects.values():
            obj = ref.get_object()
            if obj.get("/Subtype") == "/Image":
                return True
    except Exception:  # noqa: BLE001 - detection is best effort
        return False
    return False


def _guess_columns(x_positions: list[float]) -> int:
    """Two well-separated clusters of text start positions means two columns.

    Crude on purpose, and biased towards saying one column: a false "two
    columns" would tell the user to fix a problem they do not have.
    """
    if len(x_positions) < 40:
        return 1
    ordered = sorted(x_positions)
    low, high = ordered[0], ordered[-1]
    span = high - low
    if span < 150:
        return 1
    # Find the widest gap in the middle 80% of the distribution.
    trimmed = ordered[int(len(ordered) * 0.05) : int(len(ordered) * 0.95)]
    if len(trimmed) < 20:
        return 1
    best_gap = 0.0
    best_at = 0.0
    for first, second in zip(trimmed, trimmed[1:]):
        gap = second - first
        if gap > best_gap:
            best_gap, best_at = gap, first
    if best_gap < 120:
        return 1
    left = sum(1 for value in trimmed if value <= best_at)
    right = len(trimmed) - left
    minority = min(left, right) / len(trimmed)
    return 2 if minority >= 0.25 else 1


# --- DOCX -------------------------------------------------------------------


def _parse_docx(data: bytes) -> ParsedDocument:
    try:
        import docx  # python-docx
    except ImportError as exc:  # pragma: no cover
        raise UnsupportedDocument(
            "python-docx is not installed; cannot read DOCX files."
        ) from exc

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # noqa: BLE001
        raise UnsupportedDocument(f"That DOCX could not be opened: {exc}") from exc

    blocks: list[str] = [para.text for para in document.paragraphs]

    # Table cell text still belongs in the extracted text, even though its
    # presence is itself an ATS problem we report.
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells]
            line = " | ".join(part for part in cells if part)
            if line:
                blocks.append(line)

    header_footer = ""
    for section in document.sections:
        for part in (section.header, section.footer):
            try:
                text = "\n".join(p.text for p in part.paragraphs).strip()
            except Exception:  # noqa: BLE001
                text = ""
            if text:
                header_footer += text + "\n"

    body_xml = document.element.body.xml
    has_text_boxes = "txbxContent" in body_xml
    has_images = bool(document.inline_shapes) or "<w:drawing" in body_xml
    columns = 1
    if re.search(r'<w:cols[^>]*w:num="([2-9])"', body_xml):
        match = re.search(r'<w:cols[^>]*w:num="([2-9])"', body_xml)
        columns = int(match.group(1)) if match else 1

    text = _tidy("\n".join(blocks) + ("\n" + header_footer if header_footer else ""))
    return ParsedDocument(
        text=text[:MAX_TEXT_CHARS],
        signals={
            "format": "docx",
            "text_layer": True,
            "extracted_chars": len(text),
            "columns": columns,
            "has_tables": bool(document.tables),
            "has_images": has_images,
            "has_text_boxes": has_text_boxes,
            "header_footer_content": bool(header_footer.strip()),
            "sample_text": text[:2000],
        },
        page_count=0,
    )


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = "".join(ch for ch in text if ch == "\n" or ch >= " ")
    return text.strip()


# --- rendering --------------------------------------------------------------

_CSS = """
*{box-sizing:border-box}
html{-webkit-print-color-adjust:exact}
body{font-family:Georgia,"Times New Roman",serif;font-size:10.5pt;line-height:1.42;
 color:#111;margin:0;padding:0}
.page{max-width:7.1in;margin:0 auto}
h1{font-family:Helvetica,Arial,sans-serif;font-size:19pt;margin:0 0 2pt;letter-spacing:.2pt}
.contact{font-family:Helvetica,Arial,sans-serif;font-size:9pt;color:#333;margin:0 0 12pt}
.contact span+span::before{content:"  \\00b7  ";color:#999}
h2{font-family:Helvetica,Arial,sans-serif;font-size:10.5pt;text-transform:uppercase;
 letter-spacing:.8pt;margin:14pt 0 5pt;padding-bottom:2pt;border-bottom:.75pt solid #bbb}
.headline{font-family:Helvetica,Arial,sans-serif;font-size:11pt;color:#333;margin:0 0 10pt}
.entry{margin:0 0 9pt}
.entry-head{display:flex;justify-content:space-between;gap:12pt;align-items:baseline}
.entry-title{font-weight:700}
.entry-meta{font-family:Helvetica,Arial,sans-serif;font-size:9pt;color:#555;
 white-space:nowrap}
.entry-sub{font-family:Helvetica,Arial,sans-serif;font-size:9.5pt;color:#444;
 margin:1pt 0 3pt}
ul{margin:3pt 0 0;padding-left:15pt}
li{margin:0 0 2.5pt}
p{margin:0 0 6pt}
.skills div{margin:0 0 3pt}
.skills b{font-family:Helvetica,Arial,sans-serif;font-size:9.5pt}
@page{size:A4;margin:14mm 15mm}
"""


def render_html(resume: ResumeContent, *, standalone: bool = True) -> str:
    """Single-column semantic HTML. The PDF is this, printed.

    Deliberately plain: no tables, no columns, no images, no text boxes, and
    headings spelled the way parsers expect to find them.
    """
    esc = html.escape
    contact = resume.contact
    out: list[str] = ['<div class="page">']

    out.append(f"<h1>{esc(contact.name or 'Your Name')}</h1>")
    bits = [contact.location, contact.email, contact.phone, *contact.links]
    spans = "".join(f"<span>{esc(bit)}</span>" for bit in bits if bit)
    if spans:
        out.append(f'<p class="contact">{spans}</p>')
    if resume.headline:
        out.append(f'<p class="headline">{esc(resume.headline)}</p>')

    if resume.summary:
        out.append("<h2>Summary</h2>")
        out.append(f"<p>{esc(resume.summary)}</p>")

    if resume.experience:
        out.append("<h2>Experience</h2>")
        for job in resume.experience:
            out.append('<div class="entry">')
            dates = _date_range(job.start, job.end)
            out.append(
                '<div class="entry-head">'
                f'<span class="entry-title">{esc(job.title or "Role")}</span>'
                f'<span class="entry-meta">{esc(dates)}</span></div>'
            )
            sub = " — ".join(part for part in (job.company, job.location) if part)
            if sub:
                out.append(f'<div class="entry-sub">{esc(sub)}</div>')
            if job.bullets:
                out.append("<ul>")
                out += [f"<li>{esc(b)}</li>" for b in job.bullets if b.strip()]
                out.append("</ul>")
            if job.tech:
                out.append(
                    f'<div class="entry-sub">Tools: {esc(", ".join(job.tech))}</div>'
                )
            out.append("</div>")

    if resume.projects:
        out.append("<h2>Projects</h2>")
        for project in resume.projects:
            out.append('<div class="entry">')
            out.append(
                '<div class="entry-head">'
                f'<span class="entry-title">{esc(project.name)}</span></div>'
            )
            if project.description:
                out.append(f"<p>{esc(project.description)}</p>")
            if project.bullets:
                out.append("<ul>")
                out += [f"<li>{esc(b)}</li>" for b in project.bullets if b.strip()]
                out.append("</ul>")
            if project.tech:
                out.append(
                    f'<div class="entry-sub">Tools: {esc(", ".join(project.tech))}</div>'
                )
            out.append("</div>")

    if resume.skills:
        out.append("<h2>Skills</h2>")
        out.append('<div class="skills">')
        for group in resume.skills:
            items = ", ".join(item for item in group.items if item)
            if not items:
                continue
            label = f"<b>{esc(group.group)}:</b> " if group.group else ""
            out.append(f"<div>{label}{esc(items)}</div>")
        out.append("</div>")

    if resume.education:
        out.append("<h2>Education</h2>")
        for school in resume.education:
            out.append('<div class="entry">')
            degree = " ".join(part for part in (school.degree, school.field) if part)
            out.append(
                '<div class="entry-head">'
                f'<span class="entry-title">{esc(degree or school.school)}</span>'
                f'<span class="entry-meta">{esc(_date_range(school.start, school.end))}</span>'
                "</div>"
            )
            if degree and school.school:
                out.append(f'<div class="entry-sub">{esc(school.school)}</div>')
            if school.detail:
                out.append(f"<p>{esc(school.detail)}</p>")
            out.append("</div>")

    if resume.certifications:
        out.append("<h2>Certifications</h2>")
        out.append("<ul>")
        for cert in resume.certifications:
            line = " — ".join(part for part in (cert.name, cert.issuer, cert.year) if part)
            out.append(f"<li>{esc(line)}</li>")
        out.append("</ul>")

    out.append("</div>")
    body = "\n".join(out)
    if not standalone:
        return body
    title = esc(contact.name or "Resume")
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        f"<title>{title} — Resume</title><style>{_CSS}</style></head>"
        f"<body>{body}</body></html>"
    )


def _date_range(start: str, end: str) -> str:
    start = (start or "").strip()
    end = (end or "").strip()
    if start and end:
        return f"{start} – {end}"
    if start:
        return f"{start} – Present"
    return end


def render_text(resume: ResumeContent) -> str:
    """Plain text, for pasting into a form's 'paste your resume' box."""
    lines: list[str] = []
    contact = resume.contact
    if contact.name:
        lines.append(contact.name)
    bits = [contact.location, contact.email, contact.phone, *contact.links]
    if any(bits):
        lines.append(" | ".join(bit for bit in bits if bit))
    if resume.headline:
        lines += ["", resume.headline]
    if resume.summary:
        lines += ["", "SUMMARY", resume.summary]

    if resume.experience:
        lines += ["", "EXPERIENCE"]
        for job in resume.experience:
            header = " | ".join(
                part for part in (job.title, job.company, job.location) if part
            )
            lines.append(f"{header} ({_date_range(job.start, job.end)})")
            lines += [f"- {bullet}" for bullet in job.bullets if bullet.strip()]
            if job.tech:
                lines.append(f"  Tools: {', '.join(job.tech)}")
            lines.append("")

    if resume.projects:
        lines += ["PROJECTS"]
        for project in resume.projects:
            lines.append(project.name)
            if project.description:
                lines.append(project.description)
            lines += [f"- {bullet}" for bullet in project.bullets if bullet.strip()]
            lines.append("")

    if resume.skills:
        lines += ["SKILLS"]
        for group in resume.skills:
            items = ", ".join(item for item in group.items if item)
            if items:
                lines.append(f"{group.group}: {items}" if group.group else items)
        lines.append("")

    if resume.education:
        lines += ["EDUCATION"]
        for school in resume.education:
            degree = " ".join(part for part in (school.degree, school.field) if part)
            lines.append(
                f"{degree or school.school} | {school.school} "
                f"({_date_range(school.start, school.end)})".strip()
            )
            if school.detail:
                lines.append(school.detail)
        lines.append("")

    if resume.certifications:
        lines += ["CERTIFICATIONS"]
        for cert in resume.certifications:
            lines.append(" — ".join(p for p in (cert.name, cert.issuer, cert.year) if p))

    return "\n".join(lines).strip() + "\n"


def render_docx(resume: ResumeContent) -> bytes:
    """ATS-safe DOCX: one column, built-in heading styles, no tables."""
    import docx
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt

    document = docx.Document()
    for name, size in (("Normal", 10.5),):
        style = document.styles[name]
        style.font.name = "Calibri"
        style.font.size = Pt(size)

    contact = resume.contact
    title = document.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.LEFT
    run = title.add_run(contact.name or "Your Name")
    run.bold = True
    run.font.size = Pt(18)

    bits = [contact.location, contact.email, contact.phone, *contact.links]
    if any(bits):
        line = document.add_paragraph(" | ".join(bit for bit in bits if bit))
        line.runs[0].font.size = Pt(9)
    if resume.headline:
        document.add_paragraph(resume.headline)

    def heading(text: str) -> None:
        document.add_heading(text, level=1)

    if resume.summary:
        heading("Summary")
        document.add_paragraph(resume.summary)

    if resume.experience:
        heading("Experience")
        for job in resume.experience:
            para = document.add_paragraph()
            para.add_run(job.title or "Role").bold = True
            tail = " | ".join(part for part in (job.company, job.location) if part)
            para.add_run(f"  {tail}" if tail else "")
            para.add_run(f"  ({_date_range(job.start, job.end)})")
            for bullet in job.bullets:
                if bullet.strip():
                    document.add_paragraph(bullet, style="List Bullet")
            if job.tech:
                document.add_paragraph(f"Tools: {', '.join(job.tech)}")

    if resume.projects:
        heading("Projects")
        for project in resume.projects:
            para = document.add_paragraph()
            para.add_run(project.name).bold = True
            if project.description:
                document.add_paragraph(project.description)
            for bullet in project.bullets:
                if bullet.strip():
                    document.add_paragraph(bullet, style="List Bullet")

    if resume.skills:
        heading("Skills")
        for group in resume.skills:
            items = ", ".join(item for item in group.items if item)
            if items:
                document.add_paragraph(
                    f"{group.group}: {items}" if group.group else items
                )

    if resume.education:
        heading("Education")
        for school in resume.education:
            para = document.add_paragraph()
            degree = " ".join(part for part in (school.degree, school.field) if part)
            para.add_run(degree or school.school).bold = True
            if school.school and degree:
                para.add_run(f"  {school.school}")
            para.add_run(f"  ({_date_range(school.start, school.end)})")
            if school.detail:
                document.add_paragraph(school.detail)

    if resume.certifications:
        heading("Certifications")
        for cert in resume.certifications:
            line = " — ".join(p for p in (cert.name, cert.issuer, cert.year) if p)
            document.add_paragraph(line, style="List Bullet")

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


async def render_pdf(resume: ResumeContent) -> bytes:
    """Print the HTML with headless Chromium.

    The PDF a recruiter opens is then the same document the ATS parses, and
    the preview in the UI is the same again — one renderer, no drift.
    """
    from playwright.async_api import async_playwright

    from .browser import launch_options

    markup = render_html(resume)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(**launch_options(headless=True))
        try:
            page = await browser.new_page()
            await page.set_content(markup, wait_until="load")
            return await page.pdf(
                format="A4",
                print_background=True,
                margin={"top": "14mm", "bottom": "14mm", "left": "15mm", "right": "15mm"},
            )
        finally:
            await browser.close()
