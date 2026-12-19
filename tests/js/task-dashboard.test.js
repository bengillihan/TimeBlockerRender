const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const test = require('node:test');
const vm = require('node:vm');
const path = require('node:path');

const source = readFileSync(path.join(__dirname, '../../static/js/task_dashboard.js'), 'utf8');

class Element {
    constructor(tag) {
        this.tag = tag;
        this.children = [];
        this.style = {};
        this.attributes = {};
        this.handlers = {};
        this.ownText = '';
    }
    append(...children) { this.children.push(...children); }
    appendChild(child) { this.append(child); }
    replaceChildren(...children) { this.children = children; }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(name, fn) { this.handlers[name] = fn; }
    set textContent(text) {
        this.ownText = String(text ?? '');
        this.children = [];
    }
    get textContent() {
        return this.ownText + this.children.map(node =>
            typeof node === 'string' ? node : node.textContent).join('');
    }
}

function setup() {
    const tbody = new Element('tbody');
    const context = {
        document: {
            addEventListener() {},
            createElement: tag => new Element(tag),
            getElementById(id) {
                assert.equal(id, 'tasks-tbody');
                return tbody;
            },
        },
    };
    vm.createContext(context);
    vm.runInContext(source, context);
    return { context, tbody };
}

const task = {
    id: 27,
    title: 'R&D <phase 2>',
    description: 'Review "Q3" & finalize',
    category_name: 'Doing & planning',
    category_color: '#123456',
    role_name: 'Owner & reviewer',
    priority_color: 'danger',
    priority: 'high',
    status_color: 'primary',
    status: 'in_progress',
    progress_percentage: 42,
    tags: ['<client>', 'Field & office'],
    created_at: '2026-12-01',
    notes: 'Check <draft> & confirm',
    completed: false,
    is_overdue: true,
};

test('task row preserves labels, progress styling and button behavior', () => {
    const { context, tbody } = setup();
    const calls = [];
    context.viewTaskDetails = id => calls.push(['view', id]);
    context.toggleTaskComplete = (id, completed) => calls.push(['complete', id, completed]);

    context.displayTasks([task]);
    const [row] = tbody.children;
    const [title, category, role, priority, status, progress, due, actions] = row.children;
    assert.equal(row.className, 'table-danger');
    assert.equal(title.children[0].children[0].children[0].textContent, task.title);
    assert.ok(title.textContent.includes(task.tags[0]));
    assert.equal(category.children[0].style.backgroundColor, task.category_color);
    assert.equal(role.textContent, task.role_name);
    assert.equal(priority.textContent, 'HIGH');
    assert.equal(status.textContent, 'IN PROGRESS');
    const bar = progress.children[0].children[0];
    assert.equal(bar.style.width, '42%');
    assert.equal(bar.attributes['aria-valuenow'], '42');
    assert.equal(due.textContent, '-');
    assert.equal(due.children[0].tag, 'i');
    actions.children[0].children[0].handlers.click();
    actions.children[0].children[1].handlers.click();
    assert.deepEqual(calls, [['view', 27], ['complete', 27, true]]);
    context.displayTasks([]);
    assert.equal(tbody.children.length, 0);
});

test('task detail and comments display literal content and empty states', () => {
    const { context } = setup();
    const [details, notes] = context.taskInfoRows(task);
    assert.ok(details.textContent.includes(task.description));
    assert.ok(details.textContent.includes(task.tags[1]));
    assert.ok(notes.textContent.includes(task.notes));
    const comments = context.taskCommentRows([{ created_at: task.created_at, content: 'A < B & C' }]);
    assert.equal(comments[0].children[1].textContent, 'A < B & C');
    assert.equal(context.taskCommentRows([])[0].textContent, 'No comments yet.');
    const [empty] = context.taskInfoRows({ ...task, notes: null, role_name: '', tags: [] });
    assert.ok(empty.textContent.includes('None assigned'));
    assert.ok(empty.textContent.includes('No tags'));
});

test('task dashboard does not invoke HTML string insertion APIs', () => {
    assert.doesNotMatch(source, /\b(innerHTML|outerHTML|insertAdjacentHTML)\b|document\.write(?:ln)?\s*\(/);
});
