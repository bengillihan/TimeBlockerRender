const test = require('node:test');
const assert = require('node:assert');
const P = require('../../static/js/plan-sync.js');

test('only changed slots are sent, with their base value', () => {
  const base = { '09:00': { task_id: 1, notes: 'a', completed: false }, '09:15': null };
  const cur = { '09:00': { task_id: '1', notes: 'a', completed: false }, '09:15': { task_id: '', notes: '', completed: false },
                '09:30': { task_id: '2', notes: 'new', completed: false } };
  const d = P.diffBlocks(base, cur);
  assert.deepStrictEqual(d.map(x => x.start_time), ['09:30']);          // unchanged slots are never sent
  assert.strictEqual(d[0].base, null);
});

test('clearing a slot is a change with a base; blank equals null', () => {
  const d = P.diffBlocks({ '09:00': { task_id: 1, notes: 'a', completed: false } }, { '09:00': { task_id: '', notes: '', completed: false } });
  assert.strictEqual(d.length, 1); assert.strictEqual(d[0].task_id, null); assert.strictEqual(d[0].base.notes, 'a');
  assert.ok(P.sameState(null, { task_id: '', notes: '  ', completed: false }));
});

test('a 200-character note is preserved untruncated by the client', () => {
  const note = 'x'.repeat(200);
  const d = P.diffBlocks({}, { '10:00': { task_id: 3, notes: note, completed: false } });
  assert.strictEqual(d[0].notes.length, 200);
});

test('fields: only changed ones, priorities compared ignoring blanks', () => {
  const r = P.diffFields({ brain_dump: 'a', pto_hours: 0, productivity_rating: null, priorities: [{ content: 'p', completed: false }] },
                         { brain_dump: 'b', pto_hours: '0', productivity_rating: '0', priorities: [{ content: 'p', completed: false }, { content: ' ', completed: false }] });
  assert.deepStrictEqual(Object.keys(r.fields), ['brain_dump']); assert.strictEqual(r.base.brain_dump, 'a');
});
