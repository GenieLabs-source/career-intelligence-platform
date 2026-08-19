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

  // Anything else without a file extension falls back to the landing page.
  // This previously pointed at /index.html, which is the older application
  // shell, so every extensionless link landed on the wrong page instead of the
  // site the subdomain is meant to serve.
  var leaf = uri.substring(uri.lastIndexOf('/') + 1);
  if (leaf.indexOf('.') === -1) {
    request.uri = '/landing/index.html';
  }

  return request;
}
