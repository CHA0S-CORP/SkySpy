// One place for turning untrusted strings (third-party feeds, model output,
// radio-broadcast identifiers) into something safe to put in the DOM.
//
// The JWT pair lives in localStorage, so any script injection is a session
// takeover — never hand a server/user string to innerHTML / Leaflet popups
// without going through here.
import DOMPurify from 'dompurify';

// Tight allow-list: inline formatting + links, nothing that loads or runs.
const ALLOWED_TAGS = ['a', 'b', 'strong', 'i', 'em', 'u', 'br', 'p', 'ul', 'ol', 'li', 'span'];
const ALLOWED_ATTR = ['href', 'title'];
const HTTP_URL_RE = /^https?:\/\//i;

let hooked = false;
function ensureHooks() {
  if (hooked) return;
  hooked = true;
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName !== 'A') return;
    const href = node.getAttribute('href');
    if (href && safeHttpUrl(href)) {
      node.setAttribute('target', '_blank');
      node.setAttribute('rel', 'noopener noreferrer');
    } else {
      node.removeAttribute('href');
    }
  });
}

/**
 * Sanitize an untrusted HTML fragment for `dangerouslySetInnerHTML`.
 * Keeps basic inline formatting and http(s) links; strips everything else
 * (scripts, event handlers, images, styles, non-http link schemes).
 * @param {unknown} html
 * @returns {string}
 */
export function sanitizeHtml(html) {
  if (html == null || html === '') return '';
  ensureHooks();
  return DOMPurify.sanitize(String(html), {
    ALLOWED_TAGS,
    ALLOWED_ATTR,
    ALLOWED_URI_REGEXP: HTTP_URL_RE,
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
  });
}

/**
 * Return `url` only if it is an absolute http(s) URL, else null. Use for any
 * href/src taken from server or third-party data (blocks javascript:, data:,
 * vbscript:, and scheme-relative tricks).
 * @param {unknown} url
 * @returns {string|null}
 */
export function safeHttpUrl(url) {
  if (typeof url !== 'string') return null;
  const trimmed = url.trim();
  if (!HTTP_URL_RE.test(trimmed)) return null;
  try {
    const parsed = new URL(trimmed);
    return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? parsed.href : null;
  } catch {
    return null;
  }
}

const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

/**
 * Escape a value for interpolation into an HTML string (text or attribute).
 * @param {unknown} value
 * @returns {string}
 */
export function escapeHtml(value) {
  if (value == null) return '';
  return String(value).replace(/[&<>"']/g, (c) => HTML_ESCAPES[c]);
}
