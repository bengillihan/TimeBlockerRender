/* RescueTime import UI: preview -> choose -> apply. Writes only blank slots (server enforced). */
(function () {
    'use strict';
    const $ = id => document.getElementById(id);
    let preview = null;
    if (!$('rtImportModal')) return;

    function msg(text, kind) {
        const m = $('rtMessage');
        if (!text) { m.className = 'alert d-none py-2'; m.textContent = ''; return; }
        m.className = `alert alert-${kind || 'info'} py-2`; m.textContent = text;
    }
    function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }

    $('rtImportModal').addEventListener('show.bs.modal', () => {
        $('rtDate').value = $('datePicker').value;
        msg(''); $('rtResults').textContent = ''; $('rtApplyBtn').disabled = true; $('rtSummary').textContent = '';
        preview = null;
    });

    async function personalCall(method, url, body) {
        const r = await fetch(url, { method, headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
        const d = await r.json();
        if (!d.success && d.error) msg(d.error, 'warning');
        return d;
    }
    function renderPersonal(projects) {
        const box = $('rtPersonalList'); box.textContent = '';
        if (!projects.length) box.appendChild(el('em', 'text-muted', 'none yet'));
        projects.forEach(p => {
            const chip = el('span', 'badge bg-secondary me-1', p.name + ' ');
            const x = el('a', 'text-white text-decoration-none', '×'); x.href = '#'; x.title = 'Stop excluding this project';
            x.onclick = async e => { e.preventDefault(); await personalCall('DELETE', `/api/import/rescuetime/personal-projects/${p.id}`);
                loadPersonal(); };
            chip.appendChild(x); box.appendChild(chip);
        });
    }
    async function loadPersonal() { const d = await personalCall('GET', '/api/import/rescuetime/personal-projects'); if (d.projects) renderPersonal(d.projects); }
    async function addPersonal(name) {
        const d = await personalCall('POST', '/api/import/rescuetime/personal-projects', { name });
        if (d.projects) { renderPersonal(d.projects); $('rtPersonalName').value = ''; return true; }
        return false;
    }
    $('rtPersonalAdd').addEventListener('click', async () => { if (await addPersonal($('rtPersonalName').value)) msg('Saved. Preview again to apply it.', 'info'); });
    $('rtImportModal').addEventListener('show.bs.modal', loadPersonal);

    $('rtPreviewBtn').addEventListener('click', async () => {
        msg('Loading…');
        $('rtResults').textContent = ''; $('rtApplyBtn').disabled = true;
        try {
            // Save pending edits first so the preview sees current blank/occupied slots.
            if (window.hasUnsavedChanges && window.saveTimeblockData) {
                const r = await window.saveTimeblockData();
                if (r && r.status === 'conflict') { msg('Resolve the save conflict first, then preview again.', 'warning'); return; }
            }
            const date = $('rtDate').value;
            const file = $('rtCsv').files[0];
            let resp;
            if (file) {
                const fd = new FormData(); fd.append('csv', file); fd.append('date', date);
                resp = await fetch('/api/import/rescuetime/preview', { method: 'POST', body: fd });
            } else {
                resp = await fetch('/api/import/rescuetime/preview', {
                    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ date }) });
            }
            const data = await resp.json();
            if (!data.success) { msg(data.error || 'Preview failed', 'danger'); return; }
            preview = data.preview; msg('');
            render();
        } catch (e) { console.error(e); msg('Preview failed.', 'danger'); }
    });

    function taskSelect(selected) {
        const s = el('select', 'form-select form-select-sm rt-task');
        s.appendChild(new Option('Choose task…', ''));
        preview.tasks.forEach(t => s.appendChild(new Option(`${t.category}: ${t.title}`, t.id)));
        s.value = selected ? String(selected) : '';
        return s;
    }

    function render() {
        const root = $('rtResults'); root.textContent = '';
        const sm = preview.summary;
        $('rtSummary').textContent = `Estimate: ${sm.proposed_blocks} blocks (${sm.proposed_hours.toFixed(2)} h) proposed`;
        const tzNote = el('p', 'small text-muted',
            `Pacific day ${preview.date}. RescueTime timestamps assumed to be in ${preview.assumed_source_timezone}; ` +
            `first ${preview.first_timestamp || '—'}, last ${preview.last_timestamp || '—'}.`);
        root.appendChild(tzNote);
        (preview.notes || []).forEach(n => root.appendChild(el('div', 'alert alert-warning py-1 small', n)));

        const found = new Set();
        preview.ranges.forEach(r => (r.notes || '').split('; ').forEach(n => { const m = n.match(/^(?:VS Code|Railway): (.+)$/); if (m) found.add(m[1]); }));
        if (found.size) {
            const line = el('div', 'small mb-2', 'Projects in this preview: ');
            found.forEach(name => {
                const b = el('button', 'btn btn-sm btn-outline-secondary py-0 me-1', `${name} — mark personal`); b.type = 'button';
                b.onclick = async () => { if (await addPersonal(name)) $('rtPreviewBtn').click(); };
                line.appendChild(b);
            });
            root.appendChild(line);
        }

        const table = el('table', 'table table-sm align-middle');
        const head = el('thead'); const hr = el('tr');
        ['', 'Time', 'Status', 'Task', 'Note', 'APS min'].forEach(h => hr.appendChild(el('th', '', h)));
        head.appendChild(hr); table.appendChild(head);
        const body = el('tbody');
        const bySlot = {}; preview.slots.forEach(s => bySlot[s.start_time] = s);
        preview.ranges.forEach(r => {
            const tr = el('tr'); tr.dataset.slots = r.slots.join(',');
            const first = bySlot[r.slots[0]];
            const cb = el('input'); cb.type = 'checkbox'; cb.className = 'form-check-input rt-pick';
            cb.disabled = !(r.status === 'proposed' || r.status === 'flagged');
            cb.checked = r.slots.every(k => bySlot[k].default_selected);
            const td0 = el('td'); td0.appendChild(cb); tr.appendChild(td0);
            tr.appendChild(el('td', '', `${r.start_time}–${r.end_time}`));
            const label = { proposed: 'Proposed', flagged: 'Needs review', overlap: 'Overlaps existing entry — skipped',
                            already_imported: 'Already imported' }[r.status];
            const st = el('td'); st.appendChild(el('span', 'badge ' + ({ proposed: 'bg-success', flagged: 'bg-warning text-dark',
                overlap: 'bg-secondary', already_imported: 'bg-info text-dark' })[r.status], label));
            const reasons = [...new Set(r.slots.flatMap(k => bySlot[k].reasons))];
            reasons.forEach(x => st.appendChild(el('div', 'small text-muted', x)));
            if (r.status === 'overlap') st.appendChild(el('div', 'small text-muted', 'Yours: ' + r.slots.map(k => {
                const e = bySlot[k].existing; return e ? (e.notes || 'task #' + e.task_id) : ''; }).filter(Boolean)[0]));
            tr.appendChild(st);
            const tdT = el('td'); if (cb.disabled) tdT.textContent = first.task_title || ''; else tdT.appendChild(taskSelect(r.task_id));
            tr.appendChild(tdT);
            const tdN = el('td'); if (cb.disabled) tdN.textContent = r.notes; else {
                const n = el('input', 'form-control form-control-sm rt-note'); n.maxLength = 200; n.value = r.notes; tdN.appendChild(n); }
            tr.appendChild(tdN);
            const apsM = r.slots.reduce((a, k) => a + bySlot[k].aps_minutes, 0), flM = r.slots.reduce((a, k) => a + bySlot[k].flagged_minutes, 0);
            tr.appendChild(el('td', '', apsM.toFixed(1) + (flM ? ` (+${flM.toFixed(1)} flagged)` : '')));
            body.appendChild(tr);
        });
        table.appendChild(body); root.appendChild(table);
        if (!preview.ranges.length) root.appendChild(el('p', 'text-muted', 'No APS activity above the 7½-minute threshold for this day.'));
        if (sm.below_threshold_minutes) root.appendChild(el('p', 'small text-muted',
            `${sm.below_threshold_minutes} min of APS-looking activity was spread across blocks below the threshold and is not proposed.`));

        if (preview.left_out.length) {
            const d = el('details', 'mt-2'); d.appendChild(el('summary', 'small', `Left out (${preview.left_out.length} activities: personal or ambiguous)`));
            const ul = el('ul', 'small');
            preview.left_out.forEach(x => ul.appendChild(el('li', '', `${x.name} — ${x.minutes} min — ${x.reason}`)));
            d.appendChild(ul); root.appendChild(d);
        }
        updateApply();
        root.addEventListener('change', updateApply);
    }

    function updateApply() { $('rtApplyBtn').disabled = !document.querySelectorAll('#rtResults .rt-pick:checked').length; }

    $('rtApplyBtn').addEventListener('click', async () => {
        const items = [];
        for (const tr of document.querySelectorAll('#rtResults tbody tr')) {
            const cb = tr.querySelector('.rt-pick'); if (!cb || !cb.checked) continue;
            const task = tr.querySelector('.rt-task').value;
            if (!task) { msg('Choose a task for every selected row.', 'warning'); return; }
            const note = tr.querySelector('.rt-note').value;
            tr.dataset.slots.split(',').forEach(k => items.push({ start_time: k, task_id: task, notes: note }));
        }
        $('rtApplyBtn').disabled = true;
        const resp = await fetch('/api/import/rescuetime/apply', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ date: preview.date, items }) });
        const data = await resp.json();
        if (!data.success) { msg(data.error || 'Import failed', 'danger'); updateApply(); return; }
        msg(`Imported ${data.created.length} block(s); skipped ${data.skipped_occupied.length} already filled.`, 'success');
        setTimeout(() => { if ($('datePicker').value === preview.date) location.reload(); }, 900);
    });
})();
