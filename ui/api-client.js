(function initializeJobGenieAPI(global) {
  'use strict';

  const localStandalone = (
    global.location.protocol === 'file:'
    || (
      ['localhost', '127.0.0.1'].includes(global.location.hostname)
      && !['', '80', '443', '3000'].includes(global.location.port)
    )
  );
  const baseURLs = Object.freeze({
    brain: localStandalone ? 'http://localhost:8000' : '/api/brain',
    dna: localStandalone ? 'http://localhost:8001' : '/api/dna',
  });
  const unsafeMethods = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
  let csrfToken = '';

  function normalizedPath(path) {
    const value = String(path || '');
    return value.startsWith('/') ? value : `/${value}`;
  }

  async function request(service, path, init={}) {
    const baseURL = baseURLs[service];
    if(!baseURL) throw new Error(`Unknown API service: ${service}`);
    const method = String(init.method || 'GET').toUpperCase();
    const headers = new Headers(init.headers || {});
    if(csrfToken && unsafeMethods.has(method)) {
      headers.set('X-CSRF-Token', csrfToken);
    }
    return global.fetch(`${baseURL}${normalizedPath(path)}`, {
      ...init,
      headers,
      credentials: 'include',
    });
  }

  global.JobGenieAPI = Object.freeze({
    localStandalone,
    baseURLs,
    brain(path, init={}) {
      return request('brain', path, init);
    },
    dna(path, init={}) {
      return request('dna', path, init);
    },
    setCSRFToken(value) {
      csrfToken = String(value || '');
    },
    clearSession() {
      csrfToken = '';
    },
  });
})(globalThis);
