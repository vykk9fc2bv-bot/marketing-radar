/**
 * Regulatory feed page (Sprint 2.9 — Phase 3).
 * Source: cbr.ru/rss/RssPress. Filter: agency.
 */
(function () {
    'use strict';

    const state = { agency: '', limit: 25 };

    function buildQuery() {
        const params = new URLSearchParams();
        params.set('limit', String(state.limit));
        if (state.agency) params.set('agency', state.agency);
        return params.toString();
    }

    function renderItem(r) {
        const date = r.published_at ? formatDateTime(r.published_at) : '';
        const link = r.url
            ? `<a class="btn btn-xs btn-default" href="${escapeHtml(r.url)}" target="_blank" rel="noopener">↗ Открыть</a>`
            : '';
        const summary = r.summary
            ? `<div class="alert-product">${escapeHtml(r.summary)}</div>`
            : '';
        return `
            <div class="alert-entry unacked">
                <div class="alert-meta">
                    <span class="badge badge-info">${escapeHtml(r.agency)}</span>
                    <span class="alert-date">${escapeHtml(date)}</span>
                </div>
                <div class="alert-message">${escapeHtml(r.title)}</div>
                ${summary}
                <div class="alert-actions">${link}</div>
            </div>
        `;
    }

    async function loadFeed() {
        const list = document.getElementById('regList');
        list.innerHTML = '<div class="timeline-empty">Загрузка…</div>';
        try {
            const data = await api(`/api/regulatory/feed?${buildQuery()}`);
            document.getElementById('totalCount').textContent = data.total;
            const items = data.items || [];
            if (items.length === 0) {
                list.innerHTML = `<div class="timeline-empty">
                    <strong>Публикаций пока нет.</strong><br>
                    Запустите <code>python3 -m app.services.regulatory_feed</code> или дождитесь следующего cron <code>mkt-radar-monitor</code>.
                </div>`;
                return;
            }
            list.innerHTML = items.map(renderItem).join('');
        } catch (err) {
            list.innerHTML = `<div class="timeline-empty">❌ ${escapeHtml(err.message)}</div>`;
        }
    }

    document.querySelectorAll('#agencyChips .chip').forEach(chip => {
        chip.addEventListener('click', () => {
            document.querySelectorAll('#agencyChips .chip').forEach(c => c.classList.remove('active'));
            chip.classList.add('active');
            state.agency = chip.getAttribute('data-agency') || '';
            loadFeed();
        });
    });
    document.getElementById('refreshBtn').addEventListener('click', loadFeed);
    loadFeed();
})();
