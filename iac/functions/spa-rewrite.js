function handler(event) {
  var request = event.request;
  var uri = request.uri;

  // coach.starity.co opens this app's own landing page. ui/landing/index.html
  // is maintained in this repository; the similarly designed page on
  // starity.co is a separate, older deployment of the same design.
  if (uri === '/' || uri === '/landing') {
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
