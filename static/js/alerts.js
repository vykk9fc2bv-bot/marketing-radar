/**
 * Alerts feed page (Sprint 2.9 — Phase 2).
 * Filters: severity (info/warning/critical) × acknowledged (0/1/all)
 * Pagination via limit+offset; UI keeps prev/next state.
 */
(function () {
    'use strict';

    const state = {
        severity: '',
        acknowledged: '0',
        limit: 25,
        offset: 0,
    };

    const SEVERITY_LABEL = {
        'critical': '🔴 Critical',
        'warning': '🟡 Warning',
        'info': '🟢 Info',
    };

    const SEVERITY_CSS = {
        'critical': 'alert-critical',
        'warning': 'alert-warning',
        'info': 'alert-info',
    };

    const SEVERITY_BADGE = {
        'critical': 'badge-critical',
        'warning': 'badge-warning',
        'info': 'badge-info',
    };

    function buildQuery() {
        const params = new URLSearchParams();
        params.set('limit', String(state.limit));
        params.set('offset', String(state.offset));
        if (state.severity) params.set('severity', state.severity);
        if (state.acknowledged) params.set('acknowledged', state.acknowledged);
        return params.toString();
    }

    function renderItem(a) {
        const sevClass = SEVERITY_CSS[a.severity] || '';
        const sevBadge = SEVERITY_BADGE[a.severity] || '';
        const sevLabel = SEVERITY_LABEL[a.severity] || a.severity;
        const ackBadge = a.acknowledged
            ? '<span class="badge badge-acked">прочитано</span>'
            : '<span class="badge badge-unack">новое</span>';
        const productLine = a.product_name
            ? `<div class="alert-product">${escapeHtml(a.product_name)} <span class="alert-bank">${escapeHtml(a.pc_bank || '')}</span></div>`
            : '';
        const diffLine = a.old_value || a.new_value
            ? `<div class="alert-diff">${escapeHtml(a.old_value || '—')}<span class="arrow">→</span>${escapeHtml(a.new_value || '—')}</div>`
            : '';
        const ackButton = a.acknowledged ? '' :
            `<button class="btn btn-xs btn-default ack-btn" data-alert-id="${a.id}">✓ Прочитано</button>`;
        return `
            <div class="alert-entry ${sevClass} ${a.acknowledged ? 'acked' : 'unacked'}">
                <div class="alert-meta">
                    <span class="badge ${sevBadge}">${escapeHtml(sevLabel)}</span>
                    ${ackBadge}
                    <span class="alert-date">${formatDateTime(a.created_at)}</span>
                </div>
                <div class="alert-message">${escapeHtml(a.message)}</div>
                ${productLine}
                ${diffLine}
                <div class="alert-actions">${ackButton}</div>
            </div>
        `;
    }

    async function loadAlerts() {
        const list = document.getElementById('alertsList');
        list.innerHTML = '<div class="timeline-empty">Загрузка алертов…</div>';

        try {
            const data = await api(`/api/alerts?${buildQuery()}`);
            document.getElementById('totalCount').textContent = data.total;
            const items = data.items || [];
            if (items.length === 0) {
                list.innerHTML = `
                    <div class="timeline-empty">
                        <strong>Алертов нет.</strong><br>
                        Это нормально для baseline-дня: <code>mkt-radar-monitor</code> ещё не запускался или банки не меняли тарифы.<br>
                        Следующий cron в 04:00 МСК, история начнёт наполняться автоматически.
                    </div>
                `;
                document.getElementById('pagination').style.display = 'none';
                return;
            }
            list.innerHTML = items.map(renderItem).join('');
            // Update alert sidebar badge (matching dashboard logic)
            const unreadCount = data.total;  // assumes currently filter acknowledged=0
            const badge = document.getElementById('alertCount');
            if (badge) {
                if (unreadCount > 0) {
                    badge.textContent = unreadCount;
                    badge.style.display = 'inline-block';
                } else {
                    badge.style.display = 'none';
                }
            }
            // Pagination
            const paginationEl = document.getElementById('pagination');
            paginationEl.style.display = 'flex';
            const pageNum = Math.floor(data.offset / data.limit) + 1;
            document.getElementById('pageNum').textContent = pageNum;
            document.getElementById('pageCount').textContent = `1–${items.length}`;
            document.getElementById('prevPageBtn').disabled = data.offset === 0;
            document.getElementById('nextPageBtn').disabled =
                (data.offset + items.length) >= data.total;
        } catch (err) {
            list.innerHTML = `<div class="timeline-empty">❌ ${escapeHtml(err.message)}</div>`;
        }
    }

    function bindFilterChips() {
        document.querySelectorAll('#severityChips .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                document.querySelectorAll('#severityChips .chip').forEach(c => c.classList.remove('active'));
                chip.classList.add('active');
                state.severity = chip.getAttribute('data-severity') || '';
                state.offset = 0;
                loadAlerts();
            });
        });
        document.querySelectorAll('#ackChips .chip').forEach(chip => {
            chip.addEventListener('click', () => {
                document.querySelectorAll('#ackChips .chip').forEach(c => c.classList.remove('active'));
                chip.classList.add('active');
                state.acknowledged = chip.getAttribute('data-ack') || '0';
                state.offset = 0;
                loadAlerts();
            });
        });
        document.getElementById('refreshBtn').addEventListener('click', loadAlerts);
        document.getElementById('prevPageBtn').addEventListener('click', () => {
            if (state.offset > 0) {
                state.offset = Math.max(0, state.offset - state.limit);
                loadAlerts();
            }
        });
        document.getElementById('nextPageBtn').addEventListener('click', () => {
            state.offset += state.limit;
            loadAlerts();
        });

        // Event delegation for ack buttons
        document.getElementById('alertsList').addEventListener('click', async (e) => {
            const btn = e.target.closest('.ack-btn');
            if (!btn) return;
            const alertId = btn.getAttribute('data-alert-id');
            btn.disabled = true;
            btn.textContent = '…';
            try {
                await api(`/api/alerts/${alertId}/acknowledge`, { method: 'POST' });
                await loadAlerts();
            } catch (err) {
                btn.disabled = false;
                btn.textContent = '✓ Прочитано';
                showToast('Не удалось: ' + err.message, 'error');
            }
        });
    }

    bindFilterChips();
    loadAlerts();
})();
