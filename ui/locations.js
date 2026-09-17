/* Shared work-location options.
   ────────────────────────────────────────────────────────────────────────
   The onboarding wizard used to carry twenty-five metros inline, so anybody
   working out of Mysuru, Dehradun or Rourkela dead-ended on the question.
   The list lives here so every page that asks "where do you want to work?"
   asks it with the same vocabulary.

   `value` is what reaches the API and the stored profile. The twenty-five
   values the wizard shipped with are reproduced verbatim: changing one would
   orphan the profiles already saved against it. `label` is presentation only
   and may carry the familiar older name in brackets.

   Consumers must treat a missing window.StarityLocations as normal and fall
   back to their own inline list: this file is one more request that can 404
   or be refused by a content policy, and a location question that cannot be
   answered at all is worse than a short one. */
(function configureStarityLocations(global) {
  'use strict';

  var cities = [
    /* Not cities. People who are not tied to one place need to be able to say
       so; "Remote" is deliberately absent because the wizard asks about work
       setup separately and answering it twice means two different things. */
    { label: 'Anywhere in India', value: 'Anywhere in India' },
    { label: 'Open to relocating', value: 'Open to relocating' },

    { label: 'Agra', value: 'Agra' },
    { label: 'Ahmedabad', value: 'Ahmedabad' },
    { label: 'Ajmer', value: 'Ajmer' },
    { label: 'Aligarh', value: 'Aligarh' },
    { label: 'Amravati', value: 'Amravati' },
    { label: 'Amritsar', value: 'Amritsar' },
    { label: 'Aurangabad (Chhatrapati Sambhajinagar)', value: 'Aurangabad' },
    { label: 'Bareilly', value: 'Bareilly' },
    { label: 'Belagavi (Belgaum)', value: 'Belagavi' },
    { label: 'Bengaluru (Bangalore)', value: 'Bengaluru' },
    { label: 'Bhavnagar', value: 'Bhavnagar' },
    { label: 'Bhilai', value: 'Bhilai' },
    { label: 'Bhopal', value: 'Bhopal' },
    { label: 'Bhubaneswar', value: 'Bhubaneswar' },
    { label: 'Bikaner', value: 'Bikaner' },
    { label: 'Chandigarh', value: 'Chandigarh' },
    { label: 'Chennai', value: 'Chennai' },
    { label: 'Coimbatore', value: 'Coimbatore' },
    { label: 'Cuttack', value: 'Cuttack' },
    { label: 'Dehradun', value: 'Dehradun' },
    { label: 'Delhi', value: 'Delhi' },
    { label: 'Dhanbad', value: 'Dhanbad' },
    { label: 'Durgapur', value: 'Durgapur' },
    { label: 'Erode', value: 'Erode' },
    { label: 'Faridabad', value: 'Faridabad' },
    { label: 'Gandhinagar', value: 'Gandhinagar' },
    { label: 'Ghaziabad', value: 'Ghaziabad' },
    { label: 'Goa (Panaji)', value: 'Goa' },
    { label: 'Gorakhpur', value: 'Gorakhpur' },
    { label: 'Greater Noida', value: 'Greater Noida' },
    { label: 'Gurugram (Gurgaon)', value: 'Gurugram' },
    { label: 'Guwahati', value: 'Guwahati' },
    { label: 'Gwalior', value: 'Gwalior' },
    { label: 'Haridwar', value: 'Haridwar' },
    { label: 'Hubballi-Dharwad', value: 'Hubballi-Dharwad' },
    { label: 'Hyderabad', value: 'Hyderabad' },
    { label: 'Imphal', value: 'Imphal' },
    { label: 'Indore', value: 'Indore' },
    { label: 'Jabalpur', value: 'Jabalpur' },
    { label: 'Jaipur', value: 'Jaipur' },
    { label: 'Jalandhar', value: 'Jalandhar' },
    { label: 'Jammu', value: 'Jammu' },
    { label: 'Jamshedpur', value: 'Jamshedpur' },
    { label: 'Jodhpur', value: 'Jodhpur' },
    { label: 'Kakinada', value: 'Kakinada' },
    { label: 'Kalyan-Dombivli', value: 'Kalyan-Dombivli' },
    { label: 'Kannur', value: 'Kannur' },
    { label: 'Kanpur', value: 'Kanpur' },
    { label: 'Kochi', value: 'Kochi' },
    { label: 'Kohima', value: 'Kohima' },
    { label: 'Kolhapur', value: 'Kolhapur' },
    { label: 'Kolkata', value: 'Kolkata' },
    { label: 'Kollam', value: 'Kollam' },
    { label: 'Kota', value: 'Kota' },
    { label: 'Kozhikode (Calicut)', value: 'Kozhikode' },
    { label: 'Kurnool', value: 'Kurnool' },
    { label: 'Lucknow', value: 'Lucknow' },
    { label: 'Ludhiana', value: 'Ludhiana' },
    { label: 'Madurai', value: 'Madurai' },
    { label: 'Mangaluru (Mangalore)', value: 'Mangaluru' },
    { label: 'Meerut', value: 'Meerut' },
    { label: 'Mohali', value: 'Mohali' },
    { label: 'Moradabad', value: 'Moradabad' },
    { label: 'Mumbai', value: 'Mumbai' },
    { label: 'Mysuru (Mysore)', value: 'Mysuru' },
    { label: 'Nagpur', value: 'Nagpur' },
    { label: 'Nanded', value: 'Nanded' },
    { label: 'Nashik', value: 'Nashik' },
    { label: 'Navi Mumbai', value: 'Navi Mumbai' },
    { label: 'Nellore', value: 'Nellore' },
    { label: 'Noida', value: 'Noida' },
    { label: 'Patna', value: 'Patna' },
    { label: 'Prayagraj (Allahabad)', value: 'Prayagraj' },
    { label: 'Puducherry', value: 'Puducherry' },
    { label: 'Pune', value: 'Pune' },
    { label: 'Raipur', value: 'Raipur' },
    { label: 'Rajahmundry', value: 'Rajahmundry' },
    { label: 'Rajkot', value: 'Rajkot' },
    { label: 'Ranchi', value: 'Ranchi' },
    { label: 'Rourkela', value: 'Rourkela' },
    { label: 'Salem', value: 'Salem' },
    { label: 'Sangli', value: 'Sangli' },
    { label: 'Shillong', value: 'Shillong' },
    { label: 'Shimla', value: 'Shimla' },
    { label: 'Siliguri', value: 'Siliguri' },
    { label: 'Solapur', value: 'Solapur' },
    { label: 'Srinagar', value: 'Srinagar' },
    { label: 'Surat', value: 'Surat' },
    { label: 'Thane', value: 'Thane' },
    { label: 'Thanjavur', value: 'Thanjavur' },
    { label: 'Thiruvananthapuram', value: 'Thiruvananthapuram' },
    { label: 'Thrissur', value: 'Thrissur' },
    { label: 'Tiruchirappalli (Trichy)', value: 'Tiruchirappalli' },
    { label: 'Tirunelveli', value: 'Tirunelveli' },
    { label: 'Tirupati', value: 'Tirupati' },
    { label: 'Tiruppur', value: 'Tiruppur' },
    { label: 'Udaipur', value: 'Udaipur' },
    { label: 'Ujjain', value: 'Ujjain' },
    { label: 'Vadodara', value: 'Vadodara' },
    { label: 'Varanasi', value: 'Varanasi' },
    { label: 'Vellore', value: 'Vellore' },
    { label: 'Vijayawada', value: 'Vijayawada' },
    { label: 'Visakhapatnam', value: 'Visakhapatnam' },
    { label: 'Warangal', value: 'Warangal' }
  ];

  global.StarityLocations = Object.freeze({
    cities: Object.freeze(cities.map(function freezeOption(option) {
      return Object.freeze(option);
    }))
  });
}(window));
