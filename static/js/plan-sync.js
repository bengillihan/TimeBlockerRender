/* Safe saving for the daily planner.
 *
 * The page remembers the server revision and the value each slot/field had when it was loaded
 * (the "base"). A save sends only what the user changed, together with those base values.
 * The server refuses (409) if the same slot/field was changed elsewhere in the meantime
 * (another tab, device, or an import); the user's unsaved edits stay on screen and a panel
 * shows what differs. Nothing here ever sends the whole day to be overwritten.
 */
(function (root) {
    'use strict';

    const FIELDS = ['brain_dump', 'productivity_rating', 'pto_hours', 'priorities'];

    // ---- pure helpers (unit-tested in node) -------------------------------------------------
    function blank(s) { return !s || ((s.task_id === null || s.task_id === undefined || s.task_id === '') && !s.notes); }
    function normState(s) {
        if (!s) return null;
        const t = (s.task_id === '' || s.task_id === undefined || s.task_id === null) ? null : Number(s.task_id);
        const n = (s.notes || '').trim();
        const c = !!s.completed;
        return (t === null && !n) ? null : { task_id: t, notes: n, completed: c };
    }
    function sameState(a, b) {
        a = normState(a); b = normState(b);
        if (a === null || b === null) return a === b;
        return a.task_id === b.task_id && a.notes === b.notes && a.completed === b.completed;
    }
    function normField(name, v) {
        if (name === 'brain_dump') return v || '';
        if (name === 'productivity_rating') { const n = parseInt(v, 10); return n > 0 ? n : null; }
        if (name === 'pto_hours') return parseFloat(v) || 0;
        if (name === 'priorities') return (v || []).filter(p => (p.content || '').trim())
            .map(p => ({ content: p.content.trim(), completed: !!p.completed }));
        return v;
    }
    function sameField(name, a, b) { return JSON.stringify(normField(name, a)) === JSON.stringify(normField(name, b)); }

    /** current/base: {HH:MM: state|null}. Returns the block_changes array. */
    function diffBlocks(base, current) {
        const out = [];
        Object.keys(current).forEach(k => {
            const cur = normState(current[k]);
            const b = normState(base[k]);
            if (!sameState(cur, b)) {
                out.push({ start_time: k, task_id: cur ? cur.task_id : null, notes: cur ? cur.notes : '',
                           completed: cur ? cur.completed : false, base: b });
            }
        });
        return out;
    }
    function diffFields(baseFields, currentFields) {
        const fields = {}, base = {};
        FIELDS.forEach(f => {
            if (f in currentFields && !sameField(f, baseFields[f], currentFields[f])) {
                fields[f] = normField(f, currentFields[f]); base[f] = normField(f, baseFields[f]);
            }
        });
        return { fields, base };
    }

    const PlanSyncCore = { normState, sameState, diffBlocks, diffFields, normField, sameField };
    if (typeof module !== 'undefined' && module.exports) { module.exports = PlanSyncCore; }
    if (typeof document === 'undefined') { return; }

    // ---- browser wiring -----------------------------------------------------------------------
    const initEl = document.getElementById('plan-init');
    if (!initEl) { root.PlanSync = PlanSyncCore; return; }
    const init = JSON.parse(initEl.textContent);
    const state = {
        revision: init.revision || 0,
        blocks: init.blocks || {},        // base values per slot
        fields: init.fields || {},        // base values per field
        saving: false, queued: false, conflict: null,
    };

    function blockEls() { return [...document.querySelectorAll('.time-block:not(.flexible-time-block)')]; }

    function readBlock(el) {
        const select = el.querySelector('.task-select');
        if (!select || select.value === 'new') return undefined;   // mid-edit "new task" picker: not a value
        const cb = el.querySelector('.time-block-checkbox');
        const key = el.dataset.time;
        return { task_id: select.value || null, notes: el.querySelector('.task-notes')?.value || '',
                 completed: cb ? cb.checked : !!(state.blocks[key] && state.blocks[key].completed) };
    }
    function readBlocks() {
        const out = {};
        blockEls().forEach(el => { const s = readBlock(el); if (s !== undefined) out[el.dataset.time] = s; });
        return out;
    }
    function readFields() {
        const r = document.querySelector('input[name="rating"]:checked');
        const f = {
            brain_dump: document.getElementById('brainDump')?.value || '',
            productivity_rating: r ? r.value : null,
            pto_hours: document.getElementById('ptoHours')?.value || 0,
            priorities: [...document.querySelectorAll('.priority-input')].map(i => ({
                content: i.value, completed: i.classList.contains('completed') })),
        };
        return f;
    }

    function writeBlock(el, s) {
        s = normState(s);
        const select = el.querySelector('.task-select');
        const notes = el.querySelector('.task-notes');
        if (select) { select.value = s ? String(s.task_id ?? '') : ''; }
        if (notes) { notes.value = s ? s.notes : ''; notes.style.display = (s && (s.task_id || s.notes)) ? 'inline-block' : 'none'; }
        const cb = el.querySelector('.time-block-checkbox');
        if (cb) cb.checked = s ? s.completed : false;
        if (select && typeof root.updateTimeBlockColor === 'function') root.updateTimeBlockColor(select);
    }
    function writeField(name, v) {
        if (name === 'brain_dump') { const e = document.getElementById('brainDump'); if (e) e.value = v || ''; }
        if (name === 'pto_hours') { const e = document.getElementById('ptoHours'); if (e) e.value = v || 0; }
        if (name === 'productivity_rating') {
            document.querySelectorAll('input[name="rating"]').forEach(i => { i.checked = (v && parseInt(i.value, 10) === v); });
        }
    }

    function taskLabel(id) {
        if (id === null || id === undefined) return '(empty)';
        const opt = document.querySelector(`.task-select option[value="${id}"]`);
        return opt ? opt.textContent.trim() : `task #${id}`;
    }
    function describe(s) {
        s = normState(s);
        return s ? `${taskLabel(s.task_id)}${s.notes ? ' — "' + s.notes + '"' : ''}` : '(empty)';
    }

    function status(msg, cls) {
        const el = document.getElementById('lastSaved');
        if (el) { el.textContent = msg; el.style.opacity = 1; el.className = 'ms-3 ' + (cls || 'text-muted'); }
    }

    /** Adopt the server's state as the new base. mode: 'mine' | 'theirs' | null (no conflicts). */
    function adopt(resp, sent, mode) {
        const conflictKeys = new Set((resp.conflicts || []).map(c => c.start_time));
        const conflictFields = new Set((resp.field_conflicts || []).map(c => c.field));
        const srv = resp.blocks || {};
        const oldBase = state.blocks;
        blockEls().forEach(el => {
            const k = el.dataset.time, cur = readBlock(el);
            if (cur === undefined) return;
            const target = srv[k] || null;
            if (conflictKeys.has(k)) {
                if (mode === 'theirs') writeBlock(el, target);
            } else {
                // untouched since our last sync (or just saved by us): show what the server has
                const sentState = sent && sent.blocks && (k in sent.blocks) ? sent.blocks[k] : oldBase[k];
                if (sameState(cur, sentState) && !sameState(cur, target)) writeBlock(el, target);
            }
        });
        state.blocks = Object.assign({}, srv);
        const sf = resp.fields || {};
        FIELDS.forEach(f => {
            if (f === 'priorities') return;
            const cur = readFields()[f];
            const sentVal = sent && sent.fields && (f in sent.fields) ? sent.fields[f] : state.fields[f];
            if (conflictFields.has(f)) { if (mode === 'theirs') writeField(f, sf[f]); }
            else if (sameField(f, cur, sentVal) && !sameField(f, cur, sf[f])) writeField(f, sf[f]);
        });
        // Priorities: never silently overwrite; if someone else changed them, tell the user.
        const curP = readFields().priorities;
        if (conflictFields.has('priorities') && mode === 'theirs') {
            showReloadNote('Priorities were changed elsewhere. Reload to see them.');
        } else if (!sameField('priorities', sf.priorities, curP) && !conflictFields.has('priorities')
                   && sameField('priorities', curP, (sent && sent.fields && sent.fields.priorities) || state.fields.priorities)) {
            showReloadNote('Priorities were changed elsewhere. Reload to see them.');
        }
        state.fields = Object.assign({}, sf);
        if (conflictFields.has('priorities') && mode === 'mine') { /* keep mine; base now = theirs */ }
        state.revision = resp.revision;
    }

    function showReloadNote(msg) {
        let n = document.getElementById('planReloadNote');
        if (!n) {
            n = document.createElement('div'); n.id = 'planReloadNote'; n.className = 'alert alert-info py-1 px-2 small';
            n.style.cssText = 'position:fixed;bottom:10px;left:10px;z-index:1050;max-width:360px;';
            document.body.appendChild(n);
        }
        n.textContent = msg;
    }

    function buildPayload() {
        const blocks = readBlocks(), fields = readFields();
        const block_changes = diffBlocks(state.blocks, blocks);
        const df = diffFields(state.fields, fields);
        return { block_changes, fields: df.fields, base_fields: df.base, sentBlocks: blocks };
    }

    async function save() {
        if (state.conflict) { showConflict(); return { status: 'conflict' }; }
        if (state.saving) { state.queued = true; return { status: 'queued' }; }
        const p = buildPayload();
        if (!p.block_changes.length && !Object.keys(p.fields).length) {
            root.hasUnsavedChanges = false;
            return { status: 'success', noop: true };
        }
        state.saving = true;
        status('Saving...');
        try {
            const date = document.getElementById('datePicker').value;
            const resp = await fetch('/api/daily-plan', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
                body: JSON.stringify({ date, base_revision: state.revision, block_changes: p.block_changes,
                                       fields: p.fields, base_fields: p.base_fields }),
            });
            if (resp.status === 401) { status('Signed out — reload to sign in again', 'text-danger'); throw new Error('Signed out'); }
            const data = await resp.json().catch(() => ({}));
            if (resp.status === 409 && data.conflict) {
                state.conflict = { resp: data, sent: { blocks: p.sentBlocks, fields: p.fields } };
                root.hasUnsavedChanges = true;
                showConflict();
                status('Conflict — your edits are kept, not saved', 'text-danger');
                return { status: 'conflict' };
            }
            if (!resp.ok) { throw new Error(data.error || 'Save failed'); }
            adopt(data, { blocks: p.sentBlocks, fields: p.fields }, null);
            root.hasUnsavedChanges = !!(buildPayload().block_changes.length || Object.keys(buildPayload().fields).length);
            const t = new Date().toLocaleTimeString();
            status(`Last saved: ${t}`);
            return data;
        } finally {
            state.saving = false;
            if (state.queued) { state.queued = false; setTimeout(save, 0); }
        }
    }

    function showConflict() {
        const c = state.conflict; if (!c) return;
        let panel = document.getElementById('planConflictPanel');
        if (!panel) {
            panel = document.createElement('div'); panel.id = 'planConflictPanel';
            panel.className = 'card border-danger shadow';
            panel.style.cssText = 'position:fixed;top:70px;right:10px;width:420px;max-height:75vh;overflow:auto;z-index:1060;';
            document.body.appendChild(panel);
        }
        panel.textContent = '';
        const head = document.createElement('div'); head.className = 'card-header bg-danger text-white';
        head.textContent = 'This day changed somewhere else';
        const body = document.createElement('div'); body.className = 'card-body small';
        const p = document.createElement('p'); p.textContent = c.resp.message + ' Your unsaved edits are still on screen.';
        body.appendChild(p);
        const list = document.createElement('ul'); list.className = 'list-unstyled';
        (c.resp.conflicts || []).forEach(x => {
            const li = document.createElement('li'); li.className = 'mb-2';
            const t = document.createElement('strong'); t.textContent = x.start_time; li.appendChild(t);
            [['Yours', x.mine], ['Elsewhere', x.theirs]].forEach(([lab, s]) => {
                const d = document.createElement('div'); d.textContent = `${lab}: ${describe(s)}`; li.appendChild(d);
            });
            list.appendChild(li);
        });
        (c.resp.field_conflicts || []).forEach(x => {
            const li = document.createElement('li'); li.className = 'mb-2';
            const t = document.createElement('strong'); t.textContent = x.field.replace('_', ' '); li.appendChild(t);
            [['Yours', x.mine], ['Elsewhere', x.theirs]].forEach(([lab, v]) => {
                const d = document.createElement('div');
                d.textContent = `${lab}: ${typeof v === 'object' ? JSON.stringify(v) : String(v)}`.slice(0, 200);
                li.appendChild(d);
            });
            list.appendChild(li);
        });
        if (!(c.resp.conflicts || []).length && !(c.resp.field_conflicts || []).length) {
            const li = document.createElement('li'); li.textContent = 'The day changed while saving; try again.'; list.appendChild(li);
        }
        body.appendChild(list);
        const mk = (label, cls, fn) => { const b = document.createElement('button'); b.className = 'btn btn-sm ' + cls + ' me-2'; b.textContent = label; b.onclick = fn; return b; };
        body.appendChild(mk('Keep my edits', 'btn-primary', () => resolve('mine')));
        body.appendChild(mk('Use the other version', 'btn-outline-secondary', () => resolve('theirs')));
        body.appendChild(mk('Decide later', 'btn-link', () => { panel.remove(); }));
        panel.appendChild(head); panel.appendChild(body);
    }

    async function resolve(mode) {
        const c = state.conflict; state.conflict = null;
        document.getElementById('planConflictPanel')?.remove();
        adopt(c.resp, c.sent, mode);
        if (mode === 'mine') { return save(); }
        root.hasUnsavedChanges = !!(buildPayload().block_changes.length || Object.keys(buildPayload().fields).length);
        status('Updated from the latest version');
    }

    root.PlanSync = Object.assign({}, PlanSyncCore, { save, state, buildPayload, readBlocks, readFields });
    root.saveTimeblockData = save;
})(typeof window !== 'undefined' ? window : globalThis);
