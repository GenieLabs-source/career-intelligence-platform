(function configureStarityAPI(global) {
  'use strict';

  var config = global.STARITY_CONFIG && typeof global.STARITY_CONFIG === 'object'
    ? global.STARITY_CONFIG
    : {};
  var localHostnames = ['localhost', '127.0.0.1', '[::1]', '::1'];

  function isLoopbackHostname(value) {
    return localHostnames.includes(String(value || '').toLowerCase());
  }

  var isLocalDemo = isLoopbackHostname(global.location.hostname);
  var csrfToken = '';
  var csrfHydrated = false;
  var csrfRestorePromise = null;
  var sessionHintKey = 'starity_session_hint';
  var unsafeMethods = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
  var configuredReadTimeout = Number(config.readTimeoutMs);
  var readTimeoutMs = Number.isFinite(configuredReadTimeout)
    ? Math.min(60000, Math.max(1000, configuredReadTimeout))
    : 15000;
  var configuredMutationTimeout = Number(config.mutationTimeoutMs);
  var mutationTimeoutMs = Number.isFinite(configuredMutationTimeout)
    ? Math.min(180000, Math.max(1000, configuredMutationTimeout))
    : 75000;

  function parseHTTPURL(value) {
    try {
      var text = String(value || '').trim();
      if (!text) return null;
      var parsed = new URL(text, global.location.href);
      if (!['http:', 'https:'].includes(parsed.protocol)) return null;
      if (parsed.username || parsed.password) return null;
      return parsed;
    } catch (error) {
      return null;
    }
  }

  function normalizeBase(value) {
    var parsed = parseHTTPURL(value);
    return parsed ? parsed.href.replace(/\/+$/, '') : '';
  }

  function storedLocalBase(key) {
    if (!isLocalDemo) return '';
    try {
      var parsed = parseHTTPURL(global.localStorage.getItem(key));
      return parsed && isLoopbackHostname(parsed.hostname)
        ? parsed.href.replace(/\/+$/, '')
        : '';
    } catch (error) {
      return '';
    }
  }

  function serviceBase(configKey, storageKey, localDefault, deployedPath) {
    var configured = normalizeBase(config[configKey]);
    if (configured) return configured;
    var localOverride = storedLocalBase(storageKey);
    if (localOverride) return localOverride;
    return isLocalDemo
      ? localDefault
      : global.location.origin + deployedPath;
  }

  var bases = Object.freeze({
    brain: serviceBase(
      'brainApi',
      'gc_api',
      'http://localhost:8000',
      '/api/brain'
    ),
    careerDna: serviceBase(
      'careerDnaApi',
      'starity_dna_api',
      'http://localhost:8001',
      '/api/career-dna'
    ),
    voice: serviceBase(
      'voiceApi',
      'starity_voice_api',
      'http://localhost:8002',
      '/api/voice'
    ),
  });

  var trustedOrigins = new Set([global.location.origin]);
  if (Array.isArray(config.trustedApiOrigins)) {
    config.trustedApiOrigins.forEach(function addTrustedOrigin(value) {
      var parsed = parseHTTPURL(value);
      if (!parsed) return;
      if (parsed.protocol === 'https:' || isLoopbackHostname(parsed.hostname)) {
        trustedOrigins.add(parsed.origin);
      }
    });
  }

  function isTrustedRequestURL(value) {
    var parsed = parseHTTPURL(value);
    if (!parsed) return false;
    if (trustedOrigins.has(parsed.origin)) return true;
    return isLocalDemo && isLoopbackHostname(parsed.hostname);
  }

  function accessToken() {
    try {
      return global.sessionStorage.getItem('starity_access_token')
        || global.localStorage.getItem('starity_access_token')
        || '';
    } catch (error) {
      return '';
    }
  }

  function clearAccessToken() {
    [global.localStorage, global.sessionStorage].forEach(function clearToken(store) {
      try {
        store.removeItem('starity_access_token');
      } catch (error) {
        // Storage may be disabled by browser privacy settings.
      }
    });
  }

  var identityKeys = new Set([
    'gc_account',
    'gc_uid',
    'pay_uid',
    'starity_access_token',
    'starity_career_dna',
    'starity_person_id',
    'starity_phase1_summary',
    sessionHintKey,
    'starity_user',
  ]);
  var identityPrefixes = [
    'jg_',
    'starity_discovery_',
    'starity_plan_context:',
    'starity_plan_request:',
  ];

  function clearIdentity() {
    csrfToken = '';
    csrfHydrated = false;
    csrfRestorePromise = null;
    [global.localStorage, global.sessionStorage].forEach(function clearStore(store) {
      var keys = [];
      for (var index = 0; index < store.length; index += 1) {
        var key = store.key(index);
        var isIdentityScoped = key && identityPrefixes.some(function hasPrefix(prefix) {
          return key.indexOf(prefix) === 0;
        });
        if (key && (isIdentityScoped || identityKeys.has(key))) {
          keys.push(key);
        }
      }
      keys.forEach(function removeIdentityKey(key) {
        store.removeItem(key);
      });
    });
  }

  function localDemoPersonId() {
    if (!isLocalDemo) return '';
    try {
      var directKeys = ['starity_person_id', 'gc_uid', 'jg_person_id'];
      for (var index = 0; index < directKeys.length; index += 1) {
        var directValue = String(
          global.localStorage.getItem(directKeys[index]) || ''
        ).trim();
        if (directValue) return directValue;
      }
      var user = JSON.parse(global.localStorage.getItem('jg_user') || '{}');
      return String(user.personId || user.person_id || '').trim();
    } catch (error) {
      return '';
    }
  }

  function copyHeaders(initial) {
    var result = {};
    if (!initial) return result;
    if (typeof initial.forEach === 'function') {
      initial.forEach(function copyHeader(value, key) {
        result[key] = value;
      });
      return result;
    }
    if (Array.isArray(initial)) {
      initial.forEach(function copyHeaderPair(pair) {
        if (Array.isArray(pair) && pair.length === 2) {
          result[pair[0]] = pair[1];
        }
      });
      return result;
    }
    Object.keys(initial).forEach(function copyHeader(key) {
      result[key] = initial[key];
    });
    return result;
  }

  function removeHeader(result, name) {
    Object.keys(result).forEach(function removeHeader(key) {
      if (key.toLowerCase() === name.toLowerCase()) delete result[key];
    });
  }

  function hasHeader(result, name) {
    return Object.keys(result).some(function matchHeader(key) {
      return key.toLowerCase() === name.toLowerCase();
    });
  }

  function headers(initial, url) {
    var result = copyHeaders(initial);
    if (!isTrustedRequestURL(url)) {
      removeHeader(result, 'Authorization');
      removeHeader(result, 'X-Person-Id');
      return result;
    }
    var token = accessToken();
    if (token) {
      removeHeader(result, 'Authorization');
      result.Authorization = 'Bearer ' + token;
    }
    var parsedURL = parseHTTPURL(url);
    var localIdentityAllowed = isLocalDemo
      && parsedURL
      && isLoopbackHostname(parsedURL.hostname);
    if (!localIdentityAllowed) {
      removeHeader(result, 'X-Person-Id');
    } else {
      var personId = localDemoPersonId();
      if (personId && !hasHeader(result, 'X-Person-Id')) {
        result['X-Person-Id'] = personId;
      }
    }
    return result;
  }

  function sendRequest(url, options) {
    var requestOptions = Object.assign({}, options || {});
    var method = String(requestOptions.method || 'GET').toUpperCase();
    var requestedTimeout = Number(requestOptions.timeoutMs);
    var timeoutMs = Number.isFinite(requestedTimeout)
      ? Math.min(180000, Math.max(1000, requestedTimeout))
      : (unsafeMethods.has(method) ? mutationTimeoutMs : readTimeoutMs);
    delete requestOptions.timeoutMs;
    requestOptions.headers = headers(requestOptions.headers, url);
    if (csrfToken && unsafeMethods.has(method)) {
      removeHeader(requestOptions.headers, 'X-CSRF-Token');
      requestOptions.headers['X-CSRF-Token'] = csrfToken;
    }
    requestOptions.credentials = 'include';
    var controller = null;
    var timeoutId = null;
    if (!requestOptions.signal && typeof global.AbortController === 'function') {
      controller = new global.AbortController();
      requestOptions.signal = controller.signal;
      timeoutId = global.setTimeout(function abortStalledRequest() {
        controller.abort();
      }, timeoutMs);
    }
    // Keep the controller armed after response headers arrive: fetch resolves
    // before response.json()/blob() has consumed the body, and a stalled body
    // must be aborted too. Failed connections can release their timer early.
    return global.fetch(url, requestOptions).catch(function requestFailed(error) {
      if (timeoutId !== null) global.clearTimeout(timeoutId);
      throw error;
    });
  }

  function hasSessionHint() {
    var hasSessionHint = false;
    try {
      hasSessionHint = global.sessionStorage.getItem(sessionHintKey) === '1';
    } catch (error) {
      hasSessionHint = false;
    }
    return hasSessionHint;
  }

  function shouldRestoreSession() {
    return (
      !csrfToken
      && !csrfHydrated
      && (!isLocalDemo || hasSessionHint())
    );
  }

  function restoreSession() {
    if (!shouldRestoreSession()) {
      if (isLocalDemo && !hasSessionHint()) csrfHydrated = true;
      return Promise.resolve(null);
    }
    if (csrfRestorePromise) return csrfRestorePromise;

    var url = bases.brain + '/auth/me';
    csrfRestorePromise = sendRequest(url)
      .then(function parseSession(response) {
        if (response.status === 401 || response.status === 403) return null;
        if (!response.ok) {
          var error = new Error('Your session could not be checked. Please retry.');
          error.code = 'session_unavailable';
          throw error;
        }
        return response.json().catch(function invalidSessionBody() {
          return null;
        });
      })
      .then(function applySession(session) {
        csrfHydrated = true;
        if (session && session.authenticated === true && session.csrf_token) {
          csrfToken = String(session.csrf_token);
          clearAccessToken();
        }
        return session;
      })
      .finally(function clearRestorePromise() {
        csrfRestorePromise = null;
      });
    return csrfRestorePromise;
  }

  function request(url, options) {
    if (!isTrustedRequestURL(url)) {
      return Promise.reject(new TypeError('Blocked untrusted API endpoint'));
    }
    if (shouldRestoreSession()) {
      return restoreSession().then(function issuePreparedRequest() {
        return sendRequest(url, options);
      });
    }
    return sendRequest(url, options);
  }

  function isApprovedUploadURL(value) {
    var parsed = parseHTTPURL(value);
    if (!parsed) return false;
    if (isLocalDemo && isLoopbackHostname(parsed.hostname)) return true;
    if (parsed.protocol !== 'https:') return false;
    return parsed.hostname === 's3.amazonaws.com'
      || (parsed.hostname.startsWith('s3.') && parsed.hostname.endsWith('.amazonaws.com'))
      || parsed.hostname.endsWith('.r2.cloudflarestorage.com');
  }

  // Presigned object-storage URLs are deliberately separate from API requests.
  // They receive only the file and its signed Content-Type: never session cookies,
  // bearer tokens, person identifiers, or CSRF headers.
  function uploadPresigned(url, file, contentType, options) {
    if (!isApprovedUploadURL(url)) {
      return Promise.reject(new TypeError('Blocked untrusted upload endpoint'));
    }
    var requestedTimeout = Number(options && options.timeoutMs);
    var timeoutMs = Number.isFinite(requestedTimeout)
      ? Math.min(180000, Math.max(1000, requestedTimeout))
      : mutationTimeoutMs;
    var controller = typeof global.AbortController === 'function'
      ? new global.AbortController()
      : null;
    var timeoutId = controller
      ? global.setTimeout(function abortStalledUpload() { controller.abort(); }, timeoutMs)
      : null;
    var requestOptions = {
      method: 'PUT',
      headers: {'Content-Type': String(contentType || 'application/octet-stream')},
      body: file,
      credentials: 'omit',
      mode: 'cors',
      redirect: 'error',
    };
    if (controller) requestOptions.signal = controller.signal;
    return global.fetch(url, requestOptions).finally(function clearUploadTimeout() {
      if (timeoutId !== null) global.clearTimeout(timeoutId);
    });
  }

  function serviceRequest(service, path, options) {
    var base = bases[service];
    if (!base) {
      return Promise.reject(new TypeError('Unknown API service'));
    }
    var normalizedPath = String(path || '');
    if (!normalizedPath.startsWith('/')) normalizedPath = '/' + normalizedPath;
    return request(base + normalizedPath, options);
  }


  // Resolve the signed-in person from the server session. The session is the
  // authority: localStorage is consulted only in the local demo, where there is
  // no auth service to ask. Cached per page load; pass {refresh:true} to refetch.
  var sessionPromise = null;

  function session(options) {
    if (!sessionPromise || (options && options.refresh)) {
      sessionPromise = serviceRequest('brain', '/auth/me')
        .then(function readSession(response) {
          if (response.status === 401 || response.status === 403) return null;
          if (!response.ok) {
            var error = new Error('Your session could not be checked. Please retry.');
            error.code = 'session_unavailable';
            throw error;
          }
          return response.json();
        })
        .then(function useSession(payload) {
          if (!payload || payload.authenticated !== true) return null;
          if (payload.csrf_token) csrfToken = payload.csrf_token;
          return payload;
        })
        .catch(function sessionUnavailable(error) {
          sessionPromise = null;
          if (isLocalDemo) return null;
          if (!error.code) error.code = 'session_unavailable';
          throw error;
        });
    }
    return sessionPromise;
  }

  function personId() {
    return session().then(function pick(payload) {
      var user = (payload && payload.user) || {};
      var resolved = String(user.person_id || (payload && payload.person_id) || '').trim();
      return resolved || localDemoPersonId();
    });
  }

  function showSessionUnavailable() {
    if (global.document.getElementById('starity-session-unavailable')) return;
    var panel = global.document.createElement('div');
    panel.id = 'starity-session-unavailable';
    panel.setAttribute('role', 'alert');
    panel.style.cssText = 'position:fixed;inset:0;z-index:99999;display:grid;place-items:center;background:#f8f7f3;color:#171714;font-family:system-ui,sans-serif;padding:24px';
    var card = global.document.createElement('div');
    card.style.cssText = 'max-width:460px;background:white;border:1px solid #ddd8cc;border-radius:18px;padding:28px;text-align:center;box-shadow:0 18px 50px rgba(0,0,0,.12)';
    var title = global.document.createElement('h2');
    title.textContent = 'We could not check your session';
    var message = global.document.createElement('p');
    message.textContent = 'Your data is safe. Check your connection and retry.';
    var retry = global.document.createElement('button');
    retry.type = 'button';
    retry.textContent = 'Retry';
    retry.style.cssText = 'border:0;border-radius:999px;padding:11px 22px;background:#176b45;color:white;font-weight:700;cursor:pointer';
    retry.onclick = function retrySession() { global.location.reload(); };
    card.append(title, message, retry);
    panel.appendChild(card);
    global.document.body.appendChild(panel);
  }

  function showDataUnavailable(customMessage) {
    showSessionUnavailable();
    var panel = global.document.getElementById('starity-session-unavailable');
    if (!panel) return;
    var title = panel.querySelector('h2');
    var message = panel.querySelector('p');
    if (title) title.textContent = 'We could not load your career data';
    if (message) message.textContent = customMessage || 'Your saved data is safe. Check your connection and retry.';
  }


  /* ── Loading ──────────────────────────────────────────────────────────
     The product pages paint their whole layout immediately and then fill it
     from three or four separate calls, one of which waits on a model. Until
     it lands, a finished-looking page is on screen reporting "Not scored"
     against every figure and an em dash against every paragraph, which reads
     as an answer rather than as work in progress.

     So the page is covered until its render has actually run. Raised from a
     line directly after <body> so it is painted before the layout behind it,
     and taken down on every exit the render has, including the ones that
     bail early. One implementation here rather than three in the pages:
     they share a palette and they share this problem. */
  var LOADER_ID = 'starity-loading';
  var LOADER_STYLE_ID = 'starity-loading-style';
  // Nothing should be able to leave this covering the page. If the render
  // throws before its wrapper is reached, this is what uncovers it.
  var LOADER_CEILING_MS = 25000;
  var loaderTimer = null;

  function loaderStyles() {
    if (global.document.getElementById(LOADER_STYLE_ID)) return;
    var style = global.document.createElement('style');
    style.id = LOADER_STYLE_ID;
    style.textContent =
      '@keyframes starity-spin{to{transform:rotate(360deg)}}' +
      '#' + LOADER_ID + '{position:fixed;inset:0;z-index:99998;display:grid;' +
      'place-items:center;background:#FAFAF8;transition:opacity .18s ease}' +
      '#' + LOADER_ID + ' div{display:grid;justify-items:center;gap:14px}' +
      '#' + LOADER_ID + ' span{width:30px;height:30px;border-radius:50%;' +
      'border:2.5px solid #E8E4DE;border-top-color:#7D1739;' +
      'animation:starity-spin .7s linear infinite}' +
      '#' + LOADER_ID + ' p{margin:0;color:#5A5653;' +
      'font:13.5px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}' +
      '@media (prefers-reduced-motion:reduce){#' + LOADER_ID + ' span{' +
      'animation:none;border-top-color:#E8E4DE;border-right-color:#7D1739}}';
    (global.document.head || global.document.documentElement).appendChild(style);
  }

  function showLoading(message) {
    if (!global.document.body) return;
    loaderStyles();
    var existing = global.document.getElementById(LOADER_ID);
    if (existing) {
      var current = existing.querySelector('p');
      if (current && message) current.textContent = message;
      return;
    }
    var panel = global.document.createElement('div');
    panel.id = LOADER_ID;
    panel.setAttribute('role', 'status');
    panel.setAttribute('aria-live', 'polite');
    var inner = global.document.createElement('div');
    var spinner = global.document.createElement('span');
    spinner.setAttribute('aria-hidden', 'true');
    var text = global.document.createElement('p');
    text.textContent = message || 'Loading...';
    inner.appendChild(spinner);
    inner.appendChild(text);
    panel.appendChild(inner);
    global.document.body.appendChild(panel);
    global.document.body.setAttribute('aria-busy', 'true');
    if (typeof global.setTimeout === 'function') {
      loaderTimer = global.setTimeout(hideLoading, LOADER_CEILING_MS);
    }
  }

  function hideLoading() {
    if (loaderTimer !== null && typeof global.clearTimeout === 'function') {
      global.clearTimeout(loaderTimer);
      loaderTimer = null;
    }
    if (global.document.body) global.document.body.removeAttribute('aria-busy');
    var panel = global.document.getElementById(LOADER_ID);
    if (!panel) return;
    // Drop the id first: a second render starting during the fade must build
    // its own overlay rather than adopt the one on its way out.
    panel.removeAttribute('id');
    panel.style.opacity = '0';
    var remove = function () {
      if (panel.parentNode) panel.parentNode.removeChild(panel);
    };
    if (typeof global.setTimeout === 'function') global.setTimeout(remove, 200);
    else remove();
  }

  function withLoading(message, run) {
    showLoading(message);
    var uncovered = false;
    var done = function () {
      if (uncovered) return;
      uncovered = true;
      hideLoading();
    };
    var result;
    try {
      result = run();
    } catch (error) {
      done();
      throw error;
    }
    if (result && typeof result.then === 'function') {
      return result.then(
        function (value) { done(); return value; },
        function (error) { done(); throw error; }
      );
    }
    done();
    return result;
  }

  /* ── Plan gating ──────────────────────────────────────────────────────
     A locked section keeps its heading and blurs its content behind a lock,
     so a customer can see what the plan buys rather than a page that simply
     lacks the section.

     The server has already withheld the underlying data; this is the visible
     half. Both are needed - hiding alone leaves the analysis in the network
     tab, and withholding alone leaves an unexplained empty panel. */
  var PLAN_LABELS = {
    free: 'Free', starter: 'Starter', premium: 'Premium', pro: 'Pro'
  };

  function lockPill(feature, unlocksAt, unavailable) {
    var pill = global.document.createElement('span');
    pill.className = 'plan-lock-inline';
    if (unavailable) {
      /* Never tell a paying customer to upgrade because a lookup failed. */
      pill.innerHTML =
        '<span class="plan-lock-badge" aria-hidden="true">&#9888;</span>' +
        '<span class="plan-lock-copy">We could not confirm your plan.' +
        ' <button type="button" class="plan-lock-cta" ' +
        'onclick="location.reload()">Retry</button></span>';
      return pill;
    }
    var planName = PLAN_LABELS[unlocksAt] || 'a paid plan';
    pill.innerHTML =
      '<span class="plan-lock-badge" aria-hidden="true">&#128274;</span>' +
      '<span class="plan-lock-copy">Available on <b>' + planName + '</b>' +
      '<a class="plan-lock-cta" href="pricing.html">Upgrade</a></span>';
    return pill;
  }

  function lockOverlay(feature, unlocksAt, unavailable) {
    var wrap = global.document.createElement('div');
    wrap.className = 'plan-lock';
    wrap.appendChild(lockPill(feature, unlocksAt, unavailable));
    return wrap;
  }

  /* The pill for a page that says in its own words why a section is empty
     (the resume page's "Skills are not on your plan") and only needs the
     price and the link beside it, without blurring the explanation. */
  function planLockPill(feature, status) {
    if (status && status.unavailable) return lockPill(feature, null, true);
    var upgrade = (status && status.upgrade) || {};
    return lockPill(feature, upgrade[feature], false);
  }

  function applyPlanGate(status) {
    var doc = global.document;
    var features = (status && status.features) || {};
    var upgrade = (status && status.upgrade) || {};
    var unavailable = Boolean(status && status.unavailable);
    var sections = doc.querySelectorAll('[data-feature]');
    Array.prototype.forEach.call(sections, function (section) {
      var feature = section.getAttribute('data-feature');
      var allowed = features[feature] === true;
      var body = section.querySelector('[data-feature-body]') || section;
      section.classList.toggle('is-locked', !allowed);
      var existing = section.querySelector(':scope > .plan-lock');
      if (existing) existing.remove();
      body.classList.toggle('plan-locked-body', !allowed);
      if (allowed) {
        body.removeAttribute('aria-hidden');
        return;
      }
      /* Blurred content is decorative once locked: keep it out of the
         accessibility tree and out of tab order. */
      body.setAttribute('aria-hidden', 'true');
      section.appendChild(lockOverlay(feature, upgrade[feature], unavailable));
    });
  }

  function planStatus(personId) {
    if (!personId) return Promise.resolve(null);
    return serviceRequest(
      'brain', '/billing/status/' + encodeURIComponent(personId)
    ).then(function (response) {
      if (!response.ok) throw new Error('billing status ' + response.status);
      return response.json();
    }).catch(function () {
      return {unavailable: true, features: {}, upgrade: {}};
    });
  }

  /* ── Work history ────────────────────────────────────────────────────────
     Which of a profile's work entries are positions. The graph keeps one row
     per project a resume lists as well as per job, and serves the grouping as
     `positions` (career_dna_service/work_history.py owns the rule). This is
     the same rule, for a profile served before the API carried it and for the
     pages' local/demo data: a row labelled by the extractor (entry_kind) is
     what it says; an unlabelled row reads as employment, and two entries at
     one employer where one sits entirely inside the other are one position,
     with the entry the resume listed first leading. Nothing is dropped - a
     project nests under the position it was delivered in, and one with no
     position to nest under stands on its own. */
  var OPEN_ENDED = {present: 1, current: 1, now: 1, ongoing: 1};

  function roleKind(role) {
    var kind = String((role && role.entry_kind) || '').trim().toLowerCase();
    return kind === 'engagement' || kind === 'project' ? kind : 'employment';
  }

  function legacyUnlabelledRole(role) {
    if (!role || typeof role !== 'object') return true;
    if (role.entry_kind_inferred === true) return true;
    if (!Object.prototype.hasOwnProperty.call(role, 'entry_kind')) return true;
    return role.entry_kind === null || String(role.entry_kind).trim() === '';
  }

  function employerKey(role) {
    var keys = ['employer', 'company', 'employer_canonical', 'employer_raw'];
    for (var i = 0; i < keys.length; i += 1) {
      var value = role[keys[i]];
      if (typeof value === 'string' && value.trim()) return value.trim().toLowerCase();
    }
    return '';
  }

  /* A date as a day count; a bare year or month is its first day. Days, not
     months: 2019-01-01 to 2024-12-31 is six years, and counting in months
     read it as 5.9 - the last month of every dated tenure went missing. */
  function dayIndex(raw) {
    var match = String(raw || '').trim().match(/^(\d{4})(?:-(\d{1,2}))?(?:-(\d{1,2}))?/);
    if (!match) return null;
    var year = parseInt(match[1], 10);
    var month = match[2] ? parseInt(match[2], 10) : 1;
    var day = match[3] ? parseInt(match[3], 10) : 1;
    var stamp = Date.UTC(year, month - 1, day);
    /* Date.UTC rolls an impossible day into the next month; keep the month
       the record named. */
    if (new Date(stamp).getUTCMonth() !== month - 1) stamp = Date.UTC(year, month - 1, 1);
    return Number.isFinite(stamp) ? Math.floor(stamp / 86400000) : null;
  }

  function rolePeriod(role) {
    var start = dayIndex(role.start_date_raw || role.start_date);
    var endRaw = role.end_date_raw || role.end_date;
    var end = dayIndex(endRaw);
    /* A dated end is the stronger evidence: a row that says both is_current
       and "2024-12" ended in 2024, and letting the flag win stretched every
       such tenure to today. */
    if (end !== null) return {start: start, end: end};
    if (role.is_current || OPEN_ENDED[String(endRaw || '').trim().toLowerCase()]) {
      return {start: start, end: Infinity};
    }
    /* An entry with a start and no end happened at its start. */
    return {start: start, end: start};
  }

  function periodWithin(outer, inner) {
    if (outer.start === null || inner.start === null) return false;
    return outer.start <= inner.start && inner.end <= outer.end;
  }

  function periodsOverlap(a, b) {
    if (a.start === null || b.start === null) return true;
    return a.start <= b.end && b.start <= a.end;
  }

  function sequenceOf(role, index) {
    var number = Number(role.sequence);
    return Number.isFinite(number) ? number : 1e9 + index;
  }

  function groupRoles(rows) {
    var ordered = rows.map(function (role, index) {
      return {role: role, index: index, order: sequenceOf(role, index)};
    }).sort(function (a, b) { return a.order - b.order; });
    var positions = [];
    var standalone = [];

    /* Explicit employment labels are authoritative. Build those positions
       before attaching projects, because many resumes print PROJECTS first. */
    ordered.forEach(function (item) {
      var role = item.role;
      if (roleKind(role) !== 'employment' || legacyUnlabelledRole(role)) return;
      positions.push({
        lead: role,
        engagements: [],
        period: rolePeriod(role),
        key: employerKey(role)
      });
    });

    /* Only unlabeled legacy rows use the containment compatibility rule.
       Explicit overlapping jobs remain separate positions. */
    ordered.forEach(function (item) {
      var role = item.role;
      if (roleKind(role) !== 'employment' || !legacyUnlabelledRole(role)) return;
      var key = employerKey(role);
      var period = rolePeriod(role);
      var same = key ? positions.filter(function (p) { return p.key === key; }) : [];
      var host = same.filter(function (p) {
        return periodWithin(p.period, period) || periodWithin(period, p.period);
      })[0] || null;
      if (host) host.engagements.push(role);
      else positions.push({lead: role, engagements: [], period: period, key: key});
    });

    /* Labelled projects and engagements attach after every possible host is
       known, so source-section order cannot turn them into standalone work. */
    ordered.forEach(function (item) {
      var role = item.role;
      if (roleKind(role) === 'employment') return;
      var key = employerKey(role);
      var period = rolePeriod(role);
      var same = key ? positions.filter(function (p) { return p.key === key; }) : [];
      var host = same.filter(function (p) {
        return periodsOverlap(p.period, period);
      })[0] || same[same.length - 1] || null;
      if (host) host.engagements.push(role);
      else standalone.push(role);
    });
    positions.forEach(function (position) {
      position.engagements.sort(function (a, b) {
        return sequenceOf(a, rows.indexOf(a)) - sequenceOf(b, rows.indexOf(b));
      });
    });
    positions.sort(function (a, b) {
      var current = (b.lead.is_current ? 1 : 0) - (a.lead.is_current ? 1 : 0);
      if (current) return current;
      if (a.period.start === null || b.period.start === null) {
        return (a.period.start === null ? 1 : 0) - (b.period.start === null ? 1 : 0);
      }
      return b.period.start - a.period.start;
    });
    return {positions: positions, standalone: standalone};
  }

  /* Accepts a profile payload or a bare list of rows. */
  /* ── Identity ────────────────────────────────────────────────────────────
     Who the pages say this person is. The graph's identity carries the name
     the resume gave, or one typed into Edit Profile; Brain's identity and the
     local demo record fill in behind it. Before this, every page read the
     name from Brain, which never had one, and fell through to the login. */
  function personIdentity(graphProfile, brainProfile, localRecord) {
    var graph = (graphProfile && graphProfile.identity) || {};
    var brain = (brainProfile && brainProfile.identity) || {};
    var local = localRecord || {};
    function first() {
      for (var i = 0; i < arguments.length; i++) {
        var value = arguments[i];
        if (Array.isArray(value) ? value.length > 0
            : value !== undefined && value !== null && value !== '') return value;
      }
      return '';
    }
    var salary = Number(first(graph.current_salary, brain.current_salary, local.salary_target));
    // Brain's identity carries fields no page here resolves - target_title,
    // linkedin - so it is the base rather than a list to copy from: an
    // enumerated set silently dropped whatever it forgot.
    return Object.assign({}, brain, {
      name: first(graph.name, brain.name, local.name),
      name_source: graph.name_source || '',
      current_title: first(graph.current_title, brain.current_title, local.title),
      current_company: first(graph.current_company, brain.current_company, local.company),
      sector: first(graph.sector, brain.sector, local.sector),
      current_salary: Number.isFinite(salary) && salary > 0 ? salary : 0,
      location: first(graph.location, brain.location, local.locations, local.location),
      email: first(brain.email, local.email),
      phone: first(brain.phone, local.phone),
      experience_years: first(brain.experience_years, local.experience_years)
    });
  }

  function careerPositions(source) {
    var profile = source && !Array.isArray(source) ? source : {};
    var rows = Array.isArray(source) ? source : (profile.roles || profile.work_history || []);
    rows = rows.filter(function (row) { return row && typeof row === 'object'; });
    if (Array.isArray(profile.positions)) {
      return {
        positions: profile.positions.filter(Boolean).map(function (lead) {
          return {
            lead: lead,
            engagements: Array.isArray(lead.engagements) ? lead.engagements : [],
            period: rolePeriod(lead),
            key: employerKey(lead)
          };
        }),
        standalone: (profile.standalone_projects || []).filter(Boolean)
      };
    }
    return groupRoles(rows);
  }

  /* Years the positions cover, overlapping ranges counted once; null when no
     position is dated. A sum double-counts, and the earliest start to today
     counts a gap as tenure. */
  function careerSpanYears(positions, today) {
    var day = today || new Date();
    var now = Math.floor(Date.UTC(day.getFullYear(), day.getMonth(), day.getDate()) / 86400000);
    var intervals = positions.map(function (p) {
      var period = p.period || rolePeriod(p.lead || p);
      if (period.start === null) return null;
      var end = period.end === Infinity ? now : Math.min(period.end, now);
      return end < period.start ? null : [period.start, end];
    }).filter(Boolean).sort(function (a, b) { return a[0] - b[0]; });
    if (!intervals.length) return null;
    var merged = [intervals[0]];
    intervals.slice(1).forEach(function (interval) {
      var last = merged[merged.length - 1];
      if (interval[0] <= last[1] + 1) last[1] = Math.max(last[1], interval[1]);
      else merged.push(interval);
    });
    var days = merged.reduce(function (sum, i) { return sum + (i[1] - i[0]); }, 0);
    return Math.round(days / 365.2425 * 10) / 10;
  }

  /* ── Resume ingest ───────────────────────────────────────────────────────
     Wait for an accepted upload's ingest to finish. One loop for every page:
     signup had this and the resume page had a five-minute copy that treated a
     401 as a dropped packet, aborted on the first no_job, polled an unbound
     URL that could collect another tab's job, and told people to reload when
     a healthy ingest simply ran long. Every difference was a way a working
     upload looked broken. */
  async function awaitResumeIngest(pid, pollOptions) {
    // A 202 means this upload was accepted. One missing read during a rollout or
    // transient store failure is not enough evidence to make a new user upload
    // the same resume again.
    var options = pollOptions || {};
    var now = typeof options.now === 'function'
      ? options.now
      : function() { return Date.now(); };
    var sleep = typeof options.sleep === 'function'
      ? options.sleep
      : function(ms) {
          return new Promise(function(resolve) { setTimeout(resolve, ms); });
        };
    var timeoutMs = Number.isFinite(options.timeoutMs)
      ? Math.max(1, options.timeoutMs)
      : 900000;
    var maxNoJobResponses = Number.isFinite(options.maxNoJobResponses)
      ? Math.max(0, options.maxNoJobResponses)
      : 30;
    var noJobGraceMs = Number.isFinite(options.noJobGraceMs)
      ? Math.max(0, options.noJobGraceMs)
      : 120000;
    var deadline = now() + timeoutMs;
    var delay = Number.isFinite(options.initialDelayMs)
      ? Math.max(0, options.initialDelayMs)
      : 1500;
    var maxDelay = Number.isFinite(options.maxDelayMs)
      ? Math.max(delay, options.maxDelayMs)
      : 6000;
    var consecutiveNoJob = 0;
    var noJobStartedAt = null;
    var lastPollProblem = '';
    var pollPath = typeof options.pollPath === 'string' && options.pollPath
      ? options.pollPath
      : '/career-dna/ingest/resume/status/' + encodeURIComponent(pid);
    // New servers return the exact, qualified poll path. These parameters keep
    // the fallback safe with an older response shape and prevent this upload
    // from accidentally collecting a newer tab's job.
    if (pollPath.indexOf('?') === -1) {
      var pollParams = new URLSearchParams();
      if (Number.isSafeInteger(options.uploadOrder) && options.uploadOrder > 0) {
        pollParams.set('upload_order', String(options.uploadOrder));
      }
      if (Number.isSafeInteger(options.identityEpoch) && options.identityEpoch >= 0) {
        pollParams.set('identity_epoch', String(options.identityEpoch));
      }
      if (pollParams.toString()) pollPath += '?' + pollParams.toString();
    }

    while (now() < deadline) {
      await sleep(delay);
      delay = Math.min(delay * 1.3, maxDelay);

      var res;
      try {
        res = await serviceRequest('careerDna', pollPath);
      } catch (error) {
        lastPollProblem = 'network';
        continue;
      }

      if (!res.ok) {
        var statusCode = Number(res.status) || 0;
        if (statusCode === 401 || statusCode === 403) {
          var authError = new Error(
            'Your session expired while we were reading your resume. Sign in again, then retry.'
          );
          authError.retryable = false;
          throw authError;
        }
        // Timeouts, rate limits, and server failures can recover while the
        // accepted job continues. A 409 is an identity/protocol conflict here,
        // not a transport retry signal, so it must remain actionable.
        if (
          statusCode >= 400 && statusCode < 500 &&
          [408, 425, 429].indexOf(statusCode) === -1
        ) {
          var statusError = new Error(
            'The server could not check this resume upload (HTTP ' +
            statusCode + '). Please retry the upload.'
          );
          if (statusCode === 409 || statusCode === 410) {
            statusError.invalidatesResumeReservation = true;
            statusError.retryable = statusCode === 409;
          } else {
            statusError.retryable = false;
          }
          throw statusError;
        }
        lastPollProblem = 'http';
        continue;
      }

      var job;
      try {
        job = await res.json();
      } catch (error) {
        lastPollProblem = 'response';
        continue;
      }
      if (!job || typeof job.status !== 'string') {
        lastPollProblem = 'response';
        continue;
      }

      lastPollProblem = '';
      if (job.status === 'processing') {
        consecutiveNoJob = 0;
        noJobStartedAt = null;
        continue;
      }
      if (job.status === 'no_job') {
        var observedAt = now();
        if (noJobStartedAt === null) noJobStartedAt = observedAt;
        consecutiveNoJob += 1;
        if (
          consecutiveNoJob <= maxNoJobResponses &&
          observedAt - noJobStartedAt < noJobGraceMs
        ) {
          continue;
        }
        throw new Error('The server lost track of this upload. Please try again.');
      }
      // Every other named state is terminal. The caller owns the strict status
      // allowlist so direct-upload and polled responses follow one state machine.
      return job;
    }

    if (lastPollProblem) {
      throw new Error(
        "We couldn't confirm your resume status because status checks kept failing. " +
        'Check your connection and try again.'
      );
    }
    throw new Error('Your resume is still being read. Please try again in a minute.');
  }

  /* The resume formats the server reads (career_dna_service/ingestion/
     file_parser.py), named once for every page that picks a file. The server
     still reads the bytes, so a file whose name lies is judged by what it is. */
  var RESUME_EXTENSIONS = Object.freeze([
    '.pdf', '.docx', '.doc', '.odt', '.rtf', '.txt', '.md', '.htm', '.html',
    '.jpg', '.jpeg', '.png', '.webp'
  ]);
  var RESUME_FORMATS_LABEL =
    'PDF, Word (.docx or .doc), OpenDocument (.odt), RTF, HTML, text, ' +
    'or a photo (JPG, PNG, WebP)';

  function isSupportedResumeFile(file) {
    var name = String((file && file.name) || '').toLowerCase();
    return RESUME_EXTENSIONS.some(function (suffix) {
      return name.endsWith(suffix);
    });
  }

  /* What an upload attempt's failure should say. fetch's own errors read as
     "Failed to fetch" and "signal is aborted without reason". */
  function uploadFailureMessage(error, fallback) {
    if (error && error.name === 'AbortError') {
      return 'Uploading took too long. Check your connection and retry; a smaller PDF uploads faster.';
    }
    if (error instanceof TypeError) {
      return 'We could not reach the server. Check your connection and retry.';
    }
    return (error && error.message) || fallback;
  }

  global.StarityAPI = Object.freeze({
    base: function base(service) {
      return bases[service] || '';
    },
    headers: headers,
    clearAccessToken: clearAccessToken,
    clearIdentity: clearIdentity,
    clearSession: function clearSession() {
      csrfToken = '';
      csrfHydrated = false;
      csrfRestorePromise = null;
      try {
        global.sessionStorage.removeItem(sessionHintKey);
      } catch (error) {
        // Storage may be disabled by browser privacy settings.
      }
    },
    setCSRFToken: function setCSRFToken(value) {
      csrfToken = String(value || '');
      csrfHydrated = true;
      if (csrfToken) {
        clearAccessToken();
        try {
          global.sessionStorage.setItem(sessionHintKey, '1');
        } catch (error) {
          // Storage may be disabled by browser privacy settings.
        }
      }
    },
    restoreSession: restoreSession,
    logout: function logout() {
      return request(bases.brain + '/auth/logout', {method: 'POST'})
        .then(function sessionEnded(response) {
          if (response.ok) {
            csrfToken = '';
            csrfHydrated = false;
            try {
              global.sessionStorage.removeItem(sessionHintKey);
            } catch (error) {
              // Storage may be disabled by browser privacy settings.
            }
          }
          return response;
        });
    },
    session: session,
    personId: personId,
    showSessionUnavailable: showSessionUnavailable,
    showDataUnavailable: showDataUnavailable,
    showLoading: showLoading,
    hideLoading: hideLoading,
    withLoading: withLoading,
    isLocalDemo: function localDemo() {
      return isLocalDemo;
    },
    signInURL: function signInURL() {
      var signIn = new URL('/product/signup.html', global.location.origin);
      signIn.searchParams.set(
        'return_to',
        global.location.pathname + global.location.search + global.location.hash
      );
      return signIn.pathname + signIn.search;
    },
    brain: function brain(path, options) {
      return serviceRequest('brain', path, options);
    },
    careerDna: function careerDna(path, options) {
      return serviceRequest('careerDna', path, options);
    },
    dna: function dna(path, options) {
      return serviceRequest('careerDna', path, options);
    },
    voice: function voice(path, options) {
      return serviceRequest('voice', path, options);
    },
    uploadPresigned: uploadPresigned,
    request: request,
    planStatus: planStatus,
    applyPlanGate: applyPlanGate,
    planLockPill: planLockPill,
    awaitResumeIngest: awaitResumeIngest,
    resumeFormatsLabel: RESUME_FORMATS_LABEL,
    isSupportedResumeFile: isSupportedResumeFile,
    uploadFailureMessage: uploadFailureMessage,
    careerPositions: careerPositions,
    careerSpanYears: careerSpanYears,
    personIdentity: personIdentity,
  });
}(window));
