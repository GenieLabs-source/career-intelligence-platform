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

  var identityKeys = new Set([
    'gc_account',
    'gc_uid',
    'pay_uid',
    'starity_access_token',
    'starity_career_dna',
    'starity_person_id',
    'starity_phase1_summary',
    'starity_user',
  ]);

  function clearIdentity() {
    [global.localStorage, global.sessionStorage].forEach(function clearStore(store) {
      var keys = [];
      for (var index = 0; index < store.length; index += 1) {
        var key = store.key(index);
        if (key && (key.indexOf('jg_') === 0 || identityKeys.has(key))) {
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

  function request(url, options) {
    if (!isTrustedRequestURL(url)) {
      return Promise.reject(new TypeError('Blocked untrusted API endpoint'));
    }
    var requestOptions = Object.assign({}, options || {});
    requestOptions.headers = headers(requestOptions.headers, url);
    return global.fetch(url, requestOptions);
  }

  global.StarityAPI = Object.freeze({
    base: function base(service) {
      return bases[service] || '';
    },
    headers: headers,
    clearIdentity: clearIdentity,
    isLocalDemo: function localDemo() {
      return isLocalDemo;
    },
    request: request,
  });
}(window));
