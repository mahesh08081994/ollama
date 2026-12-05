"""Browser automation for job application forms.

Split deliberately into three pieces:

  * `inspect_form`  — Playwright only, no model. Reads the page and returns
    the fields, their labels and options, plus whether there is a CAPTCHA or
    a login wall.
  * the Form Agent (agents/apply.py) — model only, no browser. Decides what
    goes in each field.
  * `execute_plan`  — Playwright only, no model. Types the agreed values,
    uploads the files, screenshots the result, and stops.

Nothing here submits unless `submit=True` is passed, which the apply pipeline
only does after an approval record exists. A CAPTCHA, a login wall or an
unanswered question stops the run and hands back to the user; this module
never tries to defeat either.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import asdict, dataclass, field
from typing import Any
from urllib.parse import urlparse

from ..config import get_settings

log = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 45_000
ACTION_TIMEOUT_MS = 15_000

# Text that means "sign in first". Pointless to automate past.
LOGIN_MARKERS = (
    "sign in to apply", "log in to apply", "create an account to apply",
    "please sign in", "please log in", "login required",
)
CAPTCHA_MARKERS = (
    "recaptcha", "g-recaptcha", "h-captcha", "hcaptcha", "cf-turnstile",
    "turnstile", "funcaptcha", "arkoselabs", "px-captcha",
)

# Fields we never fill automatically: legal attestations and anything that
# looks like a credential.
SENSITIVE_PATTERNS = re.compile(
    r"password|ssn|social.?security|national.?insurance|tax.?id|bank|iban|"
    r"sort.?code|account.?number|routing|credit.?card|cvv|passport.?number|"
    r"date.?of.?birth|dob\b",
    re.IGNORECASE,
)
ATTESTATION_PATTERNS = re.compile(
    r"certify|attest|declare|i agree|terms|consent|accurate and complete|"
    r"under penalty|authorise|authorize.*background|signature",
    re.IGNORECASE,
)


class BrowserUnavailable(RuntimeError):
    """Playwright or Chromium is not installed in this container."""


class ApplyBlocked(RuntimeError):
    """The page cannot or must not be automated."""


@dataclass
class FormField:
    selector: str
    kind: str  # text|textarea|select|radio|checkbox|file|email|tel|url|number|date
    name: str = ""
    field_id: str = ""
    label: str = ""
    placeholder: str = ""
    required: bool = False
    options: list[str] = field(default_factory=list)
    max_length: int | None = None
    # Set when the field must never be auto-filled.
    sensitive: bool = False
    attestation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FormInspection:
    url: str
    fields: list[FormField] = field(default_factory=list)
    page_title: str = ""
    has_captcha: bool = False
    needs_login: bool = False
    file_inputs: list[str] = field(default_factory=list)
    screenshot_png: bytes | None = None
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "page_title": self.page_title,
            "has_captcha": self.has_captcha,
            "needs_login": self.needs_login,
            "file_inputs": self.file_inputs,
            "notes": self.notes,
            "fields": [f.to_dict() for f in self.fields],
        }


def domain_of(url: str) -> str:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def check_allowed(url: str) -> None:
    """Refuse domains whose terms forbid automated applying."""
    settings = get_settings()
    host = domain_of(url)
    if not host:
        raise ApplyBlocked(f"Not a usable application URL: {url!r}")
    for blocked in settings.apply_blocklist_domains:
        blocked = blocked.strip().lower()
        if blocked and (host == blocked or host.endswith("." + blocked)):
            raise ApplyBlocked(
                f"{host} forbids automated applications, so JobPilot will not "
                "automate it. This one needs a manual hand-off."
            )


# --- field extraction -------------------------------------------------------
# Runs in the page, because resolving a field's visible label means walking
# the DOM (for/aria-labelledby/ancestor <label>/preceding text) and that is
# far cheaper in one pass than over many round trips.

_EXTRACT_JS = r"""
() => {
  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden') return false;
    if (el.type === 'hidden') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 || rect.height > 0;
  };

  const labelFor = (el) => {
    if (el.getAttribute('aria-label')) return el.getAttribute('aria-label').trim();
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const parts = labelledBy.split(/\s+/)
        .map((id) => document.getElementById(id))
        .filter(Boolean)
        .map((node) => node.textContent.trim());
      if (parts.length) return parts.join(' ').trim();
    }
    if (el.id) {
      const explicit = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (explicit) return explicit.textContent.trim();
    }
    const wrapping = el.closest('label');
    if (wrapping) return wrapping.textContent.trim();
    // Fall back to the nearest preceding text in the field's own group.
    const group = el.closest('div,fieldset,li,p,td');
    if (group) {
      const legend = group.querySelector('legend,label,.label,[class*="label"]');
      if (legend && legend.textContent.trim()) return legend.textContent.trim();
    }
    return '';
  };

  const cssPath = (el) => {
    if (el.id) return `#${CSS.escape(el.id)}`;
    if (el.name) {
      const tag = el.tagName.toLowerCase();
      return `${tag}[name="${CSS.escape(el.name)}"]`;
    }
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && parts.length < 6) {
      let part = node.tagName.toLowerCase();
      const parent = node.parentNode;
      if (parent) {
        const siblings = Array.from(parent.children).filter(
          (c) => c.tagName === node.tagName
        );
        if (siblings.length > 1) {
          part += `:nth-of-type(${siblings.indexOf(node) + 1})`;
        }
      }
      parts.unshift(part);
      if (node.id) { parts.unshift(`#${CSS.escape(node.id)}`); break; }
      node = parent;
    }
    return parts.join(' > ');
  };

  const out = [];
  const seenRadioGroups = new Set();
  const nodes = document.querySelectorAll('input, textarea, select');
  for (const el of nodes) {
    if (!visible(el)) continue;
    const tag = el.tagName.toLowerCase();
    let kind = tag === 'input' ? (el.type || 'text').toLowerCase() : tag;
    if (['submit', 'button', 'reset', 'image'].includes(kind)) continue;

    if (kind === 'radio') {
      const groupKey = el.name || cssPath(el);
      if (seenRadioGroups.has(groupKey)) continue;
      seenRadioGroups.add(groupKey);
      const group = el.name
        ? Array.from(document.querySelectorAll(
            `input[type="radio"][name="${CSS.escape(el.name)}"]`))
        : [el];
      out.push({
        selector: el.name ? `input[type="radio"][name="${CSS.escape(el.name)}"]`
                          : cssPath(el),
        kind: 'radio',
        name: el.name || '',
        field_id: el.id || '',
        label: labelFor(el) || el.name || '',
        placeholder: '',
        required: group.some((r) => r.required),
        options: group.map((r) => labelFor(r) || r.value).filter(Boolean),
        max_length: null,
      });
      continue;
    }

    let options = [];
    if (kind === 'select') {
      options = Array.from(el.options)
        .map((o) => (o.textContent || o.value || '').trim())
        .filter((t) => t.length > 0);
    }

    out.push({
      selector: cssPath(el),
      kind,
      name: el.name || '',
      field_id: el.id || '',
      label: labelFor(el),
      placeholder: el.placeholder || '',
      required: !!el.required || el.getAttribute('aria-required') === 'true',
      options,
      max_length: el.maxLength && el.maxLength > 0 ? el.maxLength : null,
    });
  }
  return { fields: out, title: document.title };
}
"""


def launch_options(*, headless: bool | None = None) -> dict[str, Any]:
    """Chromium launch options, in one place.

    Two things in this app drive a browser — form automation here and PDF
    rendering in resume_io. They have to agree on which binary to run, or an
    image that ships its own Chromium works for one and not the other.
    """
    settings = get_settings()
    options: dict[str, Any] = {
        "headless": settings.playwright_headless if headless is None else headless,
        "args": ["--no-sandbox", "--disable-dev-shm-usage"],
    }
    if settings.playwright_executable_path:
        options["executable_path"] = settings.playwright_executable_path
    return options


async def _launch(playwright: Any):
    return await playwright.chromium.launch(**launch_options())


async def inspect_form(url: str, *, screenshot: bool = True) -> FormInspection:
    """Open an application page and describe its form. Reads only."""
    check_allowed(url)
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover
        raise BrowserUnavailable(
            "Playwright is not installed. The apply pipeline runs in the worker "
            "image, which installs requirements-worker.txt."
        ) from exc

    inspection = FormInspection(url=url)
    async with async_playwright() as playwright:
        browser = await _launch(playwright)
        try:
            context = await browser.new_context(
                user_agent=get_settings().http_user_agent,
                viewport={"width": 1366, "height": 900},
            )
            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                raise ApplyBlocked(f"Could not open the application page: {exc}") from exc

            # Application forms are usually client-rendered; give them a beat.
            try:
                await page.wait_for_load_state("networkidle", timeout=12_000)
            except Exception:  # noqa: BLE001 - a busy page is still usable
                pass

            html = (await page.content()).lower()
            inspection.has_captcha = any(marker in html for marker in CAPTCHA_MARKERS)
            inspection.needs_login = any(marker in html for marker in LOGIN_MARKERS)

            payload = await page.evaluate(_EXTRACT_JS)
            inspection.page_title = payload.get("title") or ""
            for raw in payload.get("fields") or []:
                field_obj = FormField(
                    selector=raw.get("selector") or "",
                    kind=raw.get("kind") or "text",
                    name=raw.get("name") or "",
                    field_id=raw.get("field_id") or "",
                    label=_clean_label(raw.get("label") or ""),
                    placeholder=raw.get("placeholder") or "",
                    required=bool(raw.get("required")),
                    options=[_clean_label(o) for o in (raw.get("options") or [])][:60],
                    max_length=raw.get("max_length"),
                )
                probe = f"{field_obj.name} {field_obj.field_id} {field_obj.label}"
                field_obj.sensitive = bool(SENSITIVE_PATTERNS.search(probe))
                field_obj.attestation = bool(
                    field_obj.kind in ("checkbox", "radio")
                    and ATTESTATION_PATTERNS.search(probe)
                )
                if field_obj.kind == "file":
                    inspection.file_inputs.append(field_obj.selector)
                if field_obj.selector:
                    inspection.fields.append(field_obj)

            if screenshot:
                inspection.screenshot_png = await page.screenshot(full_page=True)

            if not inspection.fields:
                inspection.notes.append(
                    "No form fields found. The page may apply through a redirect "
                    "or an embedded iframe."
                )
            if inspection.has_captcha:
                inspection.notes.append(
                    "A CAPTCHA is present. This application needs you to finish it."
                )
            if inspection.needs_login:
                inspection.notes.append(
                    "The page asks for an account before applying."
                )
            await context.close()
        finally:
            await browser.close()
    return inspection


def _clean_label(text: str) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    text = re.sub(r"\s*\*\s*$", "", text)
    return text[:300]


# --- execution --------------------------------------------------------------


@dataclass
class ExecutionResult:
    filled: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    submitted: bool = False
    confirmation_text: str = ""
    final_url: str = ""
    screenshot_png: bytes | None = None
    stopped_reason: str = ""
    # Required fields the page itself refused to accept as answered.
    blocking_fields: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "filled": self.filled,
            "failed": [{"selector": s, "error": e} for s, e in self.failed],
            "submitted": self.submitted,
            "confirmation_text": self.confirmation_text,
            "final_url": self.final_url,
            "stopped_reason": self.stopped_reason,
            "blocking_fields": self.blocking_fields,
        }


SUBMIT_SELECTORS = (
    "button[type=submit]",
    "input[type=submit]",
    "button:has-text('Submit application')",
    "button:has-text('Submit Application')",
    "button:has-text('Submit')",
    "button:has-text('Send application')",
    "button:has-text('Apply')",
)

# Why a page refused to submit, in the page's own words. HTML validation is
# the usual reason — a required field the plan deliberately left alone, most
# often a legal attestation — and "found no confirmation message" does not
# tell the candidate which one to go and tick.
_INVALID_JS = r"""
() => {
  const labelText = (el) => {
    if (el.id) {
      const tag = document.querySelector(`label[for="${el.id}"]`);
      if (tag && tag.innerText.trim()) return tag.innerText.trim();
    }
    const parent = el.closest('label');
    if (parent && parent.innerText.trim()) return parent.innerText.trim();
    return el.getAttribute('aria-label') || el.name || el.id || '';
  };
  const out = [];
  for (const el of document.querySelectorAll(
    'input:invalid, select:invalid, textarea:invalid'
  )) {
    out.push({
      selector: el.id ? '#' + el.id : (el.name ? `[name="${el.name}"]` : el.tagName),
      label: labelText(el).replace(/\s*\*\s*$/, '').slice(0, 160),
      message: (el.validationMessage || '').slice(0, 160),
      kind: (el.type || el.tagName).toLowerCase(),
    });
  }
  return out;
}
"""


async def _blocking_fields(page: Any) -> list[dict[str, str]]:
    try:
        return await page.evaluate(_INVALID_JS)
    except Exception:  # noqa: BLE001 - a diagnostic must never break a run
        return []


def describe_blockers(blockers: list[dict[str, str]]) -> str:
    named = [item for item in blockers if item.get("label")]
    if not named:
        return ""
    listed = "; ".join(
        f"{item['label']}" + (f" ({item['message']})" if item.get("message") else "")
        for item in named[:6]
    )
    return (
        "The form will not submit until these are answered on the page: "
        + listed
        + ". Fields like a tick-box certifying the information are left for "
        "you on purpose."
    )


CONFIRMATION_MARKERS = (
    "thank you for applying", "application received", "application submitted",
    "we have received your application", "thanks for applying",
    "your application has been", "successfully submitted",
)


async def execute_plan(
    url: str,
    plan: list[dict[str, Any]],
    *,
    file_uploads: dict[str, str] | None = None,
    submit: bool = False,
) -> ExecutionResult:
    """Fill the form from an approved plan.

    `submit` is the only thing that turns this from a dry run into a real
    application, and the caller must have an approval record to pass True.
    """
    check_allowed(url)
    settings = get_settings()
    if submit and settings.apply_dry_run_only:
        raise ApplyBlocked(
            "APPLY_DRY_RUN_ONLY is set, so this deployment never submits."
        )

    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:  # pragma: no cover
        raise BrowserUnavailable("Playwright is not installed.") from exc

    result = ExecutionResult()
    async with async_playwright() as playwright:
        browser = await _launch(playwright)
        try:
            context = await browser.new_context(
                user_agent=settings.http_user_agent,
                viewport={"width": 1366, "height": 900},
                accept_downloads=False,
            )
            page = await context.new_page()
            page.set_default_timeout(ACTION_TIMEOUT_MS)
            await page.goto(url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
            try:
                await page.wait_for_load_state("networkidle", timeout=12_000)
            except Exception:  # noqa: BLE001
                pass

            for step in plan:
                selector = str(step.get("selector") or "")
                if not selector:
                    continue
                try:
                    await _fill_one(page, step, file_uploads or {})
                except Exception as exc:  # noqa: BLE001 - report, keep going
                    result.failed.append((selector, f"{type(exc).__name__}: {exc}"))
                    continue
                result.filled.append(selector)

            # Re-check for a CAPTCHA: many forms only render one after input.
            html = (await page.content()).lower()
            if any(marker in html for marker in CAPTCHA_MARKERS):
                result.stopped_reason = (
                    "A CAPTCHA appeared on the form. Finish this one yourself — "
                    "the form is filled in and waiting."
                )
                submit = False

            result.screenshot_png = await page.screenshot(full_page=True)
            result.final_url = page.url
            # Ask the page what it still refuses to accept. On a dry run this
            # is the honest answer to "could this be submitted?" — far better
            # than trusting the plan's own account of what it filled.
            result.blocking_fields = await _blocking_fields(page)

            if submit:
                submitted = await _click_submit(page)
                if not submitted:
                    result.stopped_reason = (
                        "Could not find the submit button. The form is filled in; "
                        "finish it in the browser."
                    )
                else:
                    try:
                        await page.wait_for_load_state("networkidle", timeout=25_000)
                    except Exception:  # noqa: BLE001
                        pass
                    await asyncio.sleep(1.5)
                    body = (await page.inner_text("body")).strip()
                    lowered = body.lower()
                    result.confirmation_text = next(
                        (
                            line.strip()
                            for line in body.splitlines()
                            if any(m in line.lower() for m in CONFIRMATION_MARKERS)
                        ),
                        "",
                    )
                    result.submitted = any(
                        marker in lowered for marker in CONFIRMATION_MARKERS
                    )
                    if not result.submitted:
                        result.blocking_fields = await _blocking_fields(page)
                        result.stopped_reason = describe_blockers(
                            result.blocking_fields
                        ) or (
                            "Submitted the form but found no confirmation message. "
                            "Check the screenshot before counting this as applied."
                        )
                    result.final_url = page.url
                    result.screenshot_png = await page.screenshot(full_page=True)

            await context.close()
        finally:
            await browser.close()
    return result


async def _fill_one(page: Any, step: dict[str, Any], uploads: dict[str, str]) -> None:
    selector = step["selector"]
    kind = (step.get("kind") or "text").lower()
    value = step.get("value")

    locator = page.locator(selector).first
    await locator.wait_for(state="attached", timeout=ACTION_TIMEOUT_MS)

    if kind == "file":
        path = uploads.get(selector) or (value if isinstance(value, str) else "")
        if not path:
            raise ValueError("no file supplied for this upload field")
        await locator.set_input_files(path)
        return
    if kind == "select":
        try:
            await locator.select_option(label=str(value))
        except Exception:
            await locator.select_option(value=str(value))
        return
    if kind == "checkbox":
        if bool(value):
            await locator.check()
        else:
            await locator.uncheck()
        return
    if kind == "radio":
        option = page.locator(f"{selector}").filter(has_text=str(value)).first
        try:
            await option.check(timeout=4_000)
        except Exception:
            # Fall back to matching the option's own value attribute.
            await page.locator(f'{selector}[value="{value}"]').first.check()
        return

    await locator.fill(str(value if value is not None else ""))


async def _click_submit(page: Any) -> bool:
    for selector in SUBMIT_SELECTORS:
        try:
            button = page.locator(selector).first
            if await button.count() == 0:
                continue
            await button.scroll_into_view_if_needed(timeout=4_000)
            await button.click(timeout=8_000)
            return True
        except Exception:  # noqa: BLE001 - try the next candidate
            continue
    return False
