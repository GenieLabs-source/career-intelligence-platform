/*
 * Shared mobile navigation for the signed-in product pages.
 *
 * Every page in ui/product/ hides its desktop sidebar (.side / .rail) under a
 * media query and, until this existed, put nothing in its place: once someone
 * signed in on a phone there was no way to reach another page and no way to
 * sign out, because the only sign-out control lives inside that hidden
 * sidebar.
 *
 * One asset pair, included by each page, rather than the same markup pasted
 * into eight files (AGENTS.md section 7: no duplication).
 *
 * In <head>, after the page's own <style>:
 *   <link rel="stylesheet" href="starity-mobile-nav.css"/>
 * Immediately before </body>:
 *   <script src="starity-mobile-nav.js" data-starity-mobile-nav
 *           data-breakpoint="900"></script>
 *
 * data-breakpoint is the SAME max-width at which that page hides its sidebar.
 * The pages disagree, so each declares its own and this script watches that
 * width. One hard-coded width would either leave a band where neither the
 * sidebar nor this bar is visible, or show both at once.
 *
 * Destinations and labels come from the desktop sidebars, which are identical
 * across the product pages.
 */
(function setupStarityMobileNav() {
  'use strict';

  var MOBILE_CLASS = 'starity-mnav-mobile';

  var LINKS = [
    // resume.html and analytics.html are reached from the Professional Profile
    // tab strip and are not in any sidebar, so they mark Profile as current --
    // which is what their own sidebars do.
    {href: 'profile.html', label: 'Profile',
     match: ['profile.html', 'resume.html', 'analytics.html']},
    {href: 'coach.html', label: 'Coach', match: ['coach.html']},
    {href: 'roadmap.html', label: 'Roadmap', match: ['roadmap.html']},
    {href: 'settings.html', label: 'Settings', match: ['settings.html']},
    {href: 'feedback.html', label: 'Feedback', match: ['feedback.html']},
    {href: 'pricing.html', label: 'Plans', match: ['pricing.html']}
  ];

  var app = document.querySelector('.app');
  if (!app) return;

  var script = document.currentScript
    || document.querySelector('script[data-starity-mobile-nav]');
  var breakpoint = parseInt(script && script.getAttribute('data-breakpoint'), 10);
  if (!(breakpoint > 0)) breakpoint = 820;

  // The content column is the first child of .app that is not the sidebar.
  // Every product page lays out as .app > aside(.side|.rail) + content.
  var host = null;
  for (var i = 0; i < app.children.length; i += 1) {
    var child = app.children[i];
    if (child.tagName === 'ASIDE') continue;
    if (child.classList.contains('side') || child.classList.contains('rail')) continue;
    host = child;
    break;
  }
  if (host) host.classList.add('starity-mnav-host');

  var path = window.location.pathname;
  var currentFile = decodeURIComponent(
    path.slice(path.lastIndexOf('/') + 1)
  ).toLowerCase();

  var nav = document.createElement('nav');
  nav.className = 'mobile-nav starity-mnav';
  nav.setAttribute('aria-label', 'Primary');

  LINKS.forEach(function addLink(item) {
    var link = document.createElement('a');
    link.href = item.href;
    link.textContent = item.label;
    if (item.match.indexOf(currentFile) !== -1) {
      link.setAttribute('aria-current', 'page');
    }
    nav.appendChild(link);
  });

  var signOut = document.createElement('a');
  signOut.href = '#';
  signOut.className = 'starity-mnav-out';
  signOut.textContent = 'Sign out';
  signOut.addEventListener('click', function endSession(event) {
    event.preventDefault();
    var api = window.StarityAPI;
    if (!api || typeof api.logout !== 'function') {
      window.location.href = '/';
      return;
    }
    api.logout().then(function signedOut(response) {
      if (response && response.ok === false) throw new Error('Sign out failed');
      if (typeof api.clearIdentity === 'function') api.clearIdentity();
      if (typeof api.clearSession === 'function') api.clearSession();
      window.location.href = '/';
    }).catch(function signOutFailed() {
      signOut.textContent = 'Retry';
    });
  });
  nav.appendChild(signOut);
  document.body.appendChild(nav);

  var query = window.matchMedia('(max-width:' + breakpoint + 'px)');
  function applyWidth() {
    document.documentElement.classList.toggle(MOBILE_CLASS, query.matches);
  }
  applyWidth();
  if (typeof query.addEventListener === 'function') {
    query.addEventListener('change', applyWidth);
  } else if (typeof query.addListener === 'function') {
    query.addListener(applyWidth);
  }
})();
