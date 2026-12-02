// History-API router. Every screen and every drill-down is a real URL, so the
// back button, bookmarks and share links all work without special cases.

const listeners = new Set();

export function currentLocation() {
  return { pathname: window.location.pathname, search: window.location.search };
}

export function navigate(url, { replace = false } = {}) {
  const target = new URL(url, window.location.origin);
  if (target.origin !== window.location.origin) {
    window.location.assign(target.href);
    return;
  }
  const next = target.pathname + target.search;
  if (replace) window.history.replaceState({}, "", next);
  else window.history.pushState({}, "", next);
  emit();
}

export function replace(url) {
  navigate(url, { replace: true });
}

export function onRoute(handler) {
  listeners.add(handler);
  return () => listeners.delete(handler);
}

export function emit() {
  const location = currentLocation();
  for (const handler of listeners) handler(location);
}

export function startRouter() {
  window.addEventListener("popstate", emit);
  document.addEventListener("click", (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    const anchor = event.target.closest && event.target.closest("a[data-link]");
    if (!anchor) return;
    const href = anchor.getAttribute("href");
    if (!href || href.startsWith("#") || anchor.target === "_blank" ||
        anchor.hasAttribute("download")) return;
    const url = new URL(href, window.location.origin);
    if (url.origin !== window.location.origin) return;
    event.preventDefault();
    navigate(url.pathname + url.search);
  });
}

export function linkHref(url) {
  return url;
}
