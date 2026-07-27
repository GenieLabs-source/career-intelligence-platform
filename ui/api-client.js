(function exposeLegacyAPIName(global) {
  'use strict';

  if (!global.StarityAPI) {
    throw new Error('starity-api.js must load before api-client.js');
  }
  global.JobGenieAPI = global.StarityAPI;
})(globalThis);
