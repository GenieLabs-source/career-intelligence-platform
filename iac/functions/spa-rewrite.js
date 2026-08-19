function handler(event) {
  var request = event.request;
  var uri = request.uri;

  // This distribution serves the coach app on coach.starity.co. "/" must open
  // the app's own entry page, never the parent site's landing page — the
  // parent lives on starity.co and ui/landing/ is only a copy of it.
  if (uri === '/') {
    request.uri = '/index.html';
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
