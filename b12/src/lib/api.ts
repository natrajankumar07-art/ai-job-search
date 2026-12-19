export const API_BASE = (import.meta.env.PUBLIC_API_BASE ?? '').replace(/\/$/, '');
export const API_ROOT = API_BASE ? `${API_BASE}/api/v1` : '';
export const REQUEST_TIMEOUT_MS = 20_000;

export type ApiErrorShape = { error?: { code?: string; message?: string } };
export class ApiError extends Error {
  status: number;
  code: string;
  constructor(message: string, status: number, code = '') {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
  }
}

let csrfToken = '';
export function setCsrfToken(token: string) { csrfToken = token; }
export function clearCsrfToken() { csrfToken = ''; }

export async function request<T>(path: string, options: {
  method?: 'GET' | 'POST' | 'PATCH';
  orgId?: string;
  body?: unknown;
} = {}): Promise<T> {
  if (!API_ROOT) throw new ApiError('Workspace not connected: the secure API is not configured for this site yet', 0, 'not_configured');
  const method = options.method ?? 'GET';
  const url = `${API_ROOT}${path.startsWith('/') ? path : `/${path}`}`;
  const headers = new Headers({ Accept: 'application/json', 'Content-Type': 'application/json' });
  if (!path.startsWith('/auth/')) {
    if (!options.orgId) throw new ApiError('Organization context is unavailable. Please sign in again.', 401, 'organization_missing');
    headers.set('X-Organization-Id', options.orgId);
  }
  // Signing in and registering start a session, so there is no token to send yet. The API checks their Origin.
  const startsSession = path === '/auth/login' || path === '/auth/register';
  if (!startsSession && (method === 'POST' || method === 'PATCH')) {
    if (!csrfToken) throw new ApiError('Secure session token is unavailable. Retry the request.', 0, 'csrf_unavailable');
    headers.set('X-CSRF-Token', csrfToken);
  }
  const controller = new AbortController();
  const timeout = window.setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
  try {
    const response = await fetch(url, {
      method,
      credentials: 'include',
      headers,
      signal: controller.signal,
      ...(options.body !== undefined ? { body: JSON.stringify(options.body) } : {}),
    });
    let payload: any = null;
    try { payload = await response.json(); } catch { payload = null; }
    if (!response.ok) {
      const code = payload?.error?.code ?? '';
      const message = code === 'registration_unavailable'
        ? 'Registration is not open yet'
        : response.status === 429
          ? 'Too many attempts. Please wait and try again.'
          : payload?.error?.message || `Request failed (${response.status}).`;
      throw new ApiError(message, response.status, code);
    }
    return payload as T;
  } catch (error) {
    if (error instanceof ApiError) throw error;
    if (error instanceof DOMException && error.name === 'AbortError') throw new ApiError('The request timed out. Please try again.', 0, 'timeout');
    throw new ApiError('Network error. Check your connection and try again.', 0, 'network');
  } finally {
    window.clearTimeout(timeout);
  }
}

export async function refreshCsrf(): Promise<string> {
  const result = await request<{ csrf_token: string }>('/auth/csrf');
  setCsrfToken(result.csrf_token);
  return result.csrf_token;
}
