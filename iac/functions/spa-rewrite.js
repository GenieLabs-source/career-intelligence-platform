function handler(event) {
  var request = event.request;
  var uri = request.uri;

  // "/" serves the application shell. The marketing site lives on its own
  // domain (starity.co); ui/landing/ is only a copy and must not take over
  // the root of coach.starity.co.
  if (uri === '/') {
    request.uri = '/index.html';
    return request;
  }

  // "/landing" without a trailing slash would otherwise fall through to the
  // client-side-routing rule below and serve the app shell instead.
  if (uri === '/landing') {
    request.uri = '/landing/index.html';
    return request;
  }

  // Directory requests resolve to their own index.html.
  if (uri.endsWith('/')) {
    request.uri = uri + 'index.html';
    return request;
  }

  // Extensionless paths fall back to the app shell so client-side routes work.
  var leaf = uri.substring(uri.lastIndexOf('/') + 1);
  if (leaf.indexOf('.') === -1) {
    request.uri = '/index.html';
  }

  return request;
}
