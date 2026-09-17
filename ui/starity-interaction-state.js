/* Shared "was my turn saved?" state, for every page that sends a turn.
   ────────────────────────────────────────────────────────────────────────
   The services report whether a turn was persisted with `interaction_stored`,
   but only on the paths that know: a bodyless 502 from the CDN carries no body
   at all, and a body that fails to parse carries nothing either. Boolean()
   collapses "we were not told" into false, which is how the product came to
   tell people their message was lost when the server had in fact written it
   before doing any model work.

   So the flag is tri-state here. null means UNKNOWN and must never be worded
   as a loss. Only a body that actually said `interaction_stored: false` earns
   the sentence that says the turn was not saved.

   Two response shapes exist and both are read by one parser: the 402 quota
   body is flat ({error, metric, limit, plan, upgrade, interaction_stored,
   retryable}) and the 409/502/503 bodies nest the same fields under `detail`.

   Consumers must treat a missing window.StarityInteractionState as normal and
   degrade to "unknown" wording: this file is one more request that can 404 or
   be refused by a content policy, and a failure handler that throws is worse
   than one that is vague. It is deliberately small enough that the fallback is
   a few honest lines rather than a second copy of this logic. */
(function configureStarityInteractionState(global) {
  'use strict';

  /* Metered allowances, as brain_api/entitlements/limits.py names them. The
     token is an internal name; nobody should ever be shown "chat_daily". */
  var METRIC_LABELS = {
    chat_daily: 'daily coaching messages',
    roadmaps_total: 'roadmaps',
    voice_minutes_monthly: 'monthly voice minutes',
    whatsapp: 'WhatsApp follow-ups'
  };

  var DEFAULT_TAILS = {
    retry: "Retry when you're ready.",
    terminal: "Retrying won't change this."
  };

  function firstBoolean(values) {
    for (var i = 0; i < values.length; i++) {
      if (typeof values[i] === 'boolean') return values[i];
    }
    return null;
  }

  /* Sticky towards "stored": once any response in an attempt has told us the
     turn is safe, a later failure that says nothing — or says no — must not
     regress the wording. */
  function merge(previous, next) {
    if (previous === true || next === true) return true;
    if (previous === false || next === false) return false;
    return null;
  }

  function text(value) {
    if (typeof value === 'string') return value.trim();
    if (typeof value === 'number') return String(value);
    return '';
  }

  function has(source, key) {
    return Boolean(source)
      && Object.prototype.hasOwnProperty.call(source, key)
      && source[key] !== undefined;
  }

  function pick(structured, flat, key) {
    if (has(structured, key)) return structured[key];
    if (has(flat, key)) return flat[key];
    return undefined;
  }

  function humanizeMetric(metric) {
    var token = text(metric);
    if (!token) return '';
    if (Object.prototype.hasOwnProperty.call(METRIC_LABELS, token)) {
      return METRIC_LABELS[token];
    }
    // No raw snake_case token ever reaches a customer.
    return token.split('_').join(' ').trim();
  }

  /* Normalizes either response shape into one state object. `payload` may be
     null (an unparseable or absent body), which yields unknown everywhere. */
  function readFailure(payload) {
    var body = payload && typeof payload === 'object' ? payload : null;
    var detail = body ? body.detail : null;
    var structured = detail && typeof detail === 'object' ? detail : null;
    var limit = pick(structured, body, 'limit');
    var state = {
      code: text(pick(structured, body, 'error')),
      plan: text(pick(structured, body, 'plan')),
      metric: text(pick(structured, body, 'metric')),
      limit: limit === undefined || limit === null ? '' : text(limit) || String(limit),
      upgrade: Boolean(pick(structured, body, 'upgrade')),
      message: typeof detail === 'string'
        ? detail.trim()
        : (text(pick(structured, body, 'message'))
          || text(pick(structured, body, 'reason'))),
      /* Absence of the key means "unknown", not "false". */
      interactionStored: firstBoolean([
        structured ? structured.interaction_stored : undefined,
        body ? body.interaction_stored : undefined
      ]),
      /* retryable === false is a promise from the server that the identical
         request will be re-evaluated identically — a retry provably cannot
         work, so the page must show the real reason instead. */
      retryable: firstBoolean([
        structured ? structured.retryable : undefined,
        body ? body.retryable : undefined
      ])
    };
    state.metricLabel = humanizeMetric(state.metric);
    return state;
  }

  function quotaSentence(state) {
    if (!state || state.code !== 'quota_exceeded') return '';
    var allowance = state.metricLabel || 'included credits';
    return 'You have used '
      + (state.limit ? 'all ' + state.limit + ' ' + allowance : 'the ' + allowance)
      + ' included in your ' + (state.plan ? state.plan + ' plan' : 'plan') + '.';
  }

  /* The customer-facing reason: the server's own sentence when it sent one,
     the translated quota sentence when it sent a quota rejection, and a plain
     fallback otherwise. Never the code, never the metric token. */
  function failureReason(state, fallback) {
    if (!state) return text(fallback);
    return state.message || quotaSentence(state) || text(fallback);
  }

  function isTerminal(state) {
    return Boolean(state && state.retryable === false);
  }

  function storageSentence(stored, phrases) {
    var wording = phrases || {};
    if (stored === true) return text(wording.saved);
    if (stored === false) return text(wording.lost);
    return text(wording.unknown);
  }

  /* One failure line: what happened to the turn, why, and whether retrying is
     worth the person's time. The storage sentence is dropped when the server's
     own reason already speaks to it, so a stored-but-failed turn does not read
     as the same fact stated twice. */
  function failureMessage(options) {
    var settings = options || {};
    var stored = settings.stored === true || settings.stored === false
      ? settings.stored : null;
    var reason = text(settings.reason);
    var parts = [];
    var sentence = storageSentence(stored, settings.phrases);
    if (sentence && !(stored !== false && reason.toLowerCase().indexOf('saved') !== -1)) {
      parts.push(sentence);
    }
    if (reason) parts.push(reason);
    var tails = settings.tails || DEFAULT_TAILS;
    var tail = settings.terminal
      ? text(tails.terminal) || DEFAULT_TAILS.terminal
      : text(tails.retry) || DEFAULT_TAILS.retry;
    if (tail) parts.push(tail);
    return parts.join(' ');
  }

  global.StarityInteractionState = Object.freeze({
    firstBoolean: firstBoolean,
    merge: merge,
    humanizeMetric: humanizeMetric,
    readFailure: readFailure,
    quotaSentence: quotaSentence,
    failureReason: failureReason,
    isTerminal: isTerminal,
    storageSentence: storageSentence,
    failureMessage: failureMessage
  });
}(window));
