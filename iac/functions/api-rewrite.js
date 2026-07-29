function handler(event) {
  var request = event.request;
  var prefixes = ['/api/brain', '/api/career-dna', '/api/voice'];

  for (var index = 0; index < prefixes.length; index += 1) {
    var prefix = prefixes[index];
    if (request.uri === prefix) {
      request.uri = '/';
      break;
    }
    if (request.uri.indexOf(prefix + '/') === 0) {
      request.uri = request.uri.substring(prefix.length);
      break;
    }
  }

  return request;
}
