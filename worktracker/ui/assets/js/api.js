const BASE = "/worktracker/api";

export class ApiError extends Error {
  constructor(message, status, body) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.body = body;
  }
}

function detailOf(data, response) {
  if (data && typeof data === "object") {
    const detail = data.detail ?? data.error;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail.map((item) => item.msg || item.message || JSON.stringify(item)).join("; ");
    }
    if (detail && typeof detail === "object") {
      return detail.message || JSON.stringify(detail);
    }
  }
  if (typeof data === "string" && data.trim()) return data.trim().slice(0, 300);
  return `${response.status} ${response.statusText || "request failed"}`;
}

async function request(path, options = {}) {
  const { method = "GET", body, signal, headers = {} } = options;
  const init = {
    method,
    credentials: "same-origin",
    signal,
    headers: { Accept: "application/json", ...headers },
  };
  if (body !== undefined) {
    const form = typeof FormData !== "undefined" && body instanceof FormData;
    const raw = form
      || typeof body === "string"
      || (typeof Blob !== "undefined" && body instanceof Blob)
      || (typeof ArrayBuffer !== "undefined"
        && (body instanceof ArrayBuffer || ArrayBuffer.isView(body)));
    if (!form && !init.headers["Content-Type"]) {
      init.headers["Content-Type"] = "application/json";
    }
    init.body = raw ? body : JSON.stringify(body);
  }
  const response = await fetch(`${BASE}${path}`, init);
  const text = await response.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = { detail: text.slice(0, 500) }; }
  }
  if (!response.ok) {
    if (response.status === 401 && typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("niktrack:unauthorized"));
    }
    throw new ApiError(detailOf(data, response), response.status, data);
  }
  return data;
}

export const api = {
  get: (path, options = {}) => request(path, { ...options, method: "GET" }),
  post: (path, body, options = {}) => request(path, { ...options, method: "POST", body }),
  put: (path, body, options = {}) => request(path, { ...options, method: "PUT", body }),
  patch: (path, body, options = {}) => request(path, { ...options, method: "PATCH", body }),
  del: (path, options = {}) => request(path, { ...options, method: "DELETE" }),
  upload: (path, body, contentType = "application/octet-stream") =>
    request(path, { method: "POST", body, headers: { "Content-Type": contentType } }),
  uploadForm: (path, form, method = "POST") => request(path, { method, body: form }),
  request,
};

export function apiPath(path) {
  return `${BASE}${path}`;
}
