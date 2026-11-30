// Same-origin JSON helpers. Same fetch options and error extraction as the legacy app.js (postJsonRaw and the
// per-endpoint GET sites): no retries, relative URLs only, the server's "error" field becomes Error.message.
// Two further legacy sites send no body and no headers: deleteEditingProfile (fetch DELETE, see deleteJson) and
// resetEditingProfileStats (fetch POST, see postJson called without a body).

async function readJson(res) {
  return res.json().catch(() => ({}));
}

export async function getJson(url) {
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    const data = await readJson(res);
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return res.json();
}

export async function postJson(url, body) {
  const res = await (body === undefined
    ? fetch(url, { method: "POST" })
    : fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      }));
  const data = await readJson(res);
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

export async function deleteJson(url) {
  const res = await fetch(url, { method: "DELETE" });
  const data = await readJson(res);
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}
