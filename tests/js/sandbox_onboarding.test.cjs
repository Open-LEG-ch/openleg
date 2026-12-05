// SPDX-License-Identifier: AGPL-3.0-or-later
const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

test('sandbox onboarding displays the conditional registration acknowledgement', async () => {
  const source = fs.readFileSync('static/js/sandbox_onboarding.js', 'utf8');
  const message = 'If we can send a confirmation link, you will receive one. Try again later if no email arrives.';
  const result = {};
  const button = {disabled: true};
  let submit;
  const form = {
    dataset: {buildingId: 'sonnwil-new', error: 'Registration failed'},
    elements: {
      fixture: {value: '7', addEventListener() {}},
      address: {value: 'Musterweg 7, Sonnwil'},
      email: {value: 'household@example.org'},
      annual_consumption_kwh: {value: '4200'},
      potential_pv_kwp: {value: '0'},
      share_with_neighbors: {checked: false},
    },
    querySelector: () => button,
    addEventListener: (_event, listener) => { submit = listener; },
  };
  vm.runInNewContext(source, {
    document: {
      getElementById: (id) => id === 'onboarding' ? form : result,
      documentElement: {lang: 'en'},
    },
    fetch: async () => ({
      ok: true,
      json: async () => ({message, verification_email_sent: true}),
    }),
  });

  await submit({preventDefault() {}});
  assert.equal(result.textContent, message);
  assert.equal(button.disabled, false);
});
