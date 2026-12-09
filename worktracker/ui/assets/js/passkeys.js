// WebAuthn helpers: convert the server's base64url JSON options to the
// ArrayBuffers the browser API needs, and convert the resulting credential
// back to the base64url JSON shape the Python verifier accepts.

function bytesToBase64url(value) {
  const bytes = new Uint8Array(value);
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

function base64urlToBytes(value) {
  const text = String(value || "").replace(/-/g, "+").replace(/_/g, "/");
  const padded = text + "=".repeat((4 - (text.length % 4)) % 4);
  const binary = atob(padded);
  const bytes = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
  return bytes;
}

function decodeOptions(options) {
  const out = { ...options };
  if (out.challenge) out.challenge = base64urlToBytes(out.challenge);
  if (out.user && out.user.id) out.user = { ...out.user, id: base64urlToBytes(out.user.id) };
  for (const key of ["allowCredentials", "excludeCredentials"]) {
    if (Array.isArray(out[key])) {
      out[key] = out[key].map((item) => ({ ...item, id: base64urlToBytes(item.id) }));
    }
  }
  return out;
}

function credentialJSON(credential) {
  const response = credential.response;
  const out = {
    id: credential.id,
    rawId: bytesToBase64url(credential.rawId),
    type: credential.type,
  };
  if (typeof response.attestationObject !== "undefined") {
    out.authenticatorAttachment = credential.authenticatorAttachment || undefined;
    out.response = {
      clientDataJSON: bytesToBase64url(response.clientDataJSON),
      attestationObject: bytesToBase64url(response.attestationObject),
      transports: typeof response.getTransports === "function" ? response.getTransports() : [],
    };
  } else {
    out.response = {
      clientDataJSON: bytesToBase64url(response.clientDataJSON),
      authenticatorData: bytesToBase64url(response.authenticatorData),
      signature: bytesToBase64url(response.signature),
      userHandle: response.userHandle ? bytesToBase64url(response.userHandle) : null,
    };
  }
  return out;
}

function renameError(error) {
  if (error && error.name) return error;
  return new Error(error && error.message ? error.message : "Passkey failed.");
}

export function supported() {
  return typeof window !== "undefined"
    && typeof window.PublicKeyCredential !== "undefined"
    && typeof navigator !== "undefined" && !!navigator.credentials;
}

export async function create(options) {
  if (!supported()) throw new Error("This browser does not support passkeys.");
  try {
    const credential = await navigator.credentials.create({
      publicKey: decodeOptions(options),
    });
    if (!credential) throw new Error("Passkey creation returned no credential.");
    return credentialJSON(credential);
  } catch (error) {
    throw renameError(error);
  }
}

export async function get(options) {
  if (!supported()) throw new Error("This browser does not support passkeys.");
  try {
    const credential = await navigator.credentials.get({
      publicKey: decodeOptions(options),
    });
    if (!credential) throw new Error("Passkey sign-in returned no credential.");
    return credentialJSON(credential);
  } catch (error) {
    throw renameError(error);
  }
}

export function errorText(error) {
  if (!error) return "Passkey failed.";
  if (error.name === "NotAllowedError" || error.name === "AbortError") {
    return "The passkey prompt was cancelled or timed out.";
  }
  if (error.name === "InvalidStateError") {
    return "This device is already registered as a passkey.";
  }
  if (error.name === "SecurityError") {
    return "Passkeys need HTTPS and a matching origin.";
  }
  return error.message || "Passkey failed.";
}
