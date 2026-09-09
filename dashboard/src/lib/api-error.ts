/**
 * Surface the API's `{ error: string, code?: string }` body on failed responses.
 * fetchAPI uses this so callers never see a bare status when the server sent a reason.
 */

export function parseApiError(status: number, bodyTextOrJson: string | unknown): string {
  const fallback = `API Error: ${status}`;
  const parsed = coerceBody(bodyTextOrJson);
  if (parsed === undefined) return fallback;

  if (parsed && typeof parsed === 'object' && 'error' in parsed) {
    const message = (parsed as { error: unknown }).error;
    if (typeof message === 'string' && message.trim() !== '') return message;
  }

  return fallback;
}

function coerceBody(bodyTextOrJson: string | unknown): unknown | undefined {
  if (typeof bodyTextOrJson !== 'string') return bodyTextOrJson;

  const trimmed = bodyTextOrJson.trim();
  if (!trimmed) return undefined;

  try {
    return JSON.parse(trimmed);
  } catch {
    return undefined;
  }
}
