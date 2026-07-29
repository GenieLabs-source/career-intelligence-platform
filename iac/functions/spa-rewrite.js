function handler(event) {
  var request = event.request;
  var uri = request.uri;
  var leaf = uri.substring(uri.lastIndexOf('/') + 1);

  if (uri.endsWith('/')) {
    request.uri += 'index.html';
  } else if (leaf.indexOf('.') === -1) {
    request.uri = '/index.html';
  }

  return request;
}
