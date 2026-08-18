function handler(event) {
  var request = event.request;
  var uri = request.uri;

  // The marketing site is the front door. Both "/" and "/landing" resolve to
  // it; "/landing/" is handled by the directory rule below.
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
