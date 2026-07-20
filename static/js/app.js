/**
 * Marketing Radar — Frontend API Client + UI helpers
 */

async function api(url, options = {}) {
    const response = await fetch(url, {
        headers: {
            'Content-Type': 'application/json',
            ...options.headers
        },
        ...options
    });

    if (response.status === 401) {
        window.location.href = '/login';
        return;
    }

    if (!response.ok) {
        const error = await response.json().catch(() => ({ detail: 'Ошибка запроса' }));
        throw new Error(error.detail || error.error || 'Ошибка запроса');
    }

    return response.json();
}

async function apiPost(url, data) {
    return api(url, {
        method: 'POST',
        body: JSON.stringify(data)
    });
}

// Shared chip interaction: activate one button in a group and pass its value.
function bindChipFilter(selector, onChange) {
    document.querySelectorAll(selector).forEach(button => {
        button.addEventListener('click', () => {
            document.querySelectorAll(selector).forEach(item => item.classList.remove('active'));
            button.classList.add('active');
            const key = Object.keys(button.dataset)[0];
            onChange(key ? button.dataset[key] : '');
        });
    });
}

// Shared bounded pagination for DB-backed feeds.
function renderPagination(containerId, state, loadPage) {
    const container = document.getElementById(containerId);
    const pages = Math.ceil((state.total || 0) / state.pageSize);
    if (pages <= 1) {
        container.innerHTML = '';
        return;
    }
    const current = state.page;
    const low = Math.max(1, current - 2);
    const high = Math.min(pages, low + 4);
    const buttons = [`<button class="btn btn-default" data-page="${current - 1}" ${current === 1 ? 'disabled' : ''}>‹</button>`];
    for (let page = low; page <= high; page++) {
        buttons.push(`<button class="btn ${page === current ? 'btn-primary' : 'btn-default'}" data-page="${page}">${page}</button>`);
    }
    buttons.push(`<button class="btn btn-default" data-page="${current + 1}" ${current === pages ? 'disabled' : ''}>›</button>`);
    container.innerHTML = buttons.join('');
    container.querySelectorAll('[data-page]').forEach(button => {
        button.addEventListener('click', () => {
            const page = Number(button.dataset.page);
            if (page >= 1 && page <= pages) {
                state.page = page;
                loadPage();
                window.scrollTo({ top: 0, behavior: 'smooth' });
            }
        });
    });
}

function revealActiveNavigation() {
    const activeLink = document.querySelector('.nav-menu li.active a');
    if (activeLink) {
        activeLink.scrollIntoView({ behavior: 'auto', block: 'nearest', inline: 'center' });
    }
}

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', revealActiveNavigation);
} else {
    revealActiveNavigation();
}

// Escape HTML for safe text content + attribute interpolation.
// Belt-and-braces for any user/DB-supplied string that lands in innerHTML templates.
function escapeHtml(s) {
    if (s === null || s === undefined) return '';
    return String(s).replace(/[&<>"']/g, c => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
    ));
}

// Render backend-classified low-confidence provenance without duplicating
// the confidence threshold in the browser. Missing/legacy metadata is safe.
function renderSourceConfidenceBadge(dataSource) {
    if (!dataSource || typeof dataSource !== 'object' || dataSource.low_confidence !== true) {
        return '';
    }
    const confidence = Number(dataSource.confidence);
    const confidenceText = Number.isFinite(confidence)
        ? ` · ${Math.round(confidence * 100)}%`
        : '';
    const sourceLabel = dataSource.source_label || 'Источник данных';
    const title = `${sourceLabel}${confidenceText}`;
    return `<span class="source-confidence-warning" title="${escapeHtml(title)}">` +
        `⚠️ низкая уверенность${confidenceText}</span>`;
}

// Localize change_type (product_changes.change_type) for UI display.
const CHANGE_TYPE_LABELS = {
    'rate': 'Изменение ставки',
    'new_product': 'Новый продукт',
    'removed': 'Удалён',
    'conditions': 'Изменение условий',
};
function formatChangeType(t) {
    return CHANGE_TYPE_LABELS[t] || t || '—';
}

// Toast notifications
function showToast(message, type = 'info') {
    const toast = document.createElement('div');
    toast.className = `toast toast-${type}`;
    toast.textContent = message;
    document.body.appendChild(toast);
    setTimeout(() => toast.remove(), 3000);
}

// Format date
function formatDate(dateStr) {
    if (!dateStr) return '-';
    const date = new Date(dateStr);
    return date.toLocaleDateString('ru-RU');
}

// Format datetime
function formatDateTime(dateStr) {
    if (!dateStr) return '-';
    const date = new Date(dateStr);
    return date.toLocaleString('ru-RU');
}

// Format rate
function formatRate(rate) {
    if (rate === null || rate === undefined) return '-';
    return rate.toFixed(1) + '%';
}

// Render compact "Recent rate changes" list (used by dashboard)
function renderRecentChanges(items) {
    if (!items || items.length === 0) {
        return '<div class="timeline-empty">Изменений пока нет — следующий cron в 04:00 МСК.</div>';
    }
    return items.map(it => {
        const linkCell = it.history_link
            ? `<a class="btn btn-default btn-xs" href="${escapeHtml(it.history_link)}">📜 История</a>`
            : `<span class="btn btn-default btn-xs" style="opacity:0.5;" title="История появится после линковки агрегатора">📜 —</span>`;
        return `
        <div class="recent-change-row">
            <div class="recent-change-meta">
                <span class="timeline-type timeline-type-change-${escapeHtml(it.change_type)}">${escapeHtml(formatChangeType(it.change_type))}</span>
                <span class="timeline-date">${formatDateTime(it.detected_at)}</span>
            </div>
            <div class="recent-change-name">
                <strong>${escapeHtml(it.product_name)}</strong>
                <span class="recent-change-bank">${escapeHtml(it.bank_name)}${it.source ? ' · ' + escapeHtml(it.source) : ''}</span>
            </div>
            <div class="recent-change-rate">${formatRate(it.rate)}</div>
            ${linkCell}
        </div>
    `}).join('');
}
